# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Pod-local coordination of planned HTTP/1.1 connection draining."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any

CONNECTION_DRAIN_PATH = "/connection-drain"
DRAIN_DIRECTORY_ENV = "MOTOR_COORDINATOR_DRAIN_DIR"
_REPORT_MAX_AGE = 3.0
_ROUTE_PROPAGATION_SECONDS = 10


def drain_directory() -> Path | None:
    directory = os.getenv(DRAIN_DIRECTORY_ENV)
    return Path(directory) if directory else None


def drain_status(directory: Path, worker_count: int) -> dict[str, Any]:
    requested = (directory / "requested").is_file()
    workers = {}
    if requested:
        for index in range(worker_count):
            try:
                report = json.loads((directory / f"worker-{index}.json").read_text(encoding="utf-8"))
                if time.monotonic() - report["timestamp"] <= _REPORT_MAX_AGE:
                    workers[index] = report["pending"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return {
        "requested": requested,
        "observed_workers": len(workers),
        "expected_workers": worker_count,
        "drained": requested and 0 < worker_count == len(workers) and not any(workers.values()),
    }


async def watch_connection_drain(server: Any, directory: Path, worker_index: int) -> None:
    """Stop accepting connections without stopping the Worker or its metaserver."""
    report = directory / f"worker-{worker_index}.json"
    report.unlink(missing_ok=True)
    temporary = directory / f"worker-{worker_index}-{os.getpid()}.tmp"
    while not (directory / "requested").is_file() or not server.started:
        await asyncio.sleep(0.2)
    for listener in server.servers:
        listener.close()
    while True:
        # Account for protocol instances accepted immediately before the listener closed.
        for connection in tuple(server.server_state.connections):
            connection.shutdown()
        pending = len(server.server_state.connections) + len(server.server_state.tasks)
        temporary.write_text(
            json.dumps({"timestamp": time.monotonic(), "pending": pending}),
            encoding="utf-8",
        )
        temporary.replace(report)
        await asyncio.sleep(0.2)


def wait_for_prestop_drain(sample: Callable[[float], dict[str, Any]], deadline: float) -> bool:
    """Wait for all Workers to acknowledge that they have drained."""
    last_status: Any = "no sample"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            last_status = sample(min(3.0, remaining))
            if last_status.get("drained") is True and time.monotonic() < deadline:
                return True
        except (OSError, RuntimeError, ValueError) as error:
            last_status = str(error)
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    from motor.common.logger import get_logger

    get_logger(__name__).warning("Coordinator preStop drain timed out. Last status: %s", last_status)
    return False


def main() -> None:
    """Run the Coordinator Pod's Kubernetes preStop hook."""
    from motor.common.http.http_client import SafeHTTPSClient
    from motor.common.utils.net import format_address
    from motor.config.coordinator import CoordinatorConfig, MGMT_API_KEY_HEADER

    deadline = time.monotonic() + 570
    config = CoordinatorConfig.from_json(
        os.path.join(os.environ.get("CONFIG_PATH", "/usr/local/Ascend/Motor/conf"), "user_config.json")
    )
    pod_ip = os.environ["POD_IP"]
    management_address = format_address(pod_ip, config.api_config.coordinator_api_mgmt_port)
    key_config = config.mgmt_api_key_config
    headers = {MGMT_API_KEY_HEADER: key_config.load_api_key()} if key_config.enable_api_key else {}
    drain_requested = False

    def request_timeout(timeout: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Coordinator connection drain deadline expired")
        return min(timeout, remaining)

    def sample(timeout: float) -> dict[str, Any]:
        nonlocal drain_requested
        try:
            with SafeHTTPSClient(
                address=management_address,
                tls_config=config.mgmt_tls_config,
                timeout=request_timeout(timeout),
                headers=headers,
            ) as client:
                client.session.trust_env = False
                if not drain_requested:
                    client.do_post(CONNECTION_DRAIN_PATH)
                    drain_requested = True
                    client.timeout = request_timeout(timeout)
                state = client.get(CONNECTION_DRAIN_PATH)
        except Exception as error:
            raise RuntimeError("Coordinator connection drain management request failed") from error
        if not isinstance(state, dict):
            raise ValueError("Invalid Coordinator connection drain response")
        return state

    # EndpointSlice withdrawal and preStop start concurrently.
    time.sleep(min(_ROUTE_PROPAGATION_SECONDS, max(0, deadline - time.monotonic())))
    wait_for_prestop_drain(sample, deadline)


if __name__ == "__main__":
    main()
