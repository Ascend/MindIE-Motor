# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
import json
from dataclasses import dataclass, field, asdict
from typing import Any

from motor.common.logger import get_logger
from motor.common.utils.env import Env
from motor.config.etcd import EtcdConfig
from motor.config.port_allocator_config import PortAllocatorConfig
from motor.config.log_config import LoggingConfig
from motor.config.standby import StandbyConfig
from motor.config.tls_config import TLSConfig
from motor.config.validators import validate_log_level, validate_port, validate_positive
from motor.config.config_utils import (
    ConfigKey,
    apply_config_path_metadata,
    apply_standby_persistence_rule,
    finalize_json_config_load,
    init_motor_config,
    log_json_config_load_error,
    raise_if_config_errors,
    reload_dataclass_config_from_json,
    resolve_config_json_path,
    save_instance_config_to_json,
    format_config_summary_header,
    _update_tls_config,
    MGMT_TLS_CONFIG,
    ETCD_TLS_CONFIG,
    GRPC_TLS_CONFIG,
    OBSERVABILITY_TLS_CONFIG,
)


FILE_ENCODING = "utf-8"

logger = get_logger(__name__)


@dataclass
class ApiConfig:
    """API configuration class"""

    # controller API configuration
    controller_api_host: str = field(default_factory=lambda: Env.pod_ip or "127.0.0.1")
    controller_api_dns: str | None = field(default_factory=lambda: Env.controller_service or "127.0.0.1")
    controller_api_port: int = 1026
    observability_api_port: int = 1027


@dataclass
class ObservabilityConfig:
    """observability configuration class"""

    # observability enable/disable
    observability_enable: bool = False

    metrics_ttl: int = 5
    normalize_http_errors: bool = True  # Read when the observability server starts.


@dataclass
class InstanceConfig:
    """Instance management configuration class"""

    # instance assembler configuration
    instance_assemble_timeout: int = 600  # 600 seconds
    # The assembler background threads use threading.Condition and are woken
    # immediately by notify_all() when a new registration arrives or an instance
    # becomes ASSEMBLED.  Registration is infrequent, so the interval only needs
    # to cover assembly-timeout detection and start-command retries.
    instance_assembler_check_interval: int = 30  # 30 seconds
    instance_assembler_cmd_send_interval: int = 30  # 30 seconds

    # instance manager configuration
    instance_manager_check_interval: int = 1  # 1 second
    instance_heartbeat_timeout: int = 10  # 10 seconds
    instance_expired_timeout: int = 1200  # 1200 seconds

    # other instance configuration
    send_cmd_retry_times: int = 3


@dataclass
class EventPusherConfig:
    """Event configuration class"""

    # event consumer configuration (deprecated: consumer now uses queue.get(timeout=1))
    event_consumer_sleep_interval: float = 1.0  # 1 second

    # coordinator heartbeat configuration
    # Uses threading.Condition — woken immediately by notify_all() on stop.
    # Coordinator restart detection is rare, so 10 s is sufficient.
    coordinator_heartbeat_interval: float = 10.0  # 10 seconds

    # periodic full-instance SET sync to coordinator (seconds, 0 = disable)
    coordinator_set_sync_interval: int = 300  # 5 minutes


@dataclass
class DpScaleDownConfig:
    """Advanced tuning for one DP scale-down transaction."""

    # The Controller timeout wraps NodeManager's own engine FT request. Keep
    # enough headroom over NodeManager's default 5s timeout for scheduling,
    # serialization and the HTTP response path.
    request_timeout_sec: float = 11.0
    poll_interval_sec: float = 1.0
    execution_deadline_sec: float = 30.0


@dataclass
class FaultToleranceConfig:
    """Fault tolerance configuration class"""

    # fault tolerance enable/disable
    enable_fault_tolerance: bool = True

    # strategy center configuration
    # The strategy center thread uses threading.Condition and is woken
    # immediately by notify_all() on fault reports, node status changes, or
    # instance lifecycle events.  The interval is only a fallback for periodic
    # strategy re-evaluation, so 10 s is sufficient.
    strategy_center_check_interval: int = 10  # 10 seconds

    # configmap monitoring configuration - ConfigMap namespace and name prefix
    configmap_namespace: str = "kube-system"
    configmap_prefix: str = "mindx-dl-deviceinfo-"

    # k8s certificate path (can be configured per ConfigMap if needed)
    k8s_cert_path: str = ""  # Path to Kubernetes certificates (default: use in-cluster config)

    # scale and recovery strategy configuration
    enable_scale_p2d: bool = True  # Enable/disable scale p2d strategy
    enable_fast_recovery: bool = False  # Master switch for the three fast-recovery policies
    enable_hbm_uce_recovery: bool = True  # 1801 + software UNHEALTHY; abort only
    enable_token_reinference: bool = True  # Lingqu hardware code + software UNHEALTHY; resume allowed
    enable_no_fault_code_recovery: bool = (
        True  # Software UNHEALTHY without a dedicated recovery code or severe hardware fault
    )
    # Compatibility field: fast recovery always preserves streams; configure continuation on the engine.
    resume_requests_after_recovery: bool = False
    #: Per-round engine recovery budget; no-fault-code and token_reinference policies permit a second abort round.
    recovery_round_timeout_sec: int = 120
    hbm_uce_clearance_timeout_sec: int = 60  # Independent clearance stage, including after a failed recovery round
    #: Polling interval for recovery-round completion.
    recovery_poll_interval_sec: float = 1.0
    # Common evidence collection is independent from strategy-specific transaction tuning.
    recovery_request_timeout_sec: float = 11.0
    recovery_preparation_poll_interval_sec: float = 1.0
    engine_relaunch_stability_sec: int = 60  # Continuous healthy time before releasing relaunch relapse protection
    scale_p2d_d_instance_reinit_wait_timeout: int = 60  # seconds to wait for D instance re-init before ScaleP2D

    # Controller-level DP feature switches apply to both prefill and decode.
    # Engine-native capabilities remain in each engine config and are checked
    # independently by FtGate; enabling scale-down never enables them implicitly.
    enable_dp_scale_down: bool = False
    # User switch for elastic scale-up after DP scale-down. The recover API
    # rejects the call when this is false.
    enable_dp_scale_up: bool = False
    dp_scale_down_config: DpScaleDownConfig = field(default_factory=DpScaleDownConfig)
    # Controller-owned window for collecting one DP domain's engine fault
    # statuses after the first UNHEALTHY or DEAD report; shared by fast recovery and scale-down.
    fault_collection_timeout_seconds: float = 120.0
    # Correlate a hardware ConfigMap event with engine FT reports. If no FT
    # report arrives in this window, engine-native recovery is unsafe.
    hardware_ft_correlation_window_sec: float = 5.0
    # Fallback engine relaunch (restart engines in place, then containers):
    # when an engine is reported DEAD or a fast-recovery strategy fails, the
    # strategy center escalates to EngineRelaunchStrategy. Disable this to skip in-place engine relaunch.
    enable_engine_relaunch: bool = True
    #: Total budget for relaunching engines (dispatch + model loading).
    engine_relaunch_complete_timeout_sec: int = 600
    #: Polling interval while waiting for the engines to come back.
    engine_relaunch_poll_interval_sec: float = 5.0
    #: Dispatch retries (with 2s backoff) per NodeManager.
    engine_relaunch_dispatch_retries: int = 3
    #: Consecutive poll failures before a NodeManager counts as unreachable.
    engine_relaunch_nm_unreachable_threshold: int = 3
    # ------------------------------------------------------------------
    # Standalone Memcache KV migration
    # ------------------------------------------------------------------
    # Controller, NodeManager and preStop require explicit opt-in at startup.
    enable_kv_migration: bool = False
    #: Migrate to other active instances before whole-instance fault reconfiguration.
    enable_kv_migration_on_reconfiguration: bool = False
    #: Migration budget per reconfiguring instance or per exiting Pod after preStop request draining.
    kv_migration_timeout_sec: float = 30.0
    # Minutes. Zero disables instance restart circuit breaking.
    instance_circuit_breaker_window: int = 0


@dataclass
class ControllerConfig:
    """Controller configuration class with validation, reload and error handling support"""

    # Configuration sections
    logging_config: LoggingConfig = field(default_factory=LoggingConfig)
    api_config: ApiConfig = field(default_factory=ApiConfig)
    mgmt_tls_config: TLSConfig = field(default_factory=TLSConfig)
    etcd_tls_config: TLSConfig = field(default_factory=TLSConfig)
    grpc_tls_config: TLSConfig = field(default_factory=TLSConfig)
    observability_tls_config: TLSConfig = field(default_factory=TLSConfig)
    instance_config: InstanceConfig = field(default_factory=InstanceConfig)
    event_config: EventPusherConfig = field(default_factory=EventPusherConfig)
    fault_tolerance_config: FaultToleranceConfig = field(default_factory=FaultToleranceConfig)
    observability_config: ObservabilityConfig = field(default_factory=ObservabilityConfig)
    standby_config: StandbyConfig = field(default_factory=StandbyConfig)
    etcd_config: EtcdConfig = field(default_factory=EtcdConfig)
    port_allocator_config: PortAllocatorConfig = field(default_factory=PortAllocatorConfig)
    # Daemon loop check interval (seconds)
    daemon_loop_interval: float = 5.0
    # Token sampling precision alarm: when True, controller terminates decode instance on precision alarm
    precision_auto_recovery_enabled: bool = field(default=False)
    # Copied from motor_deploy_config.hardware_type when loading user_config.json.
    # Empty=legacy (linkdown stored); A2=PD isolation; non-A2=linkdown dropped at ingest.
    hardware_type: str = ""
    # Derived from motor_deploy_config.e_instances_num.
    has_encode_instances: bool = False

    # internal fields
    config_path: str | None = field(default=None, init=False)
    last_modified: float | None = field(default=None, init=False)

    def __post_init__(self):
        """Validate configuration after initialization"""
        init_motor_config(self, "controller")

    @classmethod
    def from_json(cls, json_path: str | None = None, *, startup_kv_migration: bool | None = None) -> "ControllerConfig":
        """Load configuration from JSON file"""
        json_path, config_path = resolve_config_json_path(json_path)

        cfg = {}
        raw = {}
        hardware_type = ""
        try:
            if config_path and config_path.exists():
                with open(config_path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                    if content:  # Only parse if file is not empty
                        raw = json.loads(content)
                        if isinstance(raw, dict) and "motor_controller_config" in raw:
                            cfg = raw.get("motor_controller_config", {})
                            deploy_cfg = raw.get("motor_deploy_config") or {}
                            if isinstance(deploy_cfg, dict):
                                hardware_type = str(deploy_cfg.get("hardware_type") or "")
                            if isinstance(cfg, dict) and cfg.get("hardware_type"):
                                hardware_type = str(cfg.get("hardware_type") or "")
                        else:
                            cfg = raw
                            if isinstance(cfg, dict) and cfg.get("hardware_type"):
                                hardware_type = str(cfg.get("hardware_type") or "")
                        tls_configs = [
                            MGMT_TLS_CONFIG,
                            ETCD_TLS_CONFIG,
                            GRPC_TLS_CONFIG,
                            OBSERVABILITY_TLS_CONFIG,
                        ]
                        _update_tls_config(tls_configs, cfg, raw)
        except (json.JSONDecodeError, Exception) as e:
            log_json_config_load_error(json_path, e)

        try:
            config = cls()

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

            if "etcd_tls_config" in cfg:
                update_config_from_dict(config.etcd_tls_config, cfg["etcd_tls_config"])

            if "grpc_tls_config" in cfg:
                update_config_from_dict(config.grpc_tls_config, cfg["grpc_tls_config"])

            if "observability_tls_config" in cfg:
                update_config_from_dict(config.observability_tls_config, cfg["observability_tls_config"])

            if "instance_config" in cfg:
                update_config_from_dict(config.instance_config, cfg["instance_config"])

            if "event_config" in cfg:
                update_config_from_dict(config.event_config, cfg["event_config"])

            if "fault_tolerance_config" in cfg:
                fault_tolerance_config = dict(cfg["fault_tolerance_config"])
                if "enable_hw_evacuate_migration" in fault_tolerance_config:
                    legacy_migration = fault_tolerance_config.pop("enable_hw_evacuate_migration")
                    fault_tolerance_config.setdefault("enable_kv_migration_on_reconfiguration", legacy_migration)
                dp_scale_down_config = fault_tolerance_config.pop("dp_scale_down_config", None)
                update_config_from_dict(config.fault_tolerance_config, fault_tolerance_config)
                if dp_scale_down_config is not None:
                    if not isinstance(dp_scale_down_config, dict):
                        raise ValueError("dp_scale_down_config must be an object")
                    update_config_from_dict(
                        config.fault_tolerance_config.dp_scale_down_config,
                        dp_scale_down_config,
                    )

            if "standby_config" in cfg:
                update_config_from_dict(config.standby_config, cfg["standby_config"])

            if "etcd_config" in cfg:
                config.etcd_config = EtcdConfig.from_dict(cfg["etcd_config"])

            if "observability_config" in cfg:
                update_config_from_dict(config.observability_config, cfg["observability_config"])

            if "port_allocator_config" in cfg:
                update_config_from_dict(config.port_allocator_config, cfg["port_allocator_config"])

            if "precision_auto_recovery_enabled" in cfg:
                config.precision_auto_recovery_enabled = bool(cfg["precision_auto_recovery_enabled"])

            if "daemon_loop_interval" in cfg:
                config.daemon_loop_interval = float(cfg["daemon_loop_interval"])

            if hardware_type:
                config.hardware_type = hardware_type
            elif isinstance(cfg, dict) and cfg.get("hardware_type"):
                config.hardware_type = str(cfg.get("hardware_type") or "")

            deployment = raw.get("motor_deploy_config") if isinstance(raw, dict) else None
            if isinstance(deployment, dict):
                count = deployment.get("e_instances_num")
                config.has_encode_instances = isinstance(count, int) and not isinstance(count, bool) and count > 0

            apply_config_path_metadata(config, config_path)
            if not config_path:
                config.last_modified = None

            apply_standby_persistence_rule(config)
            if startup_kv_migration is not None:
                config.fault_tolerance_config.enable_kv_migration = startup_kv_migration
            config.validate_config()

            finalize_json_config_load(
                config_path,
                no_path_message="Using default configuration (no config file specified)",
            )

            return config

        except Exception as e:
            logger.error("Failed to create configuration instance: %s", e)
            raise

    def validate_config(self) -> None:
        """Validate the validity of configuration values"""
        if self.etcd_config.enable_etcd_persistence:
            self.etcd_config.validate_hosts(self.etcd_tls_config.enable_tls)
        errors = []

        # Validate logging configuration
        if error := validate_log_level(self.logging_config.log_level):
            errors.append(error)

        if error := validate_positive(self.logging_config.log_max_line_length, "log_max_line_length"):
            errors.append(error)

        # Validate API configuration
        if error := validate_port(self.api_config.controller_api_port, "controller_api_port"):
            errors.append(error)

        # Validate instance configuration
        if error := validate_positive(self.instance_config.instance_assemble_timeout, "instance_assemble_timeout"):
            errors.append(error)

        if error := validate_positive(self.instance_config.instance_heartbeat_timeout, "instance_heartbeat_timeout"):
            errors.append(error)

        if error := validate_positive(self.instance_config.instance_expired_timeout, "instance_expired_timeout"):
            errors.append(error)

        if error := validate_positive(
            self.instance_config.instance_assembler_check_interval, "instance_assembler_check_interval"
        ):
            errors.append(error)

        if error := validate_positive(
            self.instance_config.instance_manager_check_interval, "instance_manager_check_interval"
        ):
            errors.append(error)

        if error := validate_positive(
            self.instance_config.send_cmd_retry_times, "send_cmd_retry_times", allow_zero=True
        ):
            errors.append(error)

        # Validate event configuration
        if error := validate_positive(self.event_config.event_consumer_sleep_interval, "event_consumer_sleep_interval"):
            errors.append(error)

        if error := validate_positive(
            self.event_config.coordinator_heartbeat_interval, "coordinator_heartbeat_interval"
        ):
            errors.append(error)

        # Validate fault tolerance configuration
        if error := validate_positive(
            self.fault_tolerance_config.strategy_center_check_interval, "strategy_center_check_interval"
        ):
            errors.append(error)

        if not (1 <= self.fault_tolerance_config.scale_p2d_d_instance_reinit_wait_timeout <= 600):
            errors.append("scale_p2d_d_instance_reinit_wait_timeout must be in range 1-600")

        ft_config = self.fault_tolerance_config
        if not isinstance(ft_config.enable_kv_migration, bool):
            errors.append("enable_kv_migration must be a boolean")
        if ft_config.enable_kv_migration and not isinstance(ft_config.enable_kv_migration_on_reconfiguration, bool):
            errors.append("enable_kv_migration_on_reconfiguration must be a boolean")
        scale_down_config = ft_config.dp_scale_down_config
        if not (60 <= ft_config.engine_relaunch_complete_timeout_sec <= 3600):
            errors.append("engine_relaunch_complete_timeout_sec must be in range 60-3600")

        if not (1 <= ft_config.engine_relaunch_poll_interval_sec <= 60):
            errors.append("engine_relaunch_poll_interval_sec must be in range 1-60")

        if not (0 <= ft_config.engine_relaunch_dispatch_retries <= 10):
            errors.append("engine_relaunch_dispatch_retries must be in range 0-10")

        if not (1 <= ft_config.engine_relaunch_nm_unreachable_threshold <= 10):
            errors.append("engine_relaunch_nm_unreachable_threshold must be in range 1-10")

        if not (10 <= ft_config.recovery_round_timeout_sec <= 3600):
            errors.append("recovery_round_timeout_sec must be in range 10-3600")

        if not (1 <= ft_config.engine_relaunch_stability_sec <= 3600):
            errors.append("engine_relaunch_stability_sec must be in range 1-3600")

        if not (1 <= ft_config.hbm_uce_clearance_timeout_sec <= 3600):
            errors.append("hbm_uce_clearance_timeout_sec must be in range 1-3600")

        if not (0.1 <= ft_config.recovery_poll_interval_sec <= 60):
            errors.append("recovery_poll_interval_sec must be in range 0.1-60")

        if not (0 < ft_config.recovery_request_timeout_sec <= 60):
            errors.append("recovery_request_timeout_sec must be in range (0, 60]")
        if not (0 < ft_config.recovery_preparation_poll_interval_sec <= 60):
            errors.append("recovery_preparation_poll_interval_sec must be in range (0, 60]")

        if not (0 < scale_down_config.request_timeout_sec <= 60):
            errors.append("dp_scale_down_config.request_timeout_sec must be in range (0, 60]")
        if not (0 < scale_down_config.poll_interval_sec <= 60):
            errors.append("dp_scale_down_config.poll_interval_sec must be in range (0, 60]")
        if not (1 <= scale_down_config.execution_deadline_sec <= 600):
            errors.append("dp_scale_down_config.execution_deadline_sec must be in range 1-600")
        if not (0 < ft_config.fault_collection_timeout_seconds <= 600):
            errors.append("fault_collection_timeout_seconds must be in range (0, 600]")
        if not (0 < ft_config.hardware_ft_correlation_window_sec <= 60):
            errors.append("hardware_ft_correlation_window_sec must be in range (0, 60]")
        timeout = ft_config.kv_migration_timeout_sec
        if ft_config.enable_kv_migration and (type(timeout) not in (int, float) or not 1 <= timeout <= 600):
            errors.append("kv_migration_timeout_sec must be in range [1, 600]")
        window = ft_config.instance_circuit_breaker_window
        if isinstance(window, bool) or not isinstance(window, int) or (window != 0 and not 5 <= window <= 120):
            errors.append("instance_circuit_breaker_window must be 0 or an integer between 5 and 120 minutes")
        # Validate standby configuration
        if error := validate_positive(
            self.standby_config.master_standby_check_interval, "master_standby_check_interval"
        ):
            errors.append(error)

        # Validate daemon configuration
        if error := validate_positive(self.daemon_loop_interval, "daemon_loop_interval"):
            errors.append(error)

        # Validate ETCD configuration
        if error := validate_port(self.etcd_config.etcd_port, "etcd_port"):
            errors.append(error)

        if error := validate_positive(self.etcd_config.etcd_timeout, "etcd_timeout"):
            errors.append(error)

        if error := validate_port(self.api_config.observability_api_port, "observability_api_port"):
            errors.append(error)

        if not isinstance(self.observability_config.normalize_http_errors, bool):
            errors.append("observability_config.normalize_http_errors must be a boolean")

        raise_if_config_errors(errors)

    def reload(self) -> bool:
        """Reload dynamic settings while keeping the process-wide KV migration opt-in."""

        def load_for_reload(path: str) -> "ControllerConfig":
            return self.from_json(path, startup_kv_migration=self.fault_tolerance_config.enable_kv_migration)

        return reload_dataclass_config_from_json(
            self,
            load_for_reload,
            skip_private=True,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert configuration to dictionary with grouped structure"""

        # Use dataclasses.asdict to automatically serialize all config objects
        config_dict = asdict(self)

        # Remove internal fields that shouldn't be in the output
        config_dict.pop("config_path", None)
        config_dict.pop("last_modified", None)
        config_dict.pop("has_encode_instances", None)

        return config_dict

    def save_to_json(self, json_path: str | None = None) -> bool:
        """Save configuration to JSON file"""
        return save_instance_config_to_json(
            self,
            json_path,
            config_key=ConfigKey.MOTOR_CONTROLLER,
            file_encoding=FILE_ENCODING,
            component_name="controller",
        )

    def get_config_summary(self) -> str:
        """Get configuration summary information"""
        title = " " * 22 + "Controller Configuration Summary"
        enable_fault_tolerance = self.fault_tolerance_config.enable_fault_tolerance
        enable_scale_p2d = self.fault_tolerance_config.enable_scale_p2d and enable_fault_tolerance
        enable_fast_recovery = self.fault_tolerance_config.enable_fast_recovery and enable_fault_tolerance
        enable_observability = self.observability_config.observability_enable
        master_standby_check_interval = self.standby_config.master_standby_check_interval
        metrics_ttl = self.observability_config.metrics_ttl
        master_lock_ttl = self.standby_config.master_lock_ttl
        master_lock_key = self.standby_config.master_lock_key
        controller_api = f"{self.api_config.controller_api_host}:{self.api_config.controller_api_port}"
        controller_api_dns = f"{self.api_config.controller_api_dns}:{self.api_config.controller_api_port}"
        return (
            format_config_summary_header(title) + "  Logging Configuration:\n"
            f"    ├─ Log Level:            {self.logging_config.log_level}\n"
            f"    ├─ Log File:             {self.logging_config.host_log_dir}\n"
            f"    └─ Log Max Line Length:  {self.logging_config.log_max_line_length}\n"
            "\n"
            "  Network Configuration:\n"
            f"    ├─ Pod IP:              {Env.pod_ip}\n"
            f"    ├─ Controller API:      {controller_api}\n"
            f"    ├─ Controller API DNS:  {controller_api_dns}\n"
            f"    ├─ Etcd TLS:            {'Enabled' if self.etcd_tls_config.enable_tls else 'Disabled'}\n"
            f"    ├─ GRPC TLS:            {'Enabled' if self.grpc_tls_config.enable_tls else 'Disabled'}\n"
            f"    ├─ Management TLS:      {'Enabled' if self.mgmt_tls_config.enable_tls else 'Disabled'}\n"
            f"    └─ Observability TLS:   {'Enabled' if self.observability_tls_config.enable_tls else 'Disabled'}\n"
            "\n"
            "  Daemon:\n"
            f"    └─ Loop Interval:        {self.daemon_loop_interval} seconds\n"
            "\n"
            "  Instance Management:\n"
            f"    ├─ Assemble Timeout:     {self.instance_config.instance_assemble_timeout} seconds\n"
            f"    ├─ Heartbeat Timeout:    {self.instance_config.instance_heartbeat_timeout} seconds\n"
            f"    └─ Expired Timeout:      {self.instance_config.instance_expired_timeout} seconds\n"
            "\n"
            "  High Availability:\n"
            f"    ├─ Advanced RAS:         {'Enabled' if enable_fault_tolerance else 'Disabled'}\n"
            f"    │   ├─ Scale P2D:        {'Enabled' if enable_scale_p2d else 'Disabled'}\n"
            f"    │   ├─ Fast Recovery:    {'Enabled' if enable_fast_recovery else 'Disabled'}\n"
            f"    │   │   ├─ HBM UCE:    {self.fault_tolerance_config.enable_hbm_uce_recovery}\n"
            f"    │   │   ├─ Token Reinference:      {self.fault_tolerance_config.enable_token_reinference}\n"
            f"    │   │   └─ No Fault Code:          {self.fault_tolerance_config.enable_no_fault_code_recovery}\n"
            f"    │   └─ Hardware Type:    {self.hardware_type or 'unset'}\n"
            f"    ├─ ETCD:\n"
            f"    │   ├─ Persistence:      {'Enabled' if self.etcd_config.enable_etcd_persistence else 'Disabled'}\n"
            f"    │   ├─ Hosts:            {', '.join(self.etcd_config.etcd_hosts)}\n"
            f"    │   ├─ Port:             {self.etcd_config.etcd_port}\n"
            f"    │   └─ Timeout:          {self.etcd_config.etcd_timeout} seconds\n"
            f"    └─ Master/Standby:       {'Enabled' if self.standby_config.enable_master_standby else 'Disabled'}\n"
            f"        ├─ Check Interval:   {master_standby_check_interval} seconds\n"
            f"        ├─ Lock TTL:         {master_lock_ttl} seconds\n"
            f"        └─ Lock Key:         {master_lock_key}\n"
            "\n"
            "  Observability:\n"
            f"    ├─ Enabled:               {'Yes' if enable_observability else 'No'}\n"
            f"    └─ Metrics TTL:           {metrics_ttl} seconds\n"
            "\n"
            "  Configuration:\n"
            f"    └─ Config Path:         {self.config_path or 'Not set'}\n"
            f"{'=' * 80}"
        )
