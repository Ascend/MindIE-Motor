# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Start a foreground Coordinator and register native vLLM instances."""

import argparse
import asyncio
import ipaddress
import os
import socket
import sys


def port_number(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise ValueError(f"invalid port {value!r}, expected 1-65535")
    return int(value)


def expand_group(group: str, seen: set[str]) -> str:
    endpoints = []
    for node in group.split(";"):
        host, sep, ports = node.strip().partition(":")
        if not sep:
            raise ValueError(f"invalid node {node!r}, expected IP:PORT[,PORT...]")
        ip = ipaddress.IPv4Address(host.strip())
        for value in ports.split(","):
            endpoint = f"{ip}:{port_number(value.strip())}"
            if endpoint in seen:
                raise ValueError(f"duplicate endpoint {endpoint}")
            seen.add(endpoint)
            endpoints.append(endpoint)
    return ",".join(endpoints)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python3 -m motor.coord", description=__doc__)
    parser.add_argument("--host", type=ipaddress.IPv4Address, default="0.0.0.0", help="Coordinator listen IPv4 address")
    parser.add_argument(
        "--port", type=port_number, default=8000, help="Coordinator inference HTTP port (default: 8000)"
    )
    for role in ("prefill", "decode"):
        parser.add_argument(
            f"--{role}",
            action="append",
            required=True,
            metavar="GROUP",
            help=f"One {role} instance per flag. Quote groups, e.g. '10.0.0.1:7100,7101;10.0.0.2:7100'.",
        )
    parser.add_argument(
        "--dispatch-mode",
        choices=("cpcd", "cdp"),
        default="cpcd",
        help="P/D dispatch mode (default: cpcd). For layerwise CDP, set POD_IP or --host "
        "to a Coordinator address reachable from Decode.",
    )
    parser.add_argument(
        "--startup-timeout",
        type=int,
        default=120,
        metavar="SECONDS",
        help="Seconds before warning about slow startup; unavailable engines are retried (default: 120)",
    )
    args = parser.parse_args(argv)
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be positive")
    seen = set()
    for role in ("prefill", "decode"):
        groups = getattr(args, role)
        for i, group in enumerate(groups):
            try:
                groups[i] = expand_group(group, seen)
            except ValueError as exc:
                parser.error(f"Invalid endpoint specification for --{role} group {i + 1} ({group!r}): {exc}")
    return args


async def register_topology(
    args: argparse.Namespace,
    mgmt_host: str,
    mgmt_port: int,
    api_key_file: str,
    infer_tls: bool = False,
    callback_addresses: tuple[str, ...] = (),
) -> None:
    command = [
        sys.executable,
        "-m",
        "motor.coord.bootstrap",
        "https" if infer_tls else "http",
        str(args.port),
        args.dispatch_mode,
        "127.0.0.1" if args.host.is_unspecified else str(args.host),
        ",".join(callback_addresses),
        "--coordinator",
        f"http://{mgmt_host}",
        "--mgmt-port",
        str(mgmt_port),
        "--timeout",
        str(args.startup_timeout),
    ]
    if api_key_file:
        command.extend(["--mgmt-api-key-file", api_key_file])
    for role in ("prefill", "decode"):
        for group in getattr(args, role):
            command.extend([f"--{role}", group])

    # Isolate synchronous HTTP probes so shutdown can interrupt even a stalled backend.
    worker = await asyncio.create_subprocess_exec(*command)
    try:
        try:
            status = await asyncio.wait_for(worker.wait(), args.startup_timeout)
        except TimeoutError:
            print(
                f"WARNING: Initial registration still pending after {args.startup_timeout}s; continuing to wait",
                file=sys.stderr,
                flush=True,
            )
            status = await worker.wait()
        if status:
            raise RuntimeError("Initial registration failed (see registration output above)")
    finally:
        if worker.returncode is None:
            try:
                worker.kill()
            except ProcessLookupError:
                pass
            await worker.wait()


async def serve(args: argparse.Namespace) -> None:
    from motor.coordinator.main import CoordinatorDaemon, prepare_config

    host = str(args.host)
    config = prepare_config(host, args.port)
    config.discover_registered_model = True
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
    if config.mgmt_tls_config.enable_tls:
        raise ValueError("Standalone registration requires an HTTP management endpoint")
    api = config.api_config
    callback_addresses = ()
    if args.dispatch_mode == "cdp":
        from motor.coordinator.process.inference_manager import metaserver_bind_host
        from motor.common.utils.net import format_address, is_unspecified_host

        callback_host = metaserver_bind_host(config)
        if is_unspecified_host(callback_host):
            raise ValueError("CDP requires POD_IP or a concrete --host reachable from Decode")
        workers = config.inference_workers_config
        base = workers.worker_metaserver_base_port
        if not 1 <= base <= 65536 - workers.num_workers:
            raise ValueError("CDP requires a valid worker_metaserver_base_port for every inference worker")
        callback_addresses = tuple(format_address(callback_host, base + i) for i in range(workers.num_workers))
    mgmt_host = "127.0.0.1"
    auth = config.mgmt_api_key_config
    # Hand the bound listener to Mgmt. A port-allocation race must never send
    # our replacement topology to another Coordinator.
    with socket.create_server((mgmt_host, api.coordinator_api_mgmt_port)) as listener:
        daemon = asyncio.create_task(CoordinatorDaemon(config, listener).run())
        registration = asyncio.create_task(
            register_topology(
                args,
                mgmt_host,
                api.coordinator_api_mgmt_port,
                auth.api_key_file if auth.enable_api_key else "",
                config.infer_tls_config.enable_tls,
                callback_addresses,
            )
        )
        try:
            done, _ = await asyncio.wait((daemon, registration), return_when=asyncio.FIRST_COMPLETED)
            if registration in done:
                await registration
            await daemon
        finally:
            for task in (registration, daemon):
                task.cancel()
            await asyncio.gather(registration, daemon, return_exceptions=True)


def main() -> None:
    args = parse_args()
    os.environ["ROLE"] = "coordinator"
    try:
        asyncio.run(serve(args))
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"Coordinator startup failed: {exc}")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
