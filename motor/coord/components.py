# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Plan, start and reap the optional services owned by a standalone Coordinator."""

import asyncio
import ipaddress
import os
import re
import signal
import socket
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from motor.common.utils.net import detect_family, format_address
from motor.coord.render import render_command
from motor.kv_conductor import get_binary_path


@dataclass
class Component:
    name: str
    host: str
    port: int
    argv: list[str] | None = None
    env: dict[str, str] | None = None

    @property
    def address(self) -> str:
        return format_address(self.host, self.port)


def component_host(value: str, field: str) -> str:
    if value.lower() == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
        if len(value) > 253 or not all(re.fullmatch(label, part) for part in value.split(".")):
            raise ValueError(f"invalid {field}: {value!r}") from None
        return value
    if address.is_unspecified or address.is_multicast:
        raise ValueError(f"invalid {field}: {value!r}")
    return str(address)


def plan_components(config, directory: Path) -> tuple[list[Component], list[str]]:
    scheduler = config.scheduler_config
    kv = scheduler.kv_conductor_config
    render = config.render_config
    services = []
    names = []
    if scheduler.uses_kv_cache_affinity():
        if not kv.conductor_service or not kv.http_server_port:
            raise ValueError("KV affinity requires kv_conductor_config.conductor_service and http_server_port")
        if not render.enable and not (
            kv.model_path and Path(kv.model_path).is_dir() and os.access(kv.model_path, os.R_OK)
        ):
            raise ValueError("KV affinity without Render requires a readable kv_conductor_config.model_path")
    if kv.conductor_service:
        host = component_host(kv.conductor_service, "kv_conductor_config.conductor_service")
        if not 1 <= kv.http_server_port <= 65535:
            raise ValueError("kv_conductor_config.http_server_port must be in 1-65535")
        service = Component("Conductor", host, kv.http_server_port)
        if host in ("::1", "127.0.0.1"):
            binary = get_binary_path()
            if binary is None:
                raise ValueError("kv-conductor executable not found in package, Cargo release output or PATH")
            service.argv = [str(binary), "--host", host, "--port", str(service.port)]
            service.argv.extend(["--identity-mode", kv.identity_mode])
        services.append(service)
    if render.enable:
        host = component_host(render.endpoint.host, "render_config.endpoint.host")
        if host not in ("::1", "127.0.0.1"):
            raise ValueError("render_config.endpoint.host must be a loopback address")
        argv, env, names = render_command(render, host, directory)
        services.append(Component("Render", host, render.endpoint.port, argv, env))
    return services, names


def preflight(addresses: list[tuple[str, str, int]]) -> None:
    # Hold all probe sockets at once so overlaps within this plan are also detected.
    with ExitStack() as stack:
        for label, host, port in addresses:
            try:
                stack.enter_context(socket.create_server((host, port), family=detect_family(host)))
            except OSError as exc:
                raise ValueError(f"{label} cannot bind {format_address(host, port)}: {exc}") from exc


def healthy(service: Component) -> bool:
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(f"http://{service.address}/health", timeout=1) as response:
            return response.status == 200
    except (URLError, OSError):
        return False


async def wait_healthy(service: Component, timeout: int) -> None:
    try:
        async with asyncio.timeout(timeout):
            while not await asyncio.to_thread(healthy, service):
                await asyncio.sleep(0.2)
    except TimeoutError as exc:
        raise RuntimeError(f"{service.name} health check timed out at {service.address} after {timeout}s") from exc


async def unexpected_exit(service: Component, process) -> None:
    status = await process.wait()
    raise RuntimeError(f"{service.name} at {service.address} exited unexpectedly with status {status}")


async def stop_group(process) -> None:
    # A render worker can outlive its leader. Signal the process group even after the leader exits.
    try:
        os.killpg(process.pid, signal.SIGTERM)
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
            os.killpg(process.pid, 0)
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    await process.wait()


@asynccontextmanager
async def running_components(services: list[Component], timeout: int):
    monitors = []
    probes = []
    async with AsyncExitStack() as stack:
        try:
            for service in services:
                location = "local" if service.argv else "remote"
                print(f"{service.name}: {location} {service.address}", flush=True)
                if service.argv:
                    process = await asyncio.create_subprocess_exec(
                        *service.argv, env=service.env, start_new_session=True
                    )
                    stack.push_async_callback(stop_group, process)
                    monitors.append(asyncio.create_task(unexpected_exit(service, process)))
                probes.append(asyncio.create_task(wait_healthy(service, timeout)))
            pending = set(probes)
            while pending:
                done, _ = await asyncio.wait(pending.union(monitors), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
                pending.difference_update(done)
            yield monitors
        finally:
            for task in probes + monitors:
                task.cancel()
            await asyncio.gather(*probes, *monitors, return_exceptions=True)
