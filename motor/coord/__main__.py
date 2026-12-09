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
import json
import os
import signal
import socket
import sys
import sysconfig
import tempfile
from contextlib import AsyncExitStack
from dataclasses import asdict
from pathlib import Path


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
    parser = argparse.ArgumentParser(prog=f"python3 -m {__package__}", description=__doc__)
    parser.add_argument("--host", type=ipaddress.IPv4Address, help="Inference listen IPv4 address (default: 0.0.0.0)")
    template = Path(sysconfig.get_path("data")) / "share/mindie-motor-coord" / "coordinator.json"
    parser.add_argument(
        "--config", type=Path, metavar="FILE", help=f"Use this JSON configuration (editable packaged file: {template})"
    )
    parser.add_argument("--port", type=port_number, help="Coordinator inference HTTP port (default: 8000)")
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
        help="Readiness deadline after topology submission, in seconds (default: 120)",
    )
    parser.add_argument(
        "--component-startup-timeout", type=int, default=600, help="Render/Conductor health deadline in seconds (600)"
    )
    args = parser.parse_args(argv)
    if min(args.startup_timeout, args.component_startup_timeout) <= 0:
        parser.error("--startup-timeout and --component-startup-timeout must be positive")
    seen = set()
    for role in ("prefill", "decode"):
        groups = getattr(args, role)
        for i, group in enumerate(groups):
            try:
                groups[i] = expand_group(group, seen)
            except ValueError as exc:
                parser.error(f"Invalid endpoint specification for --{role} group {i + 1} ({group!r}): {exc}")
    return args


def load_config(args):
    from motor.config.coordinator import CoordinatorConfig

    source = str(args.config.resolve()) if args.config else "built-in defaults"
    try:
        raw = json.loads(args.config.read_text(encoding="utf-8")) if args.config else {}
        config = CoordinatorConfig.from_standalone_document(raw, str(args.host or "0.0.0.0"), args.port or 8000)
        explicit = raw.get("motor_coordinator_config", raw).get("api_config", {})
        api = config.api_config
        ipaddress.IPv4Address(api.coordinator_api_host)
        if config.mgmt_tls_config.enable_tls:
            raise ValueError("mgmt_tls_config.enable_tls: standalone management requires loopback HTTP")
        if config.infer_tls_config.enable_tls:
            from ssl import Purpose

            from motor.common.http.cert_util import CertUtil

            if CertUtil.create_ssl_context(config.infer_tls_config, Purpose.CLIENT_AUTH) is None:
                raise ValueError("infer_tls_config: unable to load the configured certificates or private key")
        if config.mgmt_api_key_config.enable_api_key:
            from motor.coordinator.register import _load_mgmt_headers

            if not config.mgmt_api_key_config.api_key_file:
                raise ValueError("mgmt_api_key_config.api_key_file is required")
            try:
                _load_mgmt_headers(config.mgmt_api_key_config.api_key_file)
            except SystemExit as exc:
                raise ValueError(str(exc)) from exc
        host_source = "JSON" if "coordinator_api_host" in explicit else ("--host" if args.host else "default")
        port_source = "JSON" if "coordinator_api_infer_port" in explicit else ("--port" if args.port else "default")
        print(
            f"Configuration {source}, host={api.coordinator_api_host} ({host_source}), "
            f"port={api.coordinator_api_infer_port} ({port_source}), "
            f"dispatch={args.dispatch_mode}, render={config.render_config.backend if config.render_config.enable else 'off'}, "
            f"fallback_to_hybrid={config.scheduler_config.enable_pd_separation_fallback_to_hybrid}",
            flush=True,
        )
        return config
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"{source}: {exc}") from exc


async def register_topology(settings):
    # Pass only the effective probe settings. The worker never has to rediscover a file.
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-m", f"{__package__}.bootstrap", stdin=asyncio.subprocess.PIPE
    )
    try:
        worker.stdin.write(json.dumps(settings).encode("utf-8"))
        await worker.stdin.drain()
        worker.stdin.close()
        status = await worker.wait()
        if status:
            raise RuntimeError(f"initial registration failed with exit status {status}")
    finally:
        if worker.returncode is None:
            try:
                worker.kill()
            except ProcessLookupError:
                pass
            await worker.wait()


async def run_services(args, config, directory):
    from motor.coord.components import plan_components, preflight, running_components
    from motor.coordinator.daemon.coordinator_daemon import CoordinatorDaemon

    api = config.api_config
    host = api.coordinator_api_host
    addresses = [("inference", host, api.coordinator_api_infer_port), ("observability", host, api.coordinator_obs_port)]
    callbacks = []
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
        for port in range(base, base + workers.num_workers):
            addresses.append(("CDP callback", callback_host, port))
            callbacks.append(format_address(callback_host, port))

    services, names = plan_components(config, directory)
    addresses.extend((s.name, s.host, s.port) for s in services if s.argv)
    preflight([("management", "127.0.0.1", api.coordinator_api_mgmt_port), *addresses])
    auth = config.mgmt_api_key_config
    settings = dict(
        host="127.0.0.1" if host == "0.0.0.0" else host,
        port=api.coordinator_api_infer_port,
        mgmt_port=api.coordinator_api_mgmt_port,
        timeout=args.startup_timeout,
        dispatch_mode=args.dispatch_mode,
        prefill=args.prefill,
        decode=args.decode,
        callbacks=callbacks,
        infer_tls=asdict(config.infer_tls_config),
        conductor_address=next((s.address for s in services if s.name == "Conductor"), None)
        if config.scheduler_config.uses_kv_cache_affinity()
        else None,
        render_names=names,
        render_address=next((s.address for s in services if s.name == "Render"), None),
        api_key_file=auth.api_key_file if auth.enable_api_key else "",
    )
    mgmt_host = "127.0.0.1"
    # Hand the bound listener to Mgmt. A port-allocation race must never send
    # our replacement topology to another Coordinator.
    async with AsyncExitStack() as stack:
        listener = stack.enter_context(socket.create_server((mgmt_host, api.coordinator_api_mgmt_port)))
        monitors = await stack.enter_async_context(running_components(services, args.component_startup_timeout))
        daemon = asyncio.create_task(CoordinatorDaemon(config, listener).run())
        registration = asyncio.create_task(register_topology(settings))
        try:
            done, _ = await asyncio.wait((daemon, registration, *monitors), return_when=asyncio.FIRST_COMPLETED)
            if registration in done:
                await registration
                print("Topology and serving probes passed; startup complete", flush=True)
                done, _ = await asyncio.wait((daemon, *monitors), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                await task
        finally:
            for task in (registration, daemon):
                task.cancel()
            await asyncio.gather(registration, daemon, return_exceptions=True)


async def serve(args: argparse.Namespace) -> None:
    from motor.common.logger import reconfigure_logging
    from motor.coordinator.render.obfuscation_library import configure_obfuscation_library_path

    from motor.common.utils.port_allocator import apply_coordinator_ports

    config = load_config(args)
    apply_coordinator_ports(config, allocate_conductor_callback=False)
    reconfigure_logging(config.logging_config)
    if config.token_obfuscation_config.enable:
        configure_obfuscation_library_path()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def stop():
        if not task.cancelling():
            task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    try:
        with tempfile.TemporaryDirectory(prefix="mindie-coord-") as directory:
            await run_services(args, config, Path(directory))
    except (OSError, RuntimeError, ValueError) as exc:
        if args.config:
            raise RuntimeError(f"{args.config}: {exc}") from exc
        raise
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


def main() -> None:
    args = parse_args()
    os.environ["ROLE"] = "coordinator"
    os.environ.pop("USER_CONFIG_PATH", None)
    try:
        asyncio.run(serve(args))
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"Coordinator startup failed: {exc}")
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    main()
