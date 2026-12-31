# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import ipaddress
import os
import threading
import time
from collections.abc import Callable
from typing import Any

import requests

from motor.common.discovery.errors import DiscoveryUnavailable
from motor.common.discovery.monitor import EndpointMonitor
from motor.common.resources import EventType, InsEventMsg
from motor.common.http.http_client import ConnectionMode, SafeHTTPSClient
from motor.common.logger import get_logger
from motor.common.logger.rate_limited_logger import RateLimitedLogger
from motor.common.utils.net import format_address
from motor.config.controller import ControllerConfig
from motor.config.coordinator import CoordinatorConfig, MGMT_API_KEY_HEADER
from motor.config.service_discovery import ServiceDiscoveryConfig
from motor.controller.api_client.dual_metrics import merge_pod_metrics

logger = get_logger(__name__)
_rl = RateLimitedLogger(logger)

# --- Persistent client for instance-refresh pushes (Keep-Alive) ---
_REFRESH_CLIENT: SafeHTTPSClient | None = None
_REFRESH_CLIENT_LOCK = threading.Lock()  # protects client creation / reset
_REFRESH_REQUEST_LOCK = threading.Lock()  # serialises request+retry+reset on the shared client
_REFRESH_TIMEOUT = 3  # per-request TCP timeout (seconds)
# After failover the Coordinator Service still points at the isolated old master
# (or at no Ready endpoint). SET must go to the new master's pod IP until kubelet
# updates endpoints. None means the configured Service DNS.
_REFRESH_HOST_OVERRIDE: str | None = None
_COORDINATOR_POD_LABEL = "app=mindie-motor-coordinator"
_COORDINATOR_POD_PREFIX = "mindie-motor-coordinator"
# Label distinguishing one Motor service from another inside a shared namespace.
_MOTOR_SERVICE_LABEL = "motor.mindie.io/service"
_POD_IP_CACHE_TTL_SEC = 5.0
_POD_IP_CACHE_LOCK = threading.Lock()
_POD_IP_CACHE_AT = 0.0
_POD_IP_CACHE: tuple[str, ...] = ()
# A successful full SET establishes the per-replica baseline. A failed incremental invalidates it.
_POD_REVISIONS: dict[str, tuple] = {}
_SYNCED_REVISIONS: dict[str, tuple] = {}
_K8S_CLIENT = None
_PUSH_TIMEOUT_SEC = 2.0


def _get_refresh_client() -> SafeHTTPSClient:
    """Return a shared long-lived HTTP client for instance-refresh pushes."""
    global _REFRESH_CLIENT
    if _REFRESH_CLIENT is not None:
        return _REFRESH_CLIENT

    with _REFRESH_CLIENT_LOCK:
        if _REFRESH_CLIENT is not None:
            return _REFRESH_CLIENT
        client_args = CoordinatorApiClient._generate_client_args()
        _REFRESH_CLIENT = SafeHTTPSClient(
            mode=ConnectionMode.LONG,
            timeout=_REFRESH_TIMEOUT,
            **client_args,
        )
        logger.info(
            "Instance-refresh HTTP client created (Keep-Alive, timeout=%ds) → %s",
            _REFRESH_TIMEOUT,
            client_args.get("address", "unknown"),
        )
        return _REFRESH_CLIENT


def _reset_refresh_client() -> None:
    """Close and discard the shared refresh client."""
    global _REFRESH_CLIENT
    with _REFRESH_CLIENT_LOCK:
        if _REFRESH_CLIENT is not None:
            try:
                _REFRESH_CLIENT.close()
            except Exception:  # nosec B110 — best-effort close on a client we are discarding
                pass
            _REFRESH_CLIENT = None


def _parse_refresh_host(host: str | None) -> str | None:
    """Accept a pod IP (v4/v6). Service DNS and empty values are ignored."""
    if not host:
        return None
    stripped = host.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    try:
        ipaddress.ip_address(stripped)
    except ValueError:
        logger.warning("Ignoring non-IP Coordinator refresh host %r", host)
        return None
    return stripped


def _k8s_client():
    global _K8S_CLIENT
    if _K8S_CLIENT is None:
        from motor.controller.fault_tolerance.k8s.k8s_client import K8sClient

        _K8S_CLIENT = K8sClient()
    return _K8S_CLIENT


def _list_coordinator_pod_ips() -> list[str]:
    """Discover Coordinator pod IPs so SET/ADD can reach standby before it is Ready."""
    global _POD_IP_CACHE_AT, _POD_IP_CACHE, _POD_REVISIONS
    now = time.monotonic()
    with _POD_IP_CACHE_LOCK:
        if _POD_IP_CACHE and now - _POD_IP_CACHE_AT < _POD_IP_CACHE_TTL_SEC:
            return list(_POD_IP_CACHE)
    namespace = os.getenv("POD_NAMESPACE", "").strip()
    if not namespace:
        return []
    try:
        k8s = _k8s_client()
        # The deployer injects a service-scoped selector so that a sibling Motor service in
        # the same namespace is never a candidate target.
        label = os.getenv("COORDINATOR_POD_LABEL", "").strip() or _COORDINATOR_POD_LABEL
        revisions: dict[str, tuple] = {}
        kwargs = {"pod_revisions": revisions} if CoordinatorApiClient.is_dual_active() else {}
        ips = k8s.list_pod_ips(namespace, label_selector=label, **kwargs)
        if not ips and label == _COORDINATOR_POD_LABEL:
            # Name-prefix is a fallback, not an ownership test ("a" also matches "ab"), so
            # restrict it to pods outside the named-service label space.
            ips = k8s.list_pod_ips(
                namespace,
                label_selector=f"!{_MOTOR_SERVICE_LABEL}",
                name_prefix=_COORDINATOR_POD_PREFIX,
                **kwargs,
            )
    except Exception as e:
        logger.warning("Failed to list Coordinator pod IPs: %s", e)
        return []
    unique = tuple(dict.fromkeys(ips))
    with _POD_IP_CACHE_LOCK:
        _POD_IP_CACHE_AT = now
        _POD_IP_CACHE = unique
        _POD_REVISIONS = revisions
    return list(unique)


def _instance_refresh_hosts() -> list[str | None]:
    """Targets for instance refresh: new-master override first, then every pod IP."""
    monitor = CoordinatorApiClient._monitor
    if CoordinatorApiClient.uses_probe_discovery():
        return [endpoint.host for endpoint in monitor.members]
    ordered: list[str] = []
    override = _REFRESH_HOST_OVERRIDE
    if override:
        ordered.append(override)
    for ip in _list_coordinator_pod_ips():
        if ip not in ordered:
            ordered.append(ip)
    if ordered:
        return ordered
    return [None]


class CoordinatorApiClient:
    controller_config = ControllerConfig.from_json()
    coordinator_config = CoordinatorConfig.from_json()
    discovery_config = ServiceDiscoveryConfig.from_json()
    _monitor: EndpointMonitor | None = None
    _roster_recovery_until: float | None = None
    _instance_refresh_filter: Callable[[InsEventMsg], InsEventMsg | None] | None = None

    @classmethod
    def register_instance_refresh_filter(cls, event_filter: Callable[[InsEventMsg], InsEventMsg | None]) -> None:
        """Set the filter that can update or suppress each outgoing instance refresh."""
        with _REFRESH_REQUEST_LOCK:
            cls._instance_refresh_filter = event_filter

    @classmethod
    def _prepare_instance_refresh_for_send(cls, event_msg: InsEventMsg) -> InsEventMsg | None:
        event_filter = cls._instance_refresh_filter
        return event_filter(event_msg) if event_filter is not None else event_msg

    @classmethod
    def is_dual_active(cls) -> bool:
        """Keep the existing refresh and metrics paths for older Coordinator configurations."""
        return getattr(cls.coordinator_config, "dual_active_enabled", False) is True

    @classmethod
    def uses_probe_discovery(cls) -> bool:
        return cls.discovery_config.uses_probe("coordinator")

    @classmethod
    def start_discovery(cls) -> None:
        """Start this process's monitor before business modules begin sending."""
        if not cls.uses_probe_discovery() or cls._monitor is not None:
            return
        if cls.controller_config.observability_config.observability_enable:
            ports = cls.discovery_config.endpoints["coordinator"][0].ports
            if "observability" not in ports:
                raise ValueError("Coordinator endpoints require observability ports when observability is enabled")
        cls._monitor = EndpointMonitor("coordinator", cls.discovery_config, cls.controller_config.mgmt_tls_config)
        cls._monitor.start()

    @staticmethod
    def reset_refresh_client() -> None:
        """Drop the shared instance-refresh Keep-Alive client.

        Coordinator Service endpoints change after master/standby failover.
        Reusing a TCP connection pinned to an isolated pod delays SET until that
        connection times out.
        """
        _reset_refresh_client()

    @staticmethod
    def set_refresh_host(host: str | None) -> None:
        """Send later instance-refresh POSTs to this Coordinator pod IP.

        Pass None to go back to coordinator_api_dns. A non-IP string is ignored
        and does not clear an already-set pod IP.
        """
        if CoordinatorApiClient.uses_probe_discovery():
            return
        global _REFRESH_HOST_OVERRIDE
        if host is None:
            parsed: str | None = None
        else:
            parsed = _parse_refresh_host(host)
            if parsed is None:
                return
        changed = False
        with _REFRESH_CLIENT_LOCK:
            if _REFRESH_HOST_OVERRIDE != parsed:
                _REFRESH_HOST_OVERRIDE = parsed
                changed = True
        if changed:
            _reset_refresh_client()
            if parsed:
                logger.warning("Instance refresh target switched to new Coordinator master %s", parsed)

    @staticmethod
    def get_refresh_host() -> str | None:
        if CoordinatorApiClient.uses_probe_discovery():
            return None
        return _REFRESH_HOST_OVERRIDE

    @staticmethod
    def clear_refresh_host(expected: str) -> bool:
        """Clear the pod-IP pin only if it still matches ``expected``."""
        global _REFRESH_HOST_OVERRIDE
        with _REFRESH_CLIENT_LOCK:
            if not expected or _REFRESH_HOST_OVERRIDE != expected:
                return False
            _REFRESH_HOST_OVERRIDE = None
        _reset_refresh_client()
        logger.warning("Coordinator pod %s unreachable; instance refresh falls back to Service DNS", expected)
        return True

    @classmethod
    def _defer_initial_set(cls, host: str | None, client: SafeHTTPSClient, msg: InsEventMsg) -> bool:
        """During Controller recovery, let live instances re-register before replacing a peer's roster."""
        now = time.monotonic()
        if cls._roster_recovery_until is None:
            # Start at the first SET, not process import. A lost instance must not block repair forever.
            cls._roster_recovery_until = now + cls.controller_config.instance_config.instance_heartbeat_timeout
        if now >= cls._roster_recovery_until:
            return False
        if host is None:
            # The Service can route the GET and SET to different pods.
            return True
        known = {instance.id for instance in msg.instances}
        return any(
            item["pool"] == "available" and item["id"] not in known for item in client.get("/instances")["instances"]
        )

    @staticmethod
    def unsynced_targets() -> list[str]:
        """Find new, restarted or out-of-sync peers without probing the load-balanced Service."""
        hosts = [host for host in _instance_refresh_hosts() if host is not None]
        with _REFRESH_REQUEST_LOCK:
            for old in _SYNCED_REVISIONS.keys() - set(hosts):
                _SYNCED_REVISIONS.pop(old)
            return [host for host in hosts if _SYNCED_REVISIONS.get(host) != _POD_REVISIONS.get(host, ())]

    @staticmethod
    def send_instance_refresh(event_msg: InsEventMsg, *, targets: list[str] | None = None) -> bool:
        """Push an instance event to every reachable Coordinator.

        Standby must receive SET/ADD before it is Ready, otherwise it cannot
        join the inference Service and the 30s check hits an empty window.
        Isolated old-master IPs time out quickly and are skipped.
        Standby accepts any success. Dual-active requires individual acknowledgements.
        """
        dual = CoordinatorApiClient.is_dual_active()
        hosts = _instance_refresh_hosts() if targets is None else targets
        if dual and (not hosts or None in hosts):
            with _REFRESH_REQUEST_LOCK:
                _SYNCED_REVISIONS.clear()
        last_error: Exception | None = None
        last_address = "unknown"
        any_ok = False
        deferred = False

        for host in hosts:
            with _REFRESH_REQUEST_LOCK:
                try:
                    outgoing = CoordinatorApiClient._prepare_instance_refresh_for_send(event_msg)
                    if outgoing is None:
                        return True
                    revision = _POD_REVISIONS.get(host, ())
                    args = CoordinatorApiClient._generate_client_args(host=host)
                    last_address = args.get("address", "unknown")
                    with SafeHTTPSClient(
                        mode=ConnectionMode.SHORT,
                        timeout=_PUSH_TIMEOUT_SEC,
                        **args,
                    ) as client:
                        if (
                            dual
                            and outgoing.event == EventType.SET
                            and _SYNCED_REVISIONS.get(host) != revision
                            and CoordinatorApiClient._defer_initial_set(host, client, outgoing)
                        ):
                            # Leave this peer unsynced. EventPusher retries with the latest snapshot.
                            deferred = True
                            continue
                        response = client.post("/instances/refresh", data=outgoing.model_dump())
                    response_text = response.get("text") if isinstance(response, dict) else response
                    if outgoing.instances:
                        job_names = [instance.job_name for instance in outgoing.instances]
                        job_names_str = ", ".join(job_names)
                        logger.info(
                            "Event pushed type: %s, job names: [%s], response: %s address=%s",
                            event_msg.event,
                            job_names_str,
                            response_text,
                            last_address,
                        )
                    else:
                        logger.info(
                            "Event pushed type: %s, push all instances, response: %s address=%s",
                            event_msg.event,
                            response_text,
                            last_address,
                        )
                    if dual and host and outgoing.event == EventType.SET:
                        _SYNCED_REVISIONS[host] = revision
                    any_ok = True
                except Exception as e:
                    if dual and host:
                        _SYNCED_REVISIONS.pop(host, None)
                    last_error = e
                    logger.warning(
                        "Instance refresh to %s failed: %s",
                        last_address if last_address != "unknown" else host or "service-dns",
                        e,
                    )
                    _reset_refresh_client()

        if dual:
            # DNS may have forwarded to either peer. Never credit both, or replay a failed
            # target's event blindly via the Service. The pusher will repair by pod IP.
            return any_ok and not deferred and last_error is None and None not in hosts
        if any_ok:
            return True

        if not CoordinatorApiClient.uses_probe_discovery() and None not in hosts:
            logger.warning("All Coordinator pod-IP refreshes failed; retrying via Service DNS")
            with _REFRESH_REQUEST_LOCK:
                try:
                    outgoing = CoordinatorApiClient._prepare_instance_refresh_for_send(event_msg)
                    if outgoing is None:
                        return True
                    args = CoordinatorApiClient._generate_client_args(host=None)
                    last_address = args.get("address", "unknown")
                    with SafeHTTPSClient(
                        mode=ConnectionMode.SHORT,
                        timeout=_PUSH_TIMEOUT_SEC,
                        **args,
                    ) as client:
                        client.post("/instances/refresh", data=outgoing.model_dump())
                    return True
                except Exception as e:
                    last_error = e
                    logger.warning("Instance refresh via Service DNS failed: %s", e)
                    _reset_refresh_client()

        _rl.error_window(
            "coordinator.send_instance_refresh",
            "Exception occurred while pushing event to %s: %s" % (last_address, last_error),
            window_sec=60,
        )
        return False

    @staticmethod
    def notify_precision_alarm_cleared(
        p_instance_id: int | None,
        d_instance_id: int,
    ) -> bool:
        """Ask Coordinator to drop precision alarm state for a PD group."""
        try:
            client_args = CoordinatorApiClient._generate_client_args()
        except DiscoveryUnavailable as e:
            logger.warning(
                "Coordinator precision alarm_cleared unavailable pd_group=(%s,%s): %s",
                p_instance_id,
                d_instance_id,
                e,
            )
            return False
        payload = {
            "p_instance_id": p_instance_id,
            "d_instance_id": d_instance_id,
        }
        try:
            with SafeHTTPSClient(timeout=3, **client_args) as client:
                response = client.do_post("/precision/alarm_cleared", data=payload)
                if response.status_code != 200:
                    logger.warning(
                        "Coordinator precision alarm_cleared HTTP %s pd_group=(%s,%s)",
                        response.status_code,
                        p_instance_id,
                        d_instance_id,
                    )
                    return False
                body = response.json()
                data = body.get("data") if isinstance(body, dict) else None
                dismissed = isinstance(data, dict) and bool(data.get("dismissed"))
                if not dismissed:
                    logger.warning(
                        "Coordinator precision alarm_cleared not dismissed pd_group=(%s,%s) body=%s",
                        p_instance_id,
                        d_instance_id,
                        body,
                    )
                    return False
                logger.info(
                    "Coordinator precision alarm_cleared ok pd_group=(%s,%s)",
                    p_instance_id,
                    d_instance_id,
                )
                return True
        except requests.HTTPError as e:
            status_code = getattr(e.response, "status_code", "unknown")
            logger.warning(
                "Coordinator precision alarm_cleared HTTP %s pd_group=(%s,%s)",
                status_code,
                p_instance_id,
                d_instance_id,
            )
            return False
        except Exception as e:
            logger.warning(
                "Coordinator precision alarm_cleared failed pd_group=(%s,%s): %s",
                p_instance_id,
                d_instance_id,
                e,
            )
            return False

    @staticmethod
    def query_status(params: dict[str, str] | None = None) -> dict[str, str]:
        monitor = CoordinatorApiClient._monitor
        if CoordinatorApiClient.uses_probe_discovery():
            return {"ready": monitor.select("management").ready}
        client_ars = CoordinatorApiClient._generate_client_args(include_mgmt_api_key=False)
        address = client_ars.get("address", "unknown")
        try:
            client = SafeHTTPSClient(**client_ars, timeout=3)
            response = client.get("/readiness", params=params)
            _rl.record_success("controller.coordinator.query_status")
            _rl.emit_periodic(
                "controller.coordinator.query_status",
                "Controller->Coordinator query_status periodic summary: succeeded {count} times in last 60s",
                level="DEBUG",
            )
            return response
        except Exception as e:
            # Rate-limit: the heartbeat detector runs frequently and repeated
            # connection failures flood the log.  Collapse into periodic summaries.
            _rl.error_window(
                "coordinator.query_status",
                "Controller->Coordinator query_status failed. address=%s, error=%s" % (address, e),
                window_sec=60,
            )
            raise e

    @classmethod
    def query_instance_pool(cls, instance_id: int) -> str | None:
        """Read the instance pool from the existing Coordinator instance list."""
        with SafeHTTPSClient(**cls._generate_client_args(), timeout=3) as client:
            instances = client.get("/instances")["instances"]
        return next((item["pool"] for item in instances if item["id"] == instance_id), None)

    @staticmethod
    def get_metrics(metrics_type: str = "full", role: str | None = None) -> str | None:
        """
        Get metrics from Coordinator. Internal API, not exposed via Controller HTTP.
        Calls GET /metrics?type=<metrics_type>&role=<role>.
        Returns Prometheus text, or None on failure.
        """
        api = CoordinatorApiClient
        if api.is_dual_active() and not api.uses_probe_discovery():
            ips = sorted(set(_list_coordinator_pod_ips()))
            if ips:
                if metrics_type in {"instance", "role", "dp", "node"}:
                    # These views contain only shared engine metrics. Keep their schema unchanged.
                    for ip in ips:
                        data = api._get_pod_metrics(metrics_type, role, ip)
                        if data:
                            return data
                    return None
                samples = {}
                for ip in ips:
                    # Request engine metrics only until one Pod responds.
                    kind = "motor" if any(samples.values()) else metrics_type
                    samples[ip] = api._get_pod_metrics(kind, role, ip)
                return merge_pod_metrics(samples)
        return api._get_pod_metrics(metrics_type, role)

    @staticmethod
    def _get_pod_metrics(metrics_type: str, role: str | None, host: str | None = None) -> str | None:
        client = None
        address = "unknown"
        try:
            build_args = CoordinatorApiClient._generate_obs_client_args
            client_ars = build_args(host) if host else build_args()
            address = client_ars.get("address", "unknown")
            client = SafeHTTPSClient(**client_ars, timeout=5.0)
            url = f"/metrics?type={metrics_type}"
            if role:
                url += f"&role={role}"
            response = client.do_get(url)
            if response and response.ok:
                metrics_key = f"controller.coordinator.get_metrics.{metrics_type}.{role or 'all'}"
                logger.debug(
                    "Controller->Coordinator get_metrics success. address=%s, "
                    "metrics_type=%s, role=%s, status_code=%s, size=%s",
                    address,
                    metrics_type,
                    role,
                    response.status_code,
                    len(response.text),
                )
                _rl.record_success(metrics_key)
                _rl.emit_periodic(
                    metrics_key,
                    "Controller->Coordinator get_metrics periodic summary: succeeded {count} times in last 60s",
                    level="DEBUG",
                )
                return response.text
            logger.warning(
                "Controller->Coordinator get_metrics non-2xx. address=%s, metrics_type=%s, role=%s, status_code=%s",
                address,
                metrics_type,
                role,
                getattr(response, "status_code", "unknown"),
            )
            return None
        except Exception as e:
            logger.error(
                "Controller->Coordinator get_metrics failed. address=%s, "
                "metrics_type=%s, role=%s, error=%s. "
                "Possible causes: 1) coordinator down 2) network issue. "
                "Check: ping %s.",
                address,
                metrics_type,
                role,
                e,
                address,
            )
            return None
        finally:
            if client is not None:
                client.close()

    @classmethod
    def _generate_client_args(
        cls,
        include_mgmt_api_key: bool = True,
        host: str | None = None,
    ) -> dict[str, Any]:
        tls_config = cls.controller_config.mgmt_tls_config
        monitor = cls._monitor
        if cls.uses_probe_discovery():
            if host is not None:
                endpoint = next(item for item in monitor.members if item.host == host)
                address = endpoint.address("management")
            else:
                address = monitor.select("management").address
        else:
            api_config = cls.coordinator_config.api_config
            target = host or _REFRESH_HOST_OVERRIDE
            if target:
                address = format_address(target, api_config.coordinator_api_mgmt_port)
            else:
                address = f"{api_config.coordinator_api_dns}:{api_config.coordinator_api_mgmt_port}"
        client_args: dict[str, Any] = {"address": address, "tls_config": tls_config}
        mgmt_api_key_config = cls.coordinator_config.mgmt_api_key_config
        if include_mgmt_api_key and mgmt_api_key_config.enable_api_key:
            client_args["headers"] = {MGMT_API_KEY_HEADER: mgmt_api_key_config.load_api_key()}
        return client_args

    @classmethod
    def _generate_obs_client_args(cls, host: str | None = None) -> dict[str, str]:
        monitor = cls._monitor
        if cls.uses_probe_discovery():
            snapshot = monitor.select("observability")
            return {"address": snapshot.address, "tls_config": cls.controller_config.mgmt_tls_config}
        tls_config = cls.controller_config.mgmt_tls_config
        api_config = cls.coordinator_config.api_config
        if host:
            return {"address": format_address(host, api_config.coordinator_obs_port), "tls_config": tls_config}
        address = f"{api_config.coordinator_api_obs_dns}:{api_config.coordinator_obs_port}"
        return {"address": f"{address}", "tls_config": tls_config}
