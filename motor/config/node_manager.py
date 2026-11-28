# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import os
import json
import ipaddress
import re
from typing import Any
from enum import Enum
from dataclasses import dataclass, field, asdict
from pathlib import Path

from motor.common.resources.instance import FtCapabilitySnapshot, ParallelConfig, PDRole
from motor.common.resources.dispatch import (
    DISPATCH_PROFILE_KEY,
    DispatchPlan,
    DispatchProfile,
    classify_vllm_dispatch_profile,
    dispatch_capabilities_for_profile,
    supports_vllm_decode_colocation,
)
from motor.config.resolver import ConfigResolver
from motor.config.tls_config import TLSConfig
from motor.common.utils.env import Env
from motor.common.utils.patch_check import safe_open
from motor.common.logger import get_logger
from motor.config.config_utils import (
    FAULT_TOLERANCE_CONFIG_KEY,
    fast_recovery_budget,
    ConfigKey,
    format_config_summary_header,
    raise_if_config_errors,
    reload_dataclass_config_from_json,
    save_instance_config_to_json,
    _update_tls_config,
    MGMT_TLS_CONFIG,
)
from motor.config.log_config import LoggingConfig
from motor.config.port_allocator_config import PortAllocatorConfig


FILE_ENCODING = "utf-8"

PP = "pp_size"
TP = "tp_size"
DP = "dp_size"
BASIC_CONFIG_KEY = "basic_config"
SNAPSHOT_CONFIG_KEY = "snapshot_config"
PARALLEL_CONFIG_KEY = "parallel_config"
MOTOR_NODE_MANAGER_CONFIG_KEY = "motor_nodemanger_config"
MOTOR_ENGINE_ENCODE_CONFIG_KEY = "motor_engine_encode_config"
MOTOR_ENGINE_PREFILL_CONFIG_KEY = "motor_engine_prefill_config"
MOTOR_ENGINE_DECODE_CONFIG_KEY = "motor_engine_decode_config"
MOTOR_ENGINE_UNION_CONFIG_KEY = "motor_engine_union_config"
MOTOR_CONTAINER_SNAPSHOT_CONFIG_KEY = "motor_container_snapshot_config"
MOTOR_CONTROLLER_CONFIG_KEY = "motor_controller_config"
VLLM_STARTUP_ACCELERATION_CONFIG_KEY = "vllm_startup_acceleration_config"
ENGINE_CONFIG_KEY = "engine_config"
KV_EVENTS_CONFIG_KEY = "kv-events-config"
KV_EVENTS_CONFIG_UNDERSCORE_KEY = "kv_events_config"
KV_EVENTS_ENDPOINT_KEY = "endpoint"
KV_EVENTS_REPLAY_ENDPOINT_KEY = "replay_endpoint"
KV_TRANSFER_CONFIG_KEY = "kv_transfer_config"
KV_CONNECTOR_KEY = "kv_connector"
MULTICONNECTOR = "MultiConnector"
KV_CONNECTOR_EXTRA_CONFIG_KEY = "kv_connector_extra_config"
CONNECTORS_KEY = "connectors"
KV_PORT_KEY = "kv_port"
DISAGGREGATION_BOOTSTRAP_PORT_KEY = "disaggregation_bootstrap_port"
DISAGGREGATION_BOOTSTRAP_PORT_CLI_KEY = "disaggregation-bootstrap-port"
SERVER_LIST = "server_list"
DEVICE = "device"
HARDWARE_TYPE_KEY = "hardware_type"
MODEL_NAME_KEY = "model_name"
ENGINE_TYPE_KEY = "engine_type"
DISPATCH_CAPABILITIES_KEY = "dispatch_capabilities"
ENABLE_MULTI_ENDPOINTS_KEY = "enable_multi_endpoints"

ENGINE_TYPE_VLLM = "vllm"
ENGINE_TYPE_SGLANG = "sglang"

ENABLE_SNAPSHOT_KEY = "enable_snapshot"
SNAPSHOT_METADATA_PATH_KEY = "snapshot_metadata_path"

logger = get_logger(__name__)


def _controller_fault_tolerance(user_config: dict) -> dict:
    controller = user_config.get(MOTOR_CONTROLLER_CONFIG_KEY)
    settings = controller.get(FAULT_TOLERANCE_CONFIG_KEY) if isinstance(controller, dict) else None
    return settings if isinstance(settings, dict) else {}


def _validate_yuanrong_etcd_address(address: str) -> str:
    """Validate the effective comma-separated IPv4 / DNS / bracketed IPv6 endpoints."""
    address = address.strip()
    message = "kv_cache_store_config.etcd_address or ETCD_ADDRESS must contain valid host:port endpoints"
    if not address:
        raise ValueError(message)
    for endpoint in address.split(","):
        match = re.fullmatch(r"(\[[^\]]+\]|[A-Za-z0-9.-]+):([0-9]{1,5})", endpoint)
        if match is None or not 1 <= int(match[2]) <= 65535:
            raise ValueError(message)
        host = match[1]
        try:
            if host.startswith("["):
                ipaddress.IPv6Address(host[1:-1])
            elif re.fullmatch(r"[0-9.]+", host):
                ipaddress.IPv4Address(host)
            elif len(host) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in host.split(".")
            ):
                raise ValueError(message)
        except ValueError as exc:
            raise ValueError(message) from exc
    return address


def _parse_yuanrong_positive_int(value: object, field_name: str, maximum: int | None = None) -> int:
    """Parse a required positive Yuanrong integer from user_config.json."""
    range_description = f"between 1 and {maximum}" if maximum is not None else "a positive integer"
    message = f"kv_cache_store_config.{field_name} must be {range_description}"
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(message)  # noqa: TRY004
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if parsed <= 0 or (maximum is not None and parsed > maximum):
        raise ValueError(message)  # noqa: TRY004
    return parsed


_YUANRONG_RESERVED_ARGS = frozenset({"w", "worker_address", "etcd_address", "shared_memory_size_mb"})


def _validate_yuanrong_args(value: object, field_name: str) -> list[dict[str, Any]]:
    """Validate one ordered Yuanrong CLI argument section.

    Every list item maps exactly one argument name to its value. Argument names
    omit the CLI prefix: one-character names become ``-x`` and longer names
    become ``--name`` when the command is built.
    """
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be an array")  # noqa: TRY004

    validated: list[dict[str, Any]] = []
    scalar_types = (str, int, float, bool)
    for index, item in enumerate(value):
        if not isinstance(item, dict) or len(item) != 1:
            raise ValueError(f"{field_name}[{index}] must be an object containing exactly one argument")
        arg_name, arg_value = next(iter(item.items()))
        if (
            not isinstance(arg_name, str)
            or not arg_name
            or arg_name.startswith("-")
            or any(char.isspace() for char in arg_name)
        ):
            raise ValueError(f"{field_name}[{index}] has invalid argument name {arg_name!r}")
        if arg_name in _YUANRONG_RESERVED_ARGS:
            raise ValueError(f"{field_name}[{index}] contains Motor-managed argument {arg_name!r}")
        if arg_value is not None and not isinstance(arg_value, scalar_types):
            raise ValueError(f"{field_name}[{index}] value must be a scalar or null")
        validated.append({arg_name: arg_value})
    return validated


class HardwareType(str, Enum):
    TYPE_800I_A2 = "800I-A2"
    TYPE_800I_A3 = "800I-A3"
    TYPE_ASCEND950 = "Ascend950"

    def __repr__(self) -> str:
        return str.__repr__(self.value)

    @classmethod
    def is_a5(cls, hardware_type: str) -> bool:
        return hardware_type == cls.TYPE_ASCEND950.value


@dataclass
class BasicConfig:
    """Basic configuration class"""

    # Job configuration
    job_name: str = Env.job_name
    role: PDRole = PDRole.ROLE_U
    model_name: str = ""
    engine_type: str | None = None
    dispatch_capabilities: list[str] = field(default_factory=list)
    ft_capability: FtCapabilitySnapshot = field(default_factory=FtCapabilitySnapshot)
    hardware_type: HardwareType = HardwareType.TYPE_800I_A3

    # Heartbeat sending configuration
    heartbeat_interval_seconds: int = 3
    # Daemon loop check interval (suicide poll, etc.)
    daemon_loop_interval: float = 5.0

    # Device information
    device_num: int = 0
    # Parallel configuration
    parallel_config: ParallelConfig = field(default_factory=ParallelConfig)
    # Port for the frontend coordination store that survivors rebuild when FT
    # scale-down removes the DP master. Must differ from dp_master_port and stay
    # below the ephemeral range so random engine ports cannot take it.
    coord_store_port: int = 29510
    # Multi-endpoints configuration
    enable_multi_endpoints: bool = True
    # Cross-node PCP configuration
    nnodes: int = 1


@dataclass
class SnapshotConfig:
    """Snapshot configuration class"""

    enable_snapshot: bool = False
    snapshot_metadata_path: str = ""


@dataclass
class APIConfig:
    """API configuration class"""

    # http config
    pod_ip: str | None = field(default_factory=lambda: Env.pod_ip or "127.0.0.1")
    node_manager_port: int = 1026


_ROLE_ENGINE_SECTION = {
    "encode": MOTOR_ENGINE_ENCODE_CONFIG_KEY,
    "prefill": MOTOR_ENGINE_PREFILL_CONFIG_KEY,
    "decode": MOTOR_ENGINE_DECODE_CONFIG_KEY,
    "union": MOTOR_ENGINE_UNION_CONFIG_KEY,
    "both": MOTOR_ENGINE_UNION_CONFIG_KEY,
}


def zmq_star_port(pattern: Any) -> int | None:
    """Return the port in ``tcp://*:5557``. Other shapes are not a publish base."""
    if not isinstance(pattern, str) or "*:" not in pattern:
        return None
    port_text = pattern.rsplit("*:", 1)[-1].strip()
    try:
        port = int(port_text)
    except ValueError:
        return None
    if 1 <= port <= 65535:
        return port
    return None


def _section_dp_size(section: Any) -> int:
    if not isinstance(section, dict):
        return 1
    try:
        size = int(ConfigResolver(section).get_parallel_config().get(DP, 1) or 1)
    except (TypeError, ValueError):
        return 1
    return size if size > 0 else 1


def _single_container_kv_event_shift(user_config: dict[str, Any], role: str, index: int) -> int:
    """Ports already taken by earlier instances that share this container's IP."""
    deploy = user_config.get("motor_deploy_config") or {}
    if role == "decode":
        try:
            prefill_instances = int(deploy.get("p_instances_num") or 0)
        except (TypeError, ValueError):
            prefill_instances = 0
        prefill_dp = _section_dp_size(user_config.get(MOTOR_ENGINE_PREFILL_CONFIG_KEY))
        decode_dp = _section_dp_size(user_config.get(MOTOR_ENGINE_DECODE_CONFIG_KEY))
        return prefill_instances * prefill_dp + index * decode_dp
    section_key = _ROLE_ENGINE_SECTION.get(role)
    return index * _section_dp_size(user_config.get(section_key) if section_key else None)


def published_kv_event_ports(
    user_config: dict[str, Any] | None,
    role: str | None,
    *,
    instance_index: int | None,
    single_container: bool,
) -> tuple[int | None, int | None]:
    """Rank-0 KV-event and replay ports this NodeManager's engine will bind.

    Single-container instances share one IP, so the base moves by the DP span of
    earlier instances. Coordinator records these numbers instead of recomputing them.
    """
    if not isinstance(user_config, dict) or not role:
        return None, None
    section_key = _ROLE_ENGINE_SECTION.get(role)
    section = user_config.get(section_key) if section_key else None
    if not isinstance(section, dict):
        return None, None
    engine = section.get(ENGINE_CONFIG_KEY)
    if not isinstance(engine, dict):
        return None, None
    events = engine.get(KV_EVENTS_CONFIG_KEY)
    if not isinstance(events, dict):
        events = engine.get(KV_EVENTS_CONFIG_UNDERSCORE_KEY)
    if not isinstance(events, dict):
        return None, None
    events_port = zmq_star_port(events.get(KV_EVENTS_ENDPOINT_KEY))
    replay_port = zmq_star_port(events.get(KV_EVENTS_REPLAY_ENDPOINT_KEY))
    if single_container and instance_index is not None:
        shift = _single_container_kv_event_shift(user_config, role, int(instance_index))
        if events_port is not None:
            events_port += shift
        if replay_port is not None:
            replay_port += shift
    return events_port, replay_port


@dataclass
class EndpointConfig:
    # Native engine endpoint count
    endpoint_num: int = 0

    # Native engine endpoint port configuration
    base_port: int = 10000
    service_ports: list[str] = field(default_factory=list)
    bootstrap_port: int | None = None


@dataclass
class SingleContainerNodemanagerConfig:
    single_container_flag: bool = False
    node_manager_port_offset: int | None = None
    base_port_offset: int | None = None
    device_offset: int | None = None
    device_num: int | None = None
    kv_port: int | None = None
    lookup_rpc_port: int | None = None
    dp_rpc_port: int | None = None

    @classmethod
    def from_json(cls, user_config_data: dict[str, Any]) -> "SingleContainerNodemanagerConfig":
        config = cls()
        deploy_mode = user_config_data.get("motor_deploy_config", {}).get("deploy_mode", "")
        if deploy_mode != "single_container" or not Env.role or Env.index is None:
            return config

        config.single_container_flag = True
        index = int(Env.index)

        union_section = user_config_data.get(MOTOR_ENGINE_UNION_CONFIG_KEY)
        prefill_section = user_config_data.get(MOTOR_ENGINE_PREFILL_CONFIG_KEY)
        if union_section and not prefill_section:
            if Env.role != "union":
                return config

            union_resolver = ConfigResolver(union_section)
            union_parallel_config = union_resolver.get_parallel_config()
            u_dp_size = union_parallel_config.get(DP, 1)
            u_world_size = union_parallel_config["world_size"]

            config.node_manager_port_offset = index
            config.base_port_offset = index * u_dp_size * 2
            config.device_offset = index * u_world_size
            config.device_num = u_world_size
            config.dp_rpc_port = int(union_parallel_config["dp_rpc_port"]) + index
            return config

        p_instances_num = user_config_data["motor_deploy_config"]["p_instances_num"]
        d_instances_num = user_config_data["motor_deploy_config"]["d_instances_num"]
        encode_section = user_config_data.get(MOTOR_ENGINE_ENCODE_CONFIG_KEY, {})
        prefill_section = user_config_data[MOTOR_ENGINE_PREFILL_CONFIG_KEY]
        decode_section = user_config_data[MOTOR_ENGINE_DECODE_CONFIG_KEY]
        encode_resolver = ConfigResolver(encode_section) if encode_section else None
        prefill_resolver = ConfigResolver(prefill_section)
        decode_resolver = ConfigResolver(decode_section)
        encode_parallel_config = encode_resolver.get_parallel_config() if encode_resolver else {}
        prefill_parallel_config = prefill_resolver.get_parallel_config()
        decode_parallel_config = decode_resolver.get_parallel_config()
        e_dp_size = encode_parallel_config.get(DP, 1)
        p_dp_size = prefill_parallel_config.get(DP, 1)
        d_dp_size = decode_parallel_config.get(DP, 1)
        e_world_size = encode_parallel_config.get("world_size", 0)
        p_world_size = prefill_parallel_config["world_size"]
        d_world_size = decode_parallel_config["world_size"]

        d_node_manager_port_offset = p_instances_num * p_dp_size + index
        d_base_port_offset = (p_instances_num * p_dp_size + index * d_dp_size) * 2
        d_device_offset = p_instances_num * p_world_size + index * d_world_size

        e_node_manager_port_offset = d_instances_num * d_dp_size + d_node_manager_port_offset
        e_base_port_offset = d_base_port_offset + e_dp_size
        e_device_offset = d_device_offset + e_world_size

        kv_port_offset = 0
        dp_rpc_port_offset = 0

        if Env.role == "prefill":
            config.node_manager_port_offset = index
            config.base_port_offset = index * d_dp_size * 2
            config.device_offset = index * p_world_size
            config.device_num = p_world_size
            kv_port_offset = config.device_offset
            dp_rpc_port_offset = index
        elif Env.role == "decode":
            config.node_manager_port_offset = d_node_manager_port_offset
            config.base_port_offset = d_base_port_offset
            config.device_offset = d_device_offset
            config.device_num = d_world_size
            kv_port_offset = config.device_offset
            dp_rpc_port_offset = p_instances_num + index
        elif Env.role == "encode":
            config.node_manager_port_offset = e_node_manager_port_offset
            config.base_port_offset = e_base_port_offset
            config.device_offset = e_device_offset
            config.device_num = e_world_size
            kv_port_offset = config.device_offset
            dp_rpc_port_offset = index

        kv_config = user_config_data[MOTOR_ENGINE_PREFILL_CONFIG_KEY][ENGINE_CONFIG_KEY].get(KV_TRANSFER_CONFIG_KEY, {})
        if kv_config:
            if kv_config[KV_CONNECTOR_KEY] == MULTICONNECTOR:
                extra_config = kv_config.get(KV_CONNECTOR_EXTRA_CONFIG_KEY)
                connectors = extra_config.get(CONNECTORS_KEY) if isinstance(extra_config, dict) else None
                if not isinstance(connectors, list) or len(connectors) < 2:
                    raise ValueError(
                        f"{KV_TRANSFER_CONFIG_KEY}.{KV_CONNECTOR_EXTRA_CONFIG_KEY}.{CONNECTORS_KEY} "
                        f"must be a list of at least 2 connectors (transport first, store second) "
                        f"when {KV_CONNECTOR_KEY} is {MULTICONNECTOR}"
                    )
                if not all(isinstance(connector, dict) for connector in connectors[:2]):
                    raise ValueError(
                        f"{KV_TRANSFER_CONFIG_KEY}.{KV_CONNECTOR_EXTRA_CONFIG_KEY}.{CONNECTORS_KEY} "
                        "entries must be objects (connector configs)"
                    )
                config.kv_port = int(connectors[0][KV_PORT_KEY]) + kv_port_offset
            else:
                config.kv_port = int(kv_config[KV_PORT_KEY]) + kv_port_offset

        config.dp_rpc_port = int(prefill_parallel_config["dp_rpc_port"]) + dp_rpc_port_offset

        return config


@dataclass
class NodeManagerFaultToleranceConfig:
    """Fault tolerance configuration for NodeManager"""

    # Internal execution gate derived from the Controller-level switches in
    # the shared user_config. It is not a NodeManager user-facing switch.
    enable_dp_scale_down_proxy: bool = False
    enable_kv_migration: bool = False
    enable_fast_recovery_proxy: bool = False
    # Copied from Controller fault_tolerance_config.enable_dp_scale_up.
    # When true, vLLM launch sets VLLM_ASCEND_ENABLE_MOE_DISTRIBUTE_V3=1.
    enable_dp_scale_up: bool = False
    #: Whether an external supervisor (Kubernetes, Docker restart policy, etc.)
    #: restarts this NodeManager container after exit. When false, suicide and
    #: container-restart escalation are suppressed so the management plane
    #: stays up (required for docker-only: there is no pod rebuild mechanism).
    #: ``None`` (default / unset): auto-detect — true in Kubernetes Pods,
    #: false in docker-only deployments.
    container_restart_managed: bool | None = None

    def effective_container_restart_managed(self) -> bool:
        """Resolve the configured value, auto-detecting Kubernetes when unset."""
        if self.container_restart_managed is True:
            return True
        if self.container_restart_managed is False:
            return False
        return bool(os.getenv("KUBERNETES_SERVICE_HOST") or os.getenv("POD_NAMESPACE"))

    #: Polling interval for engine FT status (vLLM /v1/fault_tolerance/status).
    poll_interval_sec: float = 1.0
    #: HTTP timeout for a single status poll.
    poll_timeout_sec: float = 5.0
    # Consecutive transport failures must reach this threshold before the
    # runtime engine is reported DEAD.
    max_poll_failures: int = 3
    #: Consecutive HTTP 404 responses required before an endpoint is treated
    #: as not implementing the optional FT status API. A single 404 may be a
    #: transient routing/startup artifact, so one response never disables
    #: polling permanently.
    max_consecutive_404: int = 3
    #: Re-probe interval (seconds) for endpoints currently classified as
    #: FT-API-unsupported; a recovered engine image regains polling without
    #: waiting for a relaunch or config refresh.
    unsupported_reprobe_interval_sec: float = 60.0
    #: In-place engine relaunch (container keeps running). Mirrors the
    #: Controller-side switch of the same name — the NodeManager holds its
    #: own copy because the two run in separate processes with separate
    #: configs. Disabling it restores the legacy behavior: a dead engine is
    #: reported but the suicide arbitration is not frozen, so the pod
    #: self-terminates (k8s restarts the container) instead.
    enable_engine_relaunch: bool = True
    #: Suicide-freeze window after a successful death report while waiting
    #: for the Controller to dispatch the relaunch. Must cover the worst-case
    #: dispatch latency: death report (~15s) + strategy-center cycle
    #: (strategy_center_check_interval, default 10s) + serial probe/dispatch
    #: per NodeManager (retries + backoff). A false alarm unfreezes when the
    #: deadline expires.
    engine_restart_wait_timeout_sec: float = 180.0
    #: Derived from Controller budgets; zero disables the software fast-recovery guard.
    fast_recovery_budget_sec: float = 0.0
    #: Suicide-freeze window while engines are being re-pulled. Must exceed
    #: the Controller relaunch completion timeout (600s) plus margin; the
    #: deadline (not a boolean) keeps the container-restart fallback alive
    #: even when the abort message is lost.
    engine_restart_freeze_sec: float = 720.0


@dataclass
class YuanrongWorkerLauncherConfig:
    """Ordered ``dscli start`` arguments on both sides of the ``-w`` marker."""

    start_args: list[dict[str, Any]] = field(default_factory=list)
    worker_args: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class KVCacheStoreConfig:
    """KV cache store configuration — parsed from ``kv_cache_store_config``."""

    # --- common (all backends) ---
    enable: bool = False
    # True when kv_cache_store_config is present.
    backend: str = "memcache"
    mode: str = "combined"
    # "combined" (default): engine + KV in the same pod.
    # "separated":         KV runs in a dedicated pod (no engine, no heartbeat).
    service: str = ""
    # Default from $KVS_MASTER_SERVICE.
    port: int = 50088
    # MetaService RPC port.

    # --- MemCache ---
    local_service_mode: str = ""
    # "standalone" / "inprocess" — the only user-facing config key for memcache.
    # Internal client config path. The deployer can override it via MMC_LOCAL_CONFIG_PATH.
    local_config_path: str = "/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf"

    # --- Mooncake ---
    store_mode: str = ""
    # "" / "embedded" (default): engines contribute memory themselves.
    # "standalone": the daemon runs a dedicated store process; engines are pure requesters.
    global_segment_size: str = ""
    # Pool memory contributed by this pod, e.g. "600GB"; consumed by the engine
    # connector in embedded mode, by the store process in standalone mode.
    local_buffer_size: str = ""
    # Engine-side staging buffer in standalone mode (default "1GB"); the store always uses 0.
    store_http_port: int = 0
    # REST port of mooncake_store_service (its --port arg). 0 = ephemeral port:
    # the API has no consumer in Motor deployments and only needs to bind
    # successfully, so let the kernel pick a free port to avoid conflicts
    # (hostNetwork pods on the same node share the host port space).
    metadata_server: str = "P2PHANDSHAKE"
    protocol: str = "ascend"
    device_name: str = ""
    master_server_address: str = ""
    # Explicit mooncake master endpoint, used verbatim by the standalone store process.
    # Supports "host:port", "etcd://h1:2379;h2:2379" (HA) and "redis://host:6379" (HA);
    # empty means "derive from service + port" (the default in-cluster path).

    # --- Yuanrong ---
    etcd_address: str = ""
    # Worker listen port — used for health checks, DS_WORKER_ADDR and
    # --worker_address. Required for the Yuanrong backend.
    worker_port: int = 0
    # Worker shared-memory limit passed to dscli. Required for the Yuanrong backend.
    shared_memory_size_mb: int = 0
    worker_launcher: YuanrongWorkerLauncherConfig = field(default_factory=YuanrongWorkerLauncherConfig)


@dataclass
class VLLMStartupAccelerationConfig:
    """vLLM startup acceleration settings owned by NodeManager."""

    enable_startup_plan: bool = False
    enable_graph_reuse: bool = False
    cache_root: str = ""


@dataclass
class NodeManagerConfig:
    """Global configuration singleton for node manager"""

    # Configuration sections
    api_config: APIConfig = field(default_factory=APIConfig)
    mgmt_tls_config: TLSConfig = field(default_factory=TLSConfig)
    endpoint_config: EndpointConfig = field(default_factory=EndpointConfig)
    basic_config: BasicConfig = field(default_factory=BasicConfig)
    snapshot_config: SnapshotConfig = field(default_factory=SnapshotConfig)
    logging_config: LoggingConfig = field(default_factory=LoggingConfig)
    single_container_config: SingleContainerNodemanagerConfig = field(default_factory=SingleContainerNodemanagerConfig)
    # Rank-0 ports this process will bind. Reported upstream so Coordinator does not recompute them.
    kv_events_port: int | None = None
    kv_replay_port: int | None = None
    fault_tolerance_config: NodeManagerFaultToleranceConfig = field(default_factory=NodeManagerFaultToleranceConfig)
    port_allocator_config: PortAllocatorConfig = field(default_factory=PortAllocatorConfig)
    kv_cache_store_config: KVCacheStoreConfig = field(default_factory=KVCacheStoreConfig)
    vllm_startup_acceleration_config: VLLMStartupAccelerationConfig = field(
        default_factory=VLLMStartupAccelerationConfig
    )

    # Internal fields
    config_path: str | None = field(default=None, init=False)
    last_modified: float | None = field(default=None, init=False)
    # The user_config object already parsed by from_json. Port setup reads it
    # again for conductor and render ports instead of opening the file twice.
    user_config: dict[str, Any] | None = field(default=None, init=False)

    def __post_init__(self):
        """Validate configuration after initialization"""
        # Set internal paths with defaults only if not already set (e.g., by from_json)
        if not hasattr(self, "config_path") or self.config_path is None:
            self.config_path = Env.user_config_path or Env.config_path

        # Set last modified time if config file exists
        try:
            if self.config_path and os.path.exists(self.config_path):
                self.last_modified = os.path.getmtime(self.config_path)
        except (OSError, IOError):
            # Ignore errors when checking file modification time
            pass

        self.validate_config()

    @classmethod
    def from_json(cls, config_path: str | None = None) -> "NodeManagerConfig":
        """Load configuration from user_config.json"""
        if config_path is None:
            config_path = Env.user_config_path or Env.config_path

        config_path_obj = Path(config_path) if config_path else None
        logger.info("Loading configuration files: config=%s", config_path_obj)

        config = cls()
        config.config_path = config_path

        config_data = {}
        raw = None
        if config_path_obj is not None and os.path.exists(str(config_path_obj)):
            with safe_open(str(config_path_obj), "r") as f:
                raw = json.load(f)
            logger.info("Successfully loaded config file: %s", config_path_obj)

            config.single_container_config = SingleContainerNodemanagerConfig.from_json(raw)
            if isinstance(raw, dict):
                config.user_config = raw
                instance_index = int(Env.index) if Env.index is not None else None
                config.kv_events_port, config.kv_replay_port = published_kv_event_ports(
                    raw,
                    Env.role,
                    instance_index=instance_index,
                    single_container=config.single_container_config.single_container_flag,
                )

            if isinstance(raw, dict):
                cls._discard_user_dispatch_capabilities(raw)
                config_data = cls._load_node_manager_config_data(raw)
            else:
                config_data = raw

            cls._update_from_config_data(config, config_data)
            # KV-only Pods can have no engine role. Read the shared gate independently of role resolution.
            if isinstance(raw, dict) and MOTOR_CONTROLLER_CONFIG_KEY in raw:
                controller_ft = _controller_fault_tolerance(raw)
                config.fault_tolerance_config.enable_kv_migration = controller_ft.get("enable_kv_migration", False)
            cls._set_native_bootstrap_port(config, raw)
        else:
            logger.warning(
                "Config file does not exist, using default configuration: %s",
                config_path_obj,
            )

        cls._set_device_count_from_config(config, raw)
        cls._parse_kv_cache_store_config(config, raw)

        config.validate_config()

        if config_path_obj is not None and config_path_obj.exists():
            config.last_modified = config_path_obj.stat().st_mtime

        logger.info("Configuration loading completed")
        return config

    @classmethod
    def _discard_user_dispatch_capabilities(cls, user_cfg: dict[str, Any]) -> None:
        """Remove user overrides; capabilities are derived from engine semantics."""
        removed = False

        root_basic = user_cfg.get(BASIC_CONFIG_KEY)
        if isinstance(root_basic, dict):
            removed = root_basic.pop(DISPATCH_CAPABILITIES_KEY, None) is not None or removed

        engine_keys = (
            MOTOR_ENGINE_ENCODE_CONFIG_KEY,
            MOTOR_ENGINE_PREFILL_CONFIG_KEY,
            MOTOR_ENGINE_DECODE_CONFIG_KEY,
            MOTOR_ENGINE_UNION_CONFIG_KEY,
        )
        for engine_key in engine_keys:
            engine_config = user_cfg.get(engine_key)
            if not isinstance(engine_config, dict):
                continue
            removed = engine_config.pop(DISPATCH_CAPABILITIES_KEY, None) is not None or removed
            node_manager_config = engine_config.get(MOTOR_NODE_MANAGER_CONFIG_KEY)
            if not isinstance(node_manager_config, dict):
                continue
            basic_config = node_manager_config.get(BASIC_CONFIG_KEY)
            if isinstance(basic_config, dict):
                removed = basic_config.pop(DISPATCH_CAPABILITIES_KEY, None) is not None or removed

        if removed:
            logger.warning(
                "User-configured dispatch_capabilities is no longer supported and was ignored. "
                "Configure kv_transfer_config or dispatch_profile instead."
            )

    @classmethod
    def _load_node_manager_config_data(cls, user_cfg: dict[str, Any]) -> dict[str, Any]:
        """Load node_manager_config from engine config based on role"""
        engine_config_key = None
        if Env.role == "encode":
            engine_config_key = MOTOR_ENGINE_ENCODE_CONFIG_KEY
        elif Env.role == "prefill":
            engine_config_key = MOTOR_ENGINE_PREFILL_CONFIG_KEY
        elif Env.role == "decode":
            engine_config_key = MOTOR_ENGINE_DECODE_CONFIG_KEY
        elif Env.role in ("union", "both"):
            engine_config_key = MOTOR_ENGINE_UNION_CONFIG_KEY

        if not engine_config_key or engine_config_key not in user_cfg:
            return user_cfg

        engine_config = user_cfg[engine_config_key]
        if "motor_nodemanger_config" in engine_config:
            config_data = engine_config.get("motor_nodemanger_config", {})
        else:
            config_data = {}

        # Controller is the single source of truth for the Motor feature
        # switch. NodeManager derives a private proxy gate from the same
        # user_config so customers never configure a second P/D switch.
        controller_ft = _controller_fault_tolerance(user_cfg)
        proxy_enabled = controller_ft.get("enable_fault_tolerance", True) in (True, 1) and controller_ft.get(
            "enable_dp_scale_down", False
        ) in (True, 1)
        node_manager_ft = config_data.get(FAULT_TOLERANCE_CONFIG_KEY)
        if not isinstance(node_manager_ft, dict):
            node_manager_ft = {}
            config_data[FAULT_TOLERANCE_CONFIG_KEY] = node_manager_ft
        node_manager_ft["enable_dp_scale_down_proxy"] = proxy_enabled
        node_manager_ft["enable_fast_recovery_proxy"] = controller_ft.get("enable_fault_tolerance", True) in (
            True,
            1,
        ) and controller_ft.get("enable_fast_recovery", False) in (True, 1)
        node_manager_ft["fast_recovery_budget_sec"] = fast_recovery_budget(user_cfg)
        node_manager_ft["enable_dp_scale_up"] = controller_ft.get("enable_dp_scale_up", False) in (True, 1)

        if BASIC_CONFIG_KEY not in config_data:
            config_data[BASIC_CONFIG_KEY] = {}

        resolver = ConfigResolver(engine_config)
        config_data[BASIC_CONFIG_KEY][MODEL_NAME_KEY] = resolver.get_model_name("")
        config_data[BASIC_CONFIG_KEY][ENGINE_TYPE_KEY] = engine_config.get(ENGINE_TYPE_KEY)
        config_data[BASIC_CONFIG_KEY][DISPATCH_CAPABILITIES_KEY] = cls._infer_dispatch_capabilities(engine_config)
        config_data[BASIC_CONFIG_KEY]["ft_capability"] = cls._infer_ft_capability(engine_config).model_dump()
        config_data[BASIC_CONFIG_KEY][HARDWARE_TYPE_KEY] = user_cfg["motor_deploy_config"][HARDWARE_TYPE_KEY]

        # Read nnodes from engine_config for cross-node PCP support
        engine_cfg = engine_config.get(ENGINE_CONFIG_KEY, {})
        try:
            config_data[BASIC_CONFIG_KEY]["nnodes"] = int(engine_cfg.get("nnodes", 1))
        except (TypeError, ValueError):
            config_data[BASIC_CONFIG_KEY]["nnodes"] = 1

        if Env.role in ("encode", "prefill", "decode", "union", "both"):
            config_data[BASIC_CONFIG_KEY]["parallel_config"] = resolver.get_parallel_config()
            # Keep the DP store port in NodeManager's local configuration.  The
            # Controller deliberately does not need to know this engine detail.
            dp_port = engine_cfg.get(
                "data_parallel_master_port",
                engine_cfg.get("data-parallel-master-port", 29500),
            )
            try:
                config_data[BASIC_CONFIG_KEY]["parallel_config"]["dp_master_port"] = int(dp_port)
            except (TypeError, ValueError):
                raise ValueError("data_parallel_master_port must be an integer")
            config_data[BASIC_CONFIG_KEY][ENABLE_MULTI_ENDPOINTS_KEY] = resolver.get_enable_multi_endpoints()

        # Adjust local_world_size for cross-node PCP/PP. Only PCP and PP ranks can span
        # nodes (TP stays intra-node), so nnodes must divide their product (pcp*pp). The
        # per-node device count is the full per-DP world (pcp*tp*pp) divided once by nnodes.
        nnodes = config_data[BASIC_CONFIG_KEY].get("nnodes", 1)
        pc = config_data[BASIC_CONFIG_KEY].get("parallel_config", {})
        pcp_size = pc.get("pcp_size", 1)
        pp_size = pc.get("pp_size", 1)
        tp_size = pc.get("tp_size", 1)
        node_spanning = pcp_size * pp_size
        if isinstance(nnodes, int) and nnodes > 1 and node_spanning > 1:
            if node_spanning % nnodes != 0:
                raise ValueError(
                    f"Cross-node parallel size pcp*pp ({node_spanning}) must be divisible by nnodes ({nnodes})"
                )
            old_local_world_size = pc.get("local_world_size")
            pc["local_world_size"] = (pcp_size * tp_size * pp_size) // nnodes
            logger.info(
                "Cross-node parallel detected (nnodes=%d, pcp=%d, pp=%d): "
                "per-node local_world_size adjusted from %s to %d",
                nnodes,
                pcp_size,
                pp_size,
                old_local_world_size,
                pc["local_world_size"],
            )

        _update_tls_config([MGMT_TLS_CONFIG], config_data, user_cfg)

        snapshot_cfg = user_cfg.get(MOTOR_CONTAINER_SNAPSHOT_CONFIG_KEY, {})
        config_data[SNAPSHOT_CONFIG_KEY] = {
            ENABLE_SNAPSHOT_KEY: snapshot_cfg.get(ENABLE_SNAPSHOT_KEY, False),
            SNAPSHOT_METADATA_PATH_KEY: snapshot_cfg.get(SNAPSHOT_METADATA_PATH_KEY, ""),
        }

        return config_data

    @classmethod
    def _set_native_bootstrap_port(cls, config: "NodeManagerConfig", user_cfg: dict[str, Any]) -> None:
        """Resolve SGLang bootstrap metadata from the selected engine section."""
        engine_key = {
            "encode": MOTOR_ENGINE_ENCODE_CONFIG_KEY,
            "prefill": MOTOR_ENGINE_PREFILL_CONFIG_KEY,
            "decode": MOTOR_ENGINE_DECODE_CONFIG_KEY,
            "union": MOTOR_ENGINE_UNION_CONFIG_KEY,
            "both": MOTOR_ENGINE_UNION_CONFIG_KEY,
        }.get(Env.role)
        engine_section = user_cfg.get(engine_key, {}) if engine_key else {}
        if not isinstance(engine_section, dict):
            return
        engine_config = engine_section.get(ENGINE_CONFIG_KEY, {})
        if not isinstance(engine_config, dict):
            return

        if str(engine_section.get(ENGINE_TYPE_KEY, "")).strip().lower() != ENGINE_TYPE_SGLANG:
            return
        port = engine_config.get(
            DISAGGREGATION_BOOTSTRAP_PORT_KEY,
            engine_config.get(DISAGGREGATION_BOOTSTRAP_PORT_CLI_KEY),
        )
        config.endpoint_config.bootstrap_port = cls._parse_native_port(
            DISAGGREGATION_BOOTSTRAP_PORT_KEY,
            port,
        )

    @staticmethod
    def _parse_native_port(field_name: str, value: Any) -> int | None:
        if value in (None, ""):
            return None
        try:
            port = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} must be an integer port") from exc
        if not 1 <= port <= 65535:
            raise ValueError(f"{field_name} must be in range 1-65535")
        return port

    @classmethod
    def _infer_dispatch_capabilities(cls, engine_config: dict[str, Any]) -> list[str]:
        """Infer Motor dispatch capabilities from engine-native config."""
        engine_type = str(engine_config.get(ENGINE_TYPE_KEY, "")).strip().lower()
        native_engine_config = engine_config.get(ENGINE_CONFIG_KEY, {})
        if not isinstance(native_engine_config, dict):
            native_engine_config = {}

        if engine_type == ENGINE_TYPE_SGLANG:
            return [DispatchPlan.CONCURRENT_ENGINE_SYNC.value]
        if engine_type == ENGINE_TYPE_VLLM:
            profile = classify_vllm_dispatch_profile(
                native_engine_config,
                explicit_profile=engine_config.get(DISPATCH_PROFILE_KEY),
            )
            capabilities = dispatch_capabilities_for_profile(profile)
            if supports_vllm_decode_colocation(native_engine_config):
                capabilities.append(DispatchPlan.DECODE_COLOCATION.value)
            if not capabilities and profile == DispatchProfile.UNKNOWN:
                logger.warning(
                    "Unable to infer vLLM dispatch capability from kv_transfer_config. "
                    "Configure a supported connector or set dispatch_profile explicitly."
                )
            return capabilities
        return []

    @staticmethod
    def _infer_ft_capability(engine_section: dict[str, Any]) -> FtCapabilitySnapshot:
        """Normalize static control-plane gates; the engine owns actual expert placement."""
        engine_type = str(engine_section.get(ENGINE_TYPE_KEY, "")).strip().lower()
        native = engine_section.get(ENGINE_CONFIG_KEY, {})
        if not isinstance(native, dict):
            native = {}

        enabled = any(native.get(key) in (True, 1) for key in ("enable_fault_tolerance", "enable-fault-tolerance"))
        external_lb = any(
            native.get(key) in (True, 1) for key in ("data_parallel_external_lb", "data-parallel-external-lb")
        )
        return FtCapabilitySnapshot(
            enabled=enabled,
            scale_down_supported=engine_type == ENGINE_TYPE_VLLM and enabled,
            external_lb=external_lb,
        )

    @classmethod
    def _update_from_config_data(cls, config: "NodeManagerConfig", cfg: dict[str, Any]):
        """Update configuration from config JSON data"""

        # Helper function to update config object from dict
        def update_config_from_dict(config_obj, config_dict):
            """Update configuration object fields from dictionary, only for existing keys"""
            for key, value in config_dict.items():
                if hasattr(config_obj, key):
                    setattr(config_obj, key, value)

        # Update configuration sections if they exist in JSON
        if "logging_config" in cfg:
            update_config_from_dict(config.logging_config, cfg["logging_config"])

        if "api_config" in cfg:
            update_config_from_dict(config.api_config, cfg["api_config"])

        if "mgmt_tls_config" in cfg:
            update_config_from_dict(config.mgmt_tls_config, cfg["mgmt_tls_config"])

        if "fault_tolerance_config" in cfg:
            update_config_from_dict(config.fault_tolerance_config, cfg["fault_tolerance_config"])

        if "port_allocator_config" in cfg:
            update_config_from_dict(config.port_allocator_config, cfg["port_allocator_config"])

        if VLLM_STARTUP_ACCELERATION_CONFIG_KEY in cfg:
            startup_config = cfg[VLLM_STARTUP_ACCELERATION_CONFIG_KEY]
            if not isinstance(startup_config, dict):
                raise ValueError(f"{VLLM_STARTUP_ACCELERATION_CONFIG_KEY} must be an object")
            update_config_from_dict(config.vllm_startup_acceleration_config, startup_config)

        if "endpoint_config" in cfg:
            update_config_from_dict(config.endpoint_config, cfg["endpoint_config"])

        if SNAPSHOT_CONFIG_KEY in cfg:
            update_config_from_dict(config.snapshot_config, cfg[SNAPSHOT_CONFIG_KEY])

        if BASIC_CONFIG_KEY in cfg:
            basic_cfg = cfg[BASIC_CONFIG_KEY]
            update_config_from_dict(config.basic_config, basic_cfg)
            # Handle parallel_config specially
            if "parallel_config" in basic_cfg:
                pc = basic_cfg["parallel_config"]
                if isinstance(pc, dict):
                    config.basic_config.parallel_config = ParallelConfig(**pc)
            ft_capability = basic_cfg.get("ft_capability")
            if isinstance(ft_capability, dict):
                config.basic_config.ft_capability = FtCapabilitySnapshot(**ft_capability)

        if config.single_container_config.single_container_flag:
            config.api_config.node_manager_port += config.single_container_config.node_manager_port_offset
            config.endpoint_config.base_port += config.single_container_config.base_port_offset

        # Set role from environment
        try:
            role = Env.role
            config.basic_config.role = PDRole(role)
            logger.info("Role from environment: %s", role)
            logger.info("Role from config: %s", config.basic_config.role)
        except ValueError as e:
            raise ValueError("Invalid role value from environment") from e

    @classmethod
    def _set_device_count_from_config(cls, config: "NodeManagerConfig", raw: dict | None):
        """
        Set device count from config based on role.
        For prefill role, use p_pod_npu_num.
        For decode role, use d_pod_npu_num.
        For single_container mode, use parallel_config.world_size instead.
        """
        try:
            if not isinstance(raw, dict) or "motor_deploy_config" not in raw:
                logger.warning("No motor_deploy_config found, using default device configuration")
                config.basic_config.device_num = 0
                config.endpoint_config.endpoint_num = 0
                config.endpoint_config.service_ports = []
                return

            if config.single_container_config.single_container_flag:
                cls._set_device_count_for_single_container(config)
            else:
                cls._set_device_count_for_normal_mode(config, raw)

            cls._generate_endpoint_ports(config)

        except Exception as e:
            logger.error("Failed to get device count from config: %s", e)
            config.basic_config.device_num = 0
            config.endpoint_config.endpoint_num = 0
            config.endpoint_config.service_ports = []

    @classmethod
    def _parse_kv_cache_store_config(cls, config: "NodeManagerConfig", raw: dict | None):
        """Populate ``kv_cache_store_config`` from ``user_config.json``.

        The Memcache client config path comes from the deployer's environment or the built-in default.
        When the config section is missing, env vars alone can enable KV store.
        """
        if not isinstance(raw, dict):
            raw = {}
        kv = raw.get("kv_cache_store_config", {})
        if not isinstance(kv, dict):
            kv = {}
        kcfg = config.kv_cache_store_config

        # --- enable: config section or deployer-injected env var ---
        if kv or os.getenv("KV_STORE_BACKEND", ""):
            kcfg.enable = True

        # --- populate from config first, env var as fallback ---
        if "backend" in kv:
            kcfg.backend = kv["backend"]
        if "mode" in kv:
            kcfg.mode = kv["mode"]
        if kcfg.mode not in ("combined", "separated"):
            logger.warning(
                "kv_cache_store_config.mode=%r is invalid, falling back to 'combined'",
                kcfg.mode,
            )
            kcfg.mode = "combined"
        if not kcfg.service:
            kcfg.service = kv.get("service", "") or os.getenv("KVS_MASTER_SERVICE", "")
        if not kcfg.local_service_mode:
            kcfg.local_service_mode = kv.get("local_service_mode", "") or os.getenv("MMC_LOCAL_SERVICE_MODE", "")
        port = kv.get("port", 0)
        if port:
            kcfg.port = int(port)
        elif not kcfg.port or kcfg.port == 50088:
            env_port = os.getenv("KV_CACHE_STORE_PORT", "")
            if env_port:
                kcfg.port = int(env_port)
        config_path = os.getenv("MMC_LOCAL_CONFIG_PATH", "")
        if config_path:
            kcfg.local_config_path = config_path

        # --- Yuanrong ---
        if kcfg.backend == "yuanrong":
            if "worker_port" not in kv:
                raise ValueError("kv_cache_store_config.worker_port is required for the yuanrong backend")
            kcfg.worker_port = _parse_yuanrong_positive_int(kv["worker_port"], "worker_port", maximum=65535)
            if "shared_memory_size_mb" not in kv:
                raise ValueError("kv_cache_store_config.shared_memory_size_mb is required for the yuanrong backend")
            kcfg.shared_memory_size_mb = _parse_yuanrong_positive_int(
                kv["shared_memory_size_mb"],
                "shared_memory_size_mb",
            )
            config_etcd_address = kv.get("etcd_address", "")
            etcd_address = os.getenv("ETCD_ADDRESS", "").strip() or (
                str(config_etcd_address).strip() if config_etcd_address is not None else ""
            )
            kcfg.etcd_address = _validate_yuanrong_etcd_address(etcd_address)
            if "worker_args" in kv:
                raise ValueError("kv_cache_store_config.worker_args is unsupported; use worker_launcher.worker_args")
            worker_launcher = kv.get("worker_launcher", {})
            if not isinstance(worker_launcher, dict):
                raise ValueError("kv_cache_store_config.worker_launcher must be an object")  # noqa: TRY004
            unknown_launcher_keys = set(worker_launcher) - {"start_args", "worker_args"}
            if unknown_launcher_keys:
                raise ValueError(
                    f"kv_cache_store_config.worker_launcher contains unsupported fields: {sorted(unknown_launcher_keys)}"
                )
            kcfg.worker_launcher.start_args = _validate_yuanrong_args(
                worker_launcher.get("start_args", []),
                "kv_cache_store_config.worker_launcher.start_args",
            )
            kcfg.worker_launcher.worker_args = _validate_yuanrong_args(
                worker_launcher.get("worker_args", []),
                "kv_cache_store_config.worker_launcher.worker_args",
            )

        # --- Mooncake ---
        if kcfg.backend == "mooncake":
            if "store_mode" in kv:
                kcfg.store_mode = kv["store_mode"]
            if kcfg.store_mode not in ("", "embedded", "standalone"):
                logger.warning(
                    "kv_cache_store_config.store_mode=%r is invalid, falling back to 'embedded'",
                    kcfg.store_mode,
                )
                kcfg.store_mode = "embedded"
            kcfg.global_segment_size = kv.get("global_segment_size", "") or kcfg.global_segment_size
            kcfg.local_buffer_size = kv.get("local_buffer_size", "") or kcfg.local_buffer_size
            kcfg.metadata_server = kv.get("metadata_server", "") or kcfg.metadata_server
            kcfg.protocol = kv.get("protocol", "") or kcfg.protocol
            kcfg.master_server_address = str(kv.get("master_server_address", "") or kcfg.master_server_address).strip()
            if "device_name" in kv:
                kcfg.device_name = kv["device_name"]
            store_http_port = kv.get("store_http_port", 0)
            if store_http_port:
                kcfg.store_http_port = int(store_http_port)

    @classmethod
    def _set_device_count_for_single_container(cls, config: "NodeManagerConfig"):
        """Set device count for single container mode using parallel_config.world_size"""
        device_count = config.basic_config.parallel_config.world_size
        if device_count > 0:
            logger.info(
                "Single container mode: using world_size %d from parallel_config",
                device_count,
            )
            config.basic_config.device_num = device_count
        else:
            logger.warning("Single container mode: world_size is 0, falling back to single_container_config.device_num")
            config.basic_config.device_num = config.single_container_config.device_num or 0

    @classmethod
    def _set_device_count_for_normal_mode(cls, config: "NodeManagerConfig", raw: dict):
        """Set device count for normal mode using motor_deploy_config"""
        deploy_config = raw["motor_deploy_config"]
        if Env.role == "encode":
            device_count = deploy_config.get("e_pod_npu_num", 0)
        elif Env.role == "prefill":
            device_count = deploy_config.get("p_pod_npu_num", 0)
        elif Env.role == "decode":
            device_count = deploy_config.get("d_pod_npu_num", 0)
        elif Env.role in ("union", "both"):
            device_count = deploy_config.get("hybrid_pod_npu_num", 0)
        else:
            device_count = 0

        if device_count > 0:
            logger.info("Using %d devices from config for role %s", device_count, Env.role)
            config.basic_config.device_num = device_count
        else:
            logger.warning("No device count found in config for role %s", Env.role)
            config.basic_config.device_num = 0

    @classmethod
    def _generate_endpoint_ports(cls, config: "NodeManagerConfig"):
        """
        Calculate endpoint number based on tensor parallel & pipeline parallel config.
        Example: tp=2, pp=4 => 8 devices per pod
        """
        dp = config.basic_config.parallel_config.dp_size
        devices_per_dp = config.basic_config.parallel_config.local_world_size

        # only enable multi endpoints should check device count
        if (config.basic_config.enable_multi_endpoints and config.basic_config.device_num < devices_per_dp) or dp < 1:
            raise ValueError(
                f"Device count ({config.basic_config.device_num}) must bigger than "
                f"or equal to devices per dp ({devices_per_dp}) "
                f"and dp must be bigger than 0"
            )

        if not config.basic_config.enable_multi_endpoints:
            config.endpoint_config.endpoint_num = 1
        else:
            config.endpoint_config.endpoint_num = min(dp, config.basic_config.device_num // devices_per_dp)
        config.endpoint_config.service_ports = [
            str(config.endpoint_config.base_port + i * 2) for i in range(config.endpoint_config.endpoint_num)
        ]

        logger.info(
            "Generate endpoint ports successfully: endpoint_num: %d, service_ports: %s.",
            config.endpoint_config.endpoint_num,
            config.endpoint_config.service_ports,
        )

    def validate_config(self) -> None:
        """Validate the validity of configuration values"""
        errors = []

        # Validate API configuration
        if self.api_config.node_manager_port <= 0 or self.api_config.node_manager_port > 65535:
            errors.append("node_manager_port must be in range 1-65535")

        # Validate network configuration
        if self.endpoint_config.base_port < 0 or self.endpoint_config.base_port > 65535:
            errors.append("base_port must be in range 0-65535")

        if self.endpoint_config.endpoint_num < 0:
            errors.append("endpoint_num cannot be negative")

        # Validate device configuration
        if self.basic_config.heartbeat_interval_seconds <= 0:
            errors.append("heartbeat_interval_seconds must be greater than 0")

        if self.snapshot_config.enable_snapshot and self.basic_config.engine_type != ENGINE_TYPE_VLLM:
            errors.append("Native Snapshot currently supports only the vllm engine type")

        startup_config = self.vllm_startup_acceleration_config
        if not isinstance(startup_config.enable_startup_plan, bool):
            errors.append("enable_startup_plan must be a boolean")

        if not isinstance(startup_config.enable_graph_reuse, bool):
            errors.append("enable_graph_reuse must be a boolean")

        if startup_config.enable_startup_plan or startup_config.enable_graph_reuse:
            if self.basic_config.engine_type != ENGINE_TYPE_VLLM:
                errors.append("vLLM startup acceleration supports only the vllm engine type")

        if not isinstance(startup_config.cache_root, str):
            errors.append("cache_root must be a string")
        elif startup_config.cache_root and not Path(startup_config.cache_root).is_absolute():
            errors.append("cache_root must be an absolute path when specified")

        # Validate logging configuration
        valid_log_levels = ["DEBUG", "INFO", "WARNING", "ERROR"]
        if self.logging_config.log_level.upper() not in valid_log_levels:
            errors.append(f"log_level must be one of: {', '.join(valid_log_levels)}")

        if self.logging_config.log_max_line_length <= 0:
            errors.append("log_max_line_length must be greater than 0")

        # Validate fault tolerance configuration
        ft_config = self.fault_tolerance_config
        if not isinstance(ft_config.enable_kv_migration, bool):
            errors.append("enable_kv_migration must be a boolean")
        parallel_config = self.basic_config.parallel_config
        if (
            ft_config.enable_dp_scale_down_proxy
            and parallel_config.dp_master_port + parallel_config.dp_size - 1 > 65535
        ):
            errors.append(
                "data_parallel_master_port must reserve dp_size consecutive ports within 1-65535 "
                "when DP scale-down is enabled"
            )
        if not (60 <= ft_config.engine_restart_wait_timeout_sec <= 3600):
            errors.append("engine_restart_wait_timeout_sec must be in range 60-3600")

        if not (120 <= ft_config.engine_restart_freeze_sec <= 7200):
            errors.append("engine_restart_freeze_sec must be in range 120-7200")

        raise_if_config_errors(errors)

    def reload(self) -> bool:
        """Reload configuration from files"""
        return reload_dataclass_config_from_json(
            self,
            NodeManagerConfig.from_json,
            skip=frozenset({"config_path", "last_modified"}),
            skip_private=False,
            success_message="NodeManager configuration reload successful",
            error_message="Failed to reload NodeManager configuration: %s",
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert configuration to dictionary with grouped structure"""

        # Use dataclasses.asdict to automatically serialize all config objects
        config_dict = asdict(self)

        # Handle BaseModel objects that can't be serialized by asdict
        if hasattr(self.basic_config.parallel_config, "model_dump"):
            config_dict["basic_config"]["parallel_config"] = self.basic_config.parallel_config.model_dump()
        if hasattr(self.basic_config.ft_capability, "model_dump"):
            config_dict["basic_config"]["ft_capability"] = self.basic_config.ft_capability.model_dump()

        # Remove internal fields that shouldn't be in the output
        config_dict.pop("config_path", None)
        config_dict.pop("last_modified", None)
        config_dict.pop("user_config", None)
        config_dict["basic_config"].pop(DISPATCH_CAPABILITIES_KEY, None)

        return config_dict

    def save_to_json(self, config_path: str | None = None) -> bool:
        """Save configuration to JSON files"""
        return save_instance_config_to_json(
            self,
            config_path,
            config_key=ConfigKey.MOTOR_NODEMANAGER,
            file_encoding=FILE_ENCODING,
            component_name="node manager",
            missing_path_message="Save paths not specified",
        )

    def get_config_summary(self) -> str:
        """Get configuration summary information"""
        title = " " * 22 + "NodeManager Configuration Summary"
        return (
            format_config_summary_header(title) + "  Logging Configuration:\n"
            f"    ├─ Log Level:           {self.logging_config.log_level}\n"
            f"    ├─ Log File:            {self.logging_config.host_log_dir}\n"
            f"    └─ Log Max Line Length: {self.logging_config.log_max_line_length}\n"
            "\n"
            "  Network Configuration:\n"
            f"    ├─ Node Manager Port:   {self.api_config.node_manager_port}\n"
            f"    ├─ Pod IP:              {self.api_config.pod_ip}\n"
            f"    └─ TLS:                 {'Enabled' if self.mgmt_tls_config.enable_tls else 'Disabled'}\n"
            "\n"
            "  Basic Configuration:\n"
            f"    ├─ Job Name:            {self.basic_config.job_name}\n"
            f"    ├─ Role:                {self.basic_config.role}\n"
            f"    ├─ Model:               {self.basic_config.model_name}\n"
            f"    ├─ Device Count:        {self.basic_config.device_num}\n"
            f"    ├─ Multi Endpoints:     {self.basic_config.enable_multi_endpoints}\n"
            f"    ├─ Endpoint Count:      {self.endpoint_config.endpoint_num}\n"
            f"    └─ Hardware Type:       {self.basic_config.hardware_type}\n"
            "\n"
            "  Snapshot Configuration:\n"
            f"    ├─ Snapshot Enable:     "
            f"{'Enabled' if self.snapshot_config.enable_snapshot else 'Disabled'}\n"
            f"    └─ Metadata Path:     "
            f"{(self.snapshot_config.snapshot_metadata_path or '(default)') if self.snapshot_config.enable_snapshot else '(disabled)'}\n"
            "\n"
            "  Parallel Configuration:\n"
            f"    ├─ TP Size:          TP={self.basic_config.parallel_config.tp_size}\n"
            f"    ├─ PP Size:          PP={self.basic_config.parallel_config.pp_size}\n"
            f"    ├─ DP Size:          DP={self.basic_config.parallel_config.dp_size}\n"
            f"    ├─ EP Size:          EP={self.basic_config.parallel_config.ep_size}\n"
            f"    ├─ PCP Size:         PCP={self.basic_config.parallel_config.pcp_size}\n"
            f"    └─ World Size:       World Size={self.basic_config.parallel_config.world_size}\n"
            "\n"
            "  KV Cache Store Configuration:\n"
            f"    ├─ Enabled:              {self.kv_cache_store_config.enable}\n"
            f"    ├─ Backend:              {self.kv_cache_store_config.backend}\n"
            f"    ├─ Service:              {self.kv_cache_store_config.service or '(env: KVS_MASTER_SERVICE)'}\n"
            f"    ├─ Master Address:       {self.kv_cache_store_config.master_server_address or '(derived)'}\n"
            f"    ├─ Deploy Mode:          {self.kv_cache_store_config.mode}\n"
            f"    ├─ Runtime Mode:         {self.kv_cache_store_config.local_service_mode or '(default)'}\n"
            f"    ├─ Store Mode:           {self.kv_cache_store_config.store_mode or '(embedded)'}\n"
            f"    ├─ Global Segment Size:  {self.kv_cache_store_config.global_segment_size or '(default)'}\n"
            f"    ├─ Port:                 {self.kv_cache_store_config.port}\n"
            f"    └─ Local Config Path:    {self.kv_cache_store_config.local_config_path}\n"
            f"{'=' * 80}"
        )
