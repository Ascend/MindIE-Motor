# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import threading
import time

from motor.common.discovery.errors import DiscoveryUnavailable
from motor.common.discovery.monitor import EndpointMonitor
from motor.common.resources import RegisterMsg, ReregisterMsg, HeartbeatMsg
from motor.common.http.http_client import ConnectionMode, SafeHTTPSClient
from motor.common.logger import get_logger
from motor.common.logger.rate_limited_logger import RateLimitedLogger
from motor.config.controller import ControllerConfig
from motor.config.node_manager import NodeManagerConfig
from motor.config.service_discovery import ServiceDiscoveryConfig

logger = get_logger(__name__)
_rl = RateLimitedLogger(logger)

# --- Persistent heartbeat client (long-lived Keep-Alive connection) ---
# A dedicated, reusable HTTP client with Connection: Keep-Alive avoids the
# overhead and jitter of a fresh TCP handshake on every heartbeat cycle (every
# 3 s).  In active-standby Controller deployments the K8s Service may briefly
# have zero ready endpoints during failover; retries with back-off absorb those
# transients instead of letting a single TCP-level failure ripple into a
# heartbeat timeout.
_HEARTBEAT_CLIENT: SafeHTTPSClient | None = None
_HEARTBEAT_ADDRESS: str | None = None
_HEARTBEAT_CLIENT_LOCK = threading.Lock()  # protects client creation / reset
_HEARTBEAT_REQUEST_LOCK = threading.Lock()  # serialises request+retry+reset on the shared client
_HEARTBEAT_TIMEOUT = 5  # per-request TCP timeout (seconds)
_HEARTBEAT_RETRY_DELAYS = (1, 2)  # back-off between retries (seconds)


def _get_heartbeat_client() -> SafeHTTPSClient:
    """Select one target per attempt and reuse its long-lived heartbeat client."""
    global _HEARTBEAT_CLIENT, _HEARTBEAT_ADDRESS
    client_args = ControllerApiClient._generate_client_args()
    if client_args["address"] != _HEARTBEAT_ADDRESS:
        _reset_heartbeat_client()
    if _HEARTBEAT_CLIENT is not None:
        return _HEARTBEAT_CLIENT

    with _HEARTBEAT_CLIENT_LOCK:
        if _HEARTBEAT_CLIENT is not None:
            return _HEARTBEAT_CLIENT
        _HEARTBEAT_CLIENT = SafeHTTPSClient(
            mode=ConnectionMode.LONG,
            timeout=_HEARTBEAT_TIMEOUT,
            **client_args,
        )
        _HEARTBEAT_ADDRESS = client_args["address"]
        logger.info(
            "Heartbeat HTTP client created (Keep-Alive, timeout=%ds) → %s",
            _HEARTBEAT_TIMEOUT,
            client_args.get("address", "unknown"),
        )
        return _HEARTBEAT_CLIENT


def _reset_heartbeat_client() -> None:
    """Close and discard the shared heartbeat client so the next call creates a fresh one."""
    global _HEARTBEAT_CLIENT, _HEARTBEAT_ADDRESS
    with _HEARTBEAT_CLIENT_LOCK:
        if _HEARTBEAT_CLIENT is not None:
            try:
                _HEARTBEAT_CLIENT.close()
            except Exception:  # nosec B110 — best-effort close on a client we are discarding
                pass
            _HEARTBEAT_CLIENT = None
        _HEARTBEAT_ADDRESS = None


class ControllerApiClient:
    controller_config = ControllerConfig.from_json()
    nodemanager_config = NodeManagerConfig.from_json()
    discovery_config = ServiceDiscoveryConfig.from_json()
    _monitor: EndpointMonitor | None = None

    @classmethod
    def start_discovery(cls) -> None:
        """Start process-owned probing before registration and heartbeat workers."""
        if not cls.uses_probe_discovery():
            return
        if cls._monitor is None:
            cls._monitor = EndpointMonitor("controller", cls.discovery_config, cls.nodemanager_config.mgmt_tls_config)
        cls._monitor.start()

    @classmethod
    def uses_probe_discovery(cls) -> bool:
        return cls.discovery_config.uses_probe("controller")

    @staticmethod
    def reset_heartbeat_client() -> None:
        """Discard the heartbeat connection restored from a snapshot."""
        with _HEARTBEAT_REQUEST_LOCK:
            _reset_heartbeat_client()

    @staticmethod
    def register(register_msg: RegisterMsg) -> bool:
        client_args = {}
        try:
            client_args = ControllerApiClient._generate_client_args()
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                response = client.post("/controller/register", register_msg.model_dump())
        except Exception as e:
            logger.error(
                "Exception occurred while register to controller at %s: %s", client_args.get("address", "unknown"), e
            )
            return False

        if not isinstance(response, dict):
            logger.error("Invalid register response from controller: %s", response)
            return False
        if error := response.get("error"):
            logger.warning("Register rejected by controller: %s", error)
            return False

        logger.info("Register success!")
        return True

    @classmethod
    def plan_provider_exit(cls, payload: dict, *, timeout: float = 10) -> dict:
        with SafeHTTPSClient(timeout=timeout, **cls._generate_client_args()) as client:
            return client.post("/controller/migration/exit-targets", payload)

    @classmethod
    def deregister(cls, job_name: str) -> bool:
        cls.start_discovery()
        # A one-shot CLI has no warm discovery cache. Wait only for the first probe.
        for _ in range(30):
            try:
                client_args = cls._generate_client_args()
                break
            except DiscoveryUnavailable:
                time.sleep(0.1)
        else:
            return False
        try:
            with SafeHTTPSClient(timeout=3, **client_args) as client:
                result = client.post("/controller/deregister", {"job_name": job_name})
        except RuntimeError as exc:
            logger.warning("Failed to deregister instance %s: %s", job_name, exc)
            return False
        return isinstance(result, dict) and result.get("removed") is True

    @staticmethod
    def re_register(re_register_msg: ReregisterMsg):
        client_args = {}
        try:
            client_args = ControllerApiClient._generate_client_args()
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                _ = client.post("/controller/reregister", re_register_msg.model_dump())
                logger.info("Register success!")
                return True
        except Exception as e:
            logger.error(
                "Exception occurred while reregister to controller at %s: %s", client_args.get("address", "unknown"), e
            )
            return False

    @staticmethod
    def report_heartbeat(heartbeat_msg: HeartbeatMsg):
        """Send heartbeat to Controller over a persistent Keep-Alive connection.

        On TCP-level failure the stale client is discarded and up to two retries
        with back-off (1 s, 2 s) are attempted before propagating the exception.

        The shared Keep-Alive client is guarded by a request lock so that
        concurrent callers cannot interleave requests on the same connection
        or reset the client while another thread is using it.
        """
        last_error: Exception | None = None
        total_attempts = 1 + len(_HEARTBEAT_RETRY_DELAYS)

        for attempt in range(total_attempts):
            with _HEARTBEAT_REQUEST_LOCK:
                try:
                    client = _get_heartbeat_client()
                    response = client.post("/controller/heartbeat", heartbeat_msg.model_dump())
                except Exception as exc:
                    last_error = exc
                    # Discard the connection — it may be bound to a stale backend.
                    _reset_heartbeat_client()
                else:
                    # ---- success path ----
                    _rl.record_success("node_manager.controller.report_heartbeat")
                    _rl.emit_periodic(
                        "node_manager.controller.report_heartbeat",
                        "NodeManager->Controller report_heartbeat periodic summary: succeeded {count} times in last 60s",
                        level="DEBUG",
                    )
                    logger.debug(
                        "Heartbeat success (attempt %d/%d), response: %s",
                        attempt + 1,
                        total_attempts,
                        response,
                    )
                    return  # success — exit early

            # Lock released — sleep outside the critical section so other
            # threads can send heartbeats between retry attempts.
            if attempt < len(_HEARTBEAT_RETRY_DELAYS):
                delay = _HEARTBEAT_RETRY_DELAYS[attempt]
                logger.debug(
                    "Heartbeat attempt %d/%d failed (%s), retrying in %ds...",
                    attempt + 1,
                    total_attempts,
                    last_error,
                    delay,
                )
                time.sleep(delay)

        # All attempts exhausted — propagate the last error to the heartbeat loop.
        raise last_error  # type: ignore[misc]

    @staticmethod
    def report_software_fault(fault_data: dict) -> bool:
        """Report a software fault to the Controller.

        Args:
            fault_data: dict with keys: exception_type, exception_message,
                        engine_id, engine_status, pod_ip, node_manager_port,
                        instance_id, additional_info

        Returns:
            True only when the Controller response explicitly carries
            ``data.accepted is True`` — an HTTP 200 without acceptance (or a
            4xx rejection) means the fault was NOT delivered and must not be
            deduplicated by the caller.
        """
        client_args = {}
        try:
            client_args = ControllerApiClient._generate_client_args()
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                response = client.post("/controller/report_software_fault", fault_data)
                payload = response if isinstance(response, dict) else {}
                accepted = payload.get("data", {}).get("accepted")
                if accepted is True:
                    logger.debug("Software fault accepted by controller: %s", payload)
                    return True
                logger.warning(
                    "Software fault not accepted by controller (accepted=%s): %s",
                    accepted,
                    payload,
                )
                return False
        except Exception as e:
            logger.error(
                "Exception occurred while reporting software fault to controller at %s: %s",
                client_args.get("address", "unknown"),
                e,
            )
            return False

    @classmethod
    def _generate_client_args(cls) -> dict[str, str]:
        api_config = cls.controller_config.api_config
        tls_config = cls.nodemanager_config.mgmt_tls_config
        if cls.uses_probe_discovery():
            return {"address": cls._monitor.select("api").address, "tls_config": tls_config}
        address = f"{api_config.controller_api_dns}:{api_config.controller_api_port}"
        client_ars = {"address": f"{address}", "tls_config": tls_config}
        return client_ars
