# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""
MotorBackend: used by the Controller's ccae_reporter.
- Alarms / inventory / readiness → Controller's own API (obs_client + probe_client).
- Metrics → Coordinator's API (coord_client), since all metrics processing is now on the Coordinator side.

The Coordinator's ccae_reporter uses BaseBackend directly.

Address resolution is environment-first, so the Reporter can run as its own
service (no shared Pod with Motor):

| environment variable       | fallback                                              |
|----------------------------|-------------------------------------------------------|
| CONTROLLER_SERVICE_HOST    | $POD_IP                                                |
| CONTROLLER_API_PORT        | motor_controller_config.api_config.controller_api_port |
| CONTROLLER_OBS_PORT        | ...api_config.observability_api_port                   |
| COORDINATOR_SERVICE_HOST   | Env.coordinator_obs_service / $POD_IP / 127.0.0.1      |
| COORDINATOR_MGMT_PORT      | motor_coordinator_config.api_config.coordinator_api_mgmt_port |
| COORDINATOR_OBS_PORT       | motor_coordinator_config.api_config.coordinator_obs_port |

Unset variables keep the previous behaviour (POD_IP + user_config.json ports).
When ``service_discovery_config.probe_ips`` lists a target, the Reporter follows
the same probe path as the other Docker callers and ignores a fixed host.
"""

import os
import base64
import threading

from ccae_reporter.common.logging import Log
from ccae_reporter.common.util import format_address
from ccae_reporter.config import ConfigUtil
from motor.common.discovery.monitor import EndpointMonitor
from motor.common.http.http_client import SafeHTTPSClient
from motor.common.utils.env import Env
from motor.config.service_discovery import ServiceDiscoveryConfig
from .base_backend import BaseBackend

# Align with motor.config.controller.ApiConfig / coordinator.ApiConfig defaults.
_DEFAULT_CONTROLLER_API_PORT = 1026
_DEFAULT_OBSERVABILITY_API_PORT = 1027
_DEFAULT_COORDINATOR_MGMT_PORT = 1026
_DEFAULT_COORDINATOR_OBS_PORT = 1027

CONTROLLER_SERVICE_HOST_ENV = "CONTROLLER_SERVICE_HOST"
CONTROLLER_API_PORT_ENV = "CONTROLLER_API_PORT"
CONTROLLER_OBS_PORT_ENV = "CONTROLLER_OBS_PORT"
COORDINATOR_SERVICE_HOST_ENV = "COORDINATOR_SERVICE_HOST"
COORDINATOR_MGMT_PORT_ENV = "COORDINATOR_MGMT_PORT"
COORDINATOR_OBS_PORT_ENV = "COORDINATOR_OBS_PORT"

_MAX_PORT = 65535


def _env_value(env_name: str) -> str | None:
    raw = os.getenv(env_name)
    if raw is None:
        return None
    value = raw.strip()
    return value or None


def _env_port(env_name: str) -> int | None:
    raw = _env_value(env_name)
    if raw is None:
        return None
    try:
        port = int(raw)
    except ValueError as exc:
        raise RuntimeError("Invalid port in %s: %r (expected int)" % (env_name, raw)) from exc
    if not 0 < port <= _MAX_PORT:
        raise RuntimeError("Invalid port in %s: %r (expected 1-%d)" % (env_name, raw, _MAX_PORT))
    return port


def _resolve_port(env_name: str, config_key: str, default: int) -> tuple[int, str]:
    """Return ``(port, source_key)``; the env variable wins over user_config.json."""
    env_port = _env_port(env_name)
    if env_port is not None:
        return env_port, env_name
    return ConfigUtil.get_config(config_key, default), config_key


def _format_http_address(host: str | None, port: int | None, config_key: str) -> str:
    if not isinstance(port, int):
        raise RuntimeError("Invalid or missing port config %s: %r (expected int)" % (config_key, port))
    if not host:
        raise RuntimeError(
            "Missing host for %s: set the corresponding *_SERVICE_HOST environment variable or $POD_IP" % config_key
        )
    return format_address(host, port)


def _user_config() -> dict:
    if not ConfigUtil.config:
        ConfigUtil.get_config("motor_deploy_config", {})
    config = ConfigUtil.config
    return config if isinstance(config, dict) else {}


def _discovery_config() -> ServiceDiscoveryConfig:
    """Load the same probe settings other Docker callers use."""
    return ServiceDiscoveryConfig.from_user_config(_user_config())


class MotorBackend(BaseBackend):
    def __init__(self, identity: str):
        super().__init__(identity)
        self.logger = Log(__name__).getlog()
        discovery = _discovery_config()
        self._controller_monitor = None
        self._coordinator_monitor = None
        if discovery.uses_probe("controller"):
            self._controller_monitor = EndpointMonitor("controller", discovery)
            self._controller_monitor.start()
        if discovery.uses_probe("coordinator"):
            self._coordinator_monitor = EndpointMonitor("coordinator", discovery)
            self._coordinator_monitor.start()

        pod_ip = os.getenv("POD_IP")
        controller_host = _env_value(CONTROLLER_SERVICE_HOST_ENV) or pod_ip
        coordinator_host = (
            _env_value(COORDINATOR_SERVICE_HOST_ENV) or Env.coordinator_obs_service or pod_ip or "127.0.0.1"
        )

        # Controller observability APIs (alarms, inventory)
        self._obs_port, self._obs_source = _resolve_port(
            CONTROLLER_OBS_PORT_ENV,
            "motor_controller_config.api_config.observability_api_port",
            _DEFAULT_OBSERVABILITY_API_PORT,
        )
        self.obs_client = None
        if self._controller_monitor is None:
            self.obs_client = SafeHTTPSClient(
                address=_format_http_address(controller_host, self._obs_port, self._obs_source)
            )

        # Controller probe API (readiness)
        self._probe_port, self._probe_source = _resolve_port(
            CONTROLLER_API_PORT_ENV,
            "motor_controller_config.api_config.controller_api_port",
            _DEFAULT_CONTROLLER_API_PORT,
        )
        self.probe_client = None
        if self._controller_monitor is None:
            self.probe_client = SafeHTTPSClient(
                address=_format_http_address(controller_host, self._probe_port, self._probe_source)
            )

        # Coordinator management API (readiness) and observability API (metrics)
        self._coord_mgmt_port, self._coord_mgmt_source = _resolve_port(
            COORDINATOR_MGMT_PORT_ENV,
            "motor_coordinator_config.api_config.coordinator_api_mgmt_port",
            _DEFAULT_COORDINATOR_MGMT_PORT,
        )
        self.coord_probe_client = None
        if self._coordinator_monitor is None:
            self.coord_probe_client = SafeHTTPSClient(
                address=_format_http_address(coordinator_host, self._coord_mgmt_port, self._coord_mgmt_source)
            )

        self._coord_port, self._coord_source = _resolve_port(
            COORDINATOR_OBS_PORT_ENV,
            "motor_coordinator_config.api_config.coordinator_obs_port",
            _DEFAULT_COORDINATOR_OBS_PORT,
        )
        self.coord_client = None
        if self._coordinator_monitor is None:
            self.coord_client = SafeHTTPSClient(
                address=_format_http_address(coordinator_host, self._coord_port, self._coord_source)
            )

        # Probe mode may switch hosts; reuse one client per role until the address changes.
        self._probe_client_lock = threading.Lock()
        self._probe_clients: dict[str, tuple[str, SafeHTTPSClient]] = {}

    def _cached_probe_client(self, key: str, address: str):
        with self._probe_client_lock:
            cached = self._probe_clients.get(key)
            if cached is not None and cached[0] == address:
                return cached[1]
            if cached is not None:
                try:
                    cached[1].close()
                except Exception:  # nosec B110 — best-effort close on a client we are discarding
                    pass
            client = SafeHTTPSClient(address=address)
            self._probe_clients[key] = (address, client)
            return client

    def _controller_obs_client(self):
        if self._controller_monitor is None:
            return self.obs_client
        host = self._controller_monitor.select("api").host
        return self._cached_probe_client(
            "controller_obs",
            _format_http_address(host, self._obs_port, self._obs_source),
        )

    def _controller_api_client(self):
        if self._controller_monitor is None:
            return self.probe_client
        host = self._controller_monitor.select("api").host
        return self._cached_probe_client(
            "controller_api",
            _format_http_address(host, self._probe_port, self._probe_source),
        )

    def _coordinator_obs_client(self):
        if self._coordinator_monitor is None:
            return self.coord_client
        snapshot = self._coordinator_monitor.select(
            "observability" if "observability" in self._coordinator_monitor.members[0].ports else "management"
        )
        host = snapshot.host
        return self._cached_probe_client(
            "coordinator_obs",
            _format_http_address(host, self._coord_port, self._coord_source),
        )

    def _coordinator_mgmt_client(self):
        if self._coordinator_monitor is None:
            return self.coord_probe_client
        host = self._coordinator_monitor.select("management").host
        return self._cached_probe_client(
            "coordinator_mgmt",
            _format_http_address(host, self._coord_mgmt_port, self._coord_mgmt_source),
        )

    def fetch_alarm_info(self) -> list:
        if not self.is_alive():
            self.logger.warning("CCAE is not alive, skip fetching alarms info")
            return []
        url = "/observability/alarms"
        try:
            response = self._controller_obs_client().do_get(
                "%s?source_id=%s" % (url, os.getenv('NORTH_PLATFORM', 'ccae_reporter'))
            )
            if response.status_code != 200:
                self.logger.error("Failed to fetch alarms info from %s", url)
                return []
            alarm_info = response.json()
            data = alarm_info.get("data")
            return data.get("alarms", [])
        except Exception as e:
            self.logger.error("Failed to fetch alarms info from %s: %s", url, e)
            return []

    def fetch_inventory_info(self, model_id: str) -> dict:
        inventory_url = "/observability/inventory"
        try:
            response = self._controller_obs_client().do_get(inventory_url)
            if response.status_code != 200:
                self.logger.error("Failed to fetch inventory info from %s", inventory_url)
                return {}
            inventory_info = response.json()
            data = inventory_info.get("data")
            if data:
                metric_info = self._fetch_metrics_info()
                if metric_info:
                    data["metrics"] = {"metric": base64.b64encode(metric_info.encode()).decode(), "metricPeriod": 1}
                else:
                    data["metrics"] = {"metric": "", "metricPeriod": 1}
                data["modelID"] = model_id
            return {
                "componentType": 0 if self.identity == "Controller" else 1,
                "modelServiceInfo": [data],
            }
        except Exception as e:
            self.logger.error("Failed to fetch inventory info from %s: %s", inventory_url, e)
            return {}

    def is_alive(self) -> bool:
        url = "/readiness"
        try:
            client = (
                self._coordinator_mgmt_client()
                if self.identity == "Coordinator"
                else self._controller_api_client()
            )
            response = client.do_get(url)
            if response.status_code != 200:
                return False
            return True
        except Exception as e:
            self.logger.error("Failed to check liveness from %s: %s", url, e)
            return False

    def terminate_instance(
        self,
        instance_id: int,
        reason: str,
        *,
        p_instance_id: int | None = None,
        precision_alarm_clear: bool = False,
    ) -> bool:
        if not self.is_alive():
            self.logger.warning("Controller not ready (readiness), skip terminate_instance")
            return False
        try:
            payload = {"instance_id": instance_id, "reason": reason}
            if p_instance_id is not None:
                payload["p_instance_id"] = p_instance_id
            if precision_alarm_clear:
                payload["precision_alarm_clear"] = True
            response = self._controller_api_client().do_post(
                "/controller/terminate_instance",
                payload,
            )
            if response.status_code != 200:
                self.logger.error(
                    "terminate_instance HTTP %s: %s",
                    response.status_code,
                    getattr(response, "text", ""),
                )
                return False
            body = response.json()
            if isinstance(body, dict) and body.get("error"):
                self.logger.error("terminate_instance error: %s", body.get("error"))
                return False
            data = body.get("data") if isinstance(body, dict) else None
            if precision_alarm_clear and isinstance(data, dict) and not data.get("precision_alarm_cleared"):
                self.logger.warning(
                    "terminate_instance: precision alarm not cleared instance_id=%s p_id=%s data=%s",
                    instance_id,
                    p_instance_id,
                    data,
                )
            return True
        except Exception as e:
            self.logger.error("terminate_instance failed: %s", e)
            return False

    def check_instance_exists(self, instance_id: int) -> bool | None:
        """Return whether *instance_id* is known to Controller; None when check is unavailable."""
        if instance_id <= 0:
            return True
        if not self.is_alive():
            self.logger.warning("Controller not ready (readiness), skip check_instance_exists")
            return None
        try:
            response = self._controller_api_client().do_post(
                "/controller/check_instance",
                {"instance_id": instance_id},
            )
            if response.status_code != 200:
                self.logger.error(
                    "check_instance_exists HTTP %s: %s",
                    response.status_code,
                    getattr(response, "text", ""),
                )
                return None
            body = response.json()
            if not isinstance(body, dict) or "exists" not in body:
                self.logger.error("check_instance_exists invalid body: %r", body)
                return None
            return bool(body["exists"])
        except Exception as e:
            self.logger.error("check_instance_exists failed: %s", e)
            return None

    def _fetch_metrics_info(self) -> str:
        """Fetch metrics from Coordinator (all metrics are now served by Coordinator)."""
        metrics_url = "/metrics"
        try:
            response = self._coordinator_obs_client().do_get(metrics_url)
            if response.status_code != 200:
                self.logger.error("Failed to fetch metrics info from %s", metrics_url)
                return ""
            return response.text
        except Exception as e:
            self.logger.error("Failed to fetch metrics info from %s: %s", metrics_url, e)
            return ""
