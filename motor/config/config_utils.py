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
import math
import os
from collections.abc import Callable, Mapping
from dataclasses import fields
from enum import Enum
from pathlib import Path
from typing import Any

from motor.common.logger import get_logger, reconfigure_logging
from motor.common.utils.env import Env
from motor.config.resolver import ConfigResolver, normalize_keys
from motor.config.standby import LOCK_SLASH

logger = get_logger(__name__)

MINDIE_MOTOR_CONFIG_FILENAME = "config_sample.json"
MOTOR_DEPLOY_CONFIG = "motor_deploy_config"
MOTOR_ENGINE_PREFILL_CONFIG = "motor_engine_prefill_config"
MOTOR_ENGINE_DECODE_CONFIG = "motor_engine_decode_config"
MOTOR_ENGINE_UNION_CONFIG = "motor_engine_union_config"
DEFAULT_KV_CONDUCTOR_HTTP_PORT = 13333
FAULT_TOLERANCE_CONFIG_KEY = "fault_tolerance_config"
INSTANCE_CONFIG_KEY = "instance_config"

TLS_CONFIG = "tls_config"
MGMT_TLS_CONFIG = "mgmt_tls_config"
INFER_TLS_CONFIG = "infer_tls_config"
ETCD_TLS_CONFIG = "etcd_tls_config"
GRPC_TLS_CONFIG = "grpc_tls_config"
OBSERVABILITY_TLS_CONFIG = "observability_tls_config"
ENABLE_TLS = "enable_tls"
CA_FILE = "ca_file"
CERT_FILE = "cert_file"
KEY_FILE = "key_file"
CRL_FILE = "crl_file"
ENGINE_CONFIG = "engine_config"
ENGINE_TYPE = "engine_type"
BLOCK_SIZE = "block_size"
KV_EVENTS_CONFIG = "kv-events-config"
PREFILL_KV_EVENT_CONFIG = "prefill_kv_event_config"
ENDPOINT = "endpoint"
REPLAY_ENDPOINT = "replay_endpoint"
KV_CONDUCTOR_CONFIG = "kv_conductor_config"
HTTP_SERVER_PORT = "http_server_port"
RE_REGISTER_INTERVAL_SEC = "re_register_interval_sec"
DEFAULT_RE_REGISTER_INTERVAL_SEC = 30
MODEL_PATH = "model_path"
CONTEXT_BUDGET_MODE = "context_budget_mode"
CONTEXT_BUDGET_ON = "on"
RENDER_CONFIG = "render_config"
ENABLE = "enable"
SSL_ENABLE = "ssl_enable"
SSL_CA_CERTS = "ssl_ca_certs"
SSL_CERTFILE = "ssl_certfile"
SSL_KEYFILE = "ssl_keyfile"
ADDITIONAL_CONFIG = "additional_config"
KV_TRANSFER_CONFIG = "kv_transfer_config"
KV_CONNECTOR_EXTRA_CONFIG = "kv_connector_extra_config"
ENGINE_MODEL_PATH_SECTIONS = (
    "motor_engine_prefill_config",
    "motor_engine_decode_config",
    "motor_engine_encode_config",
    "motor_engine_union_config",
)
DEPLOY_CONFIG = "deploy_config"
P_INSTANCES_NUM = "p_instances_num"
D_INSTANCES_NUM = "d_instances_num"
HYBRID_INSTANCES_NUM = "hybrid_instances_num"
SINGLE_HYBRID_INSTANCE_POD_NUM = "single_hybrid_instance_pod_num"
HYBRID_POD_NPU_NUM = "hybrid_pod_npu_num"


class ConfigKey(Enum):
    MOTOR_CONTROLLER = "motor_controller_config"
    MOTOR_COORDINATOR = "motor_coordinator_config"
    MOTOR_ENGINE_PREFILL = "motor_engine_prefill_config"
    MOTOR_ENGINE_DECODE = "motor_engine_decode_config"
    MOTOR_NODEMANAGER = "motor_nodemanger_config"
    MOTOR_KV_STORE = "kv_cache_store_config"

    @staticmethod
    def is_valid(config_key: str) -> bool:
        return config_key in [key.value for key in ConfigKey]

    @staticmethod
    def get_supported_keys() -> str:
        return ", ".join([key.value for key in ConfigKey])


def save_config_to_json(
    save_path: str,
    config_key: ConfigKey,
    config_dict: dict[str, Any],
    *,
    file_encoding: str,
    component_name: str,
) -> None:
    """Save config dict to JSON, merging into unified config when needed."""
    save_path_obj = Path(save_path)
    if save_path_obj.name == MINDIE_MOTOR_CONFIG_FILENAME:
        unified_config: dict[str, Any] = {}
        if save_path_obj.exists():
            try:
                with open(save_path_obj, "r", encoding=file_encoding) as f:
                    existing = json.load(f)
                    if isinstance(existing, dict):
                        unified_config = existing
            except Exception as e:
                logger.warning(
                    "Failed to read existing unified config: %s, overwrite with %s config",
                    e,
                    component_name,
                )
        unified_config[config_key.value] = config_dict
        with open(save_path_obj, "w", encoding=file_encoding) as f:
            json.dump(unified_config, f, indent=2, ensure_ascii=False)
    else:
        with open(save_path, "w", encoding=file_encoding) as f:
            json.dump(config_dict, f, indent=2, ensure_ascii=False)


def _get_tls_config(user_config_data: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(user_config_data, dict):
        return None
    deploy_config = user_config_data.get(MOTOR_DEPLOY_CONFIG)
    if not isinstance(deploy_config, dict):
        return None
    tls_config = deploy_config.get(TLS_CONFIG)
    if not isinstance(tls_config, dict):
        return None
    return tls_config


def _update_tls_config(
    tls_configs: list[str],
    updated_config: dict[str, Any],
    user_config_data: dict[str, Any],
) -> None:
    tls_config = _get_tls_config(user_config_data)
    if not tls_config:
        return
    for tls_key in tls_configs:
        if tls_key in tls_config:
            updated_config[tls_key] = tls_config[tls_key]


def _update_native_engine_tls_config(
    updated_config: dict[str, Any],
    user_config_data: dict[str, Any],
) -> None:
    if TLS_CONFIG not in user_config_data[MOTOR_DEPLOY_CONFIG]:
        return

    mgmt_tls_config = user_config_data[MOTOR_DEPLOY_CONFIG][TLS_CONFIG].get(MGMT_TLS_CONFIG)
    updated_config[MGMT_TLS_CONFIG] = mgmt_tls_config

    infer_tls_config = user_config_data[MOTOR_DEPLOY_CONFIG][TLS_CONFIG].get(INFER_TLS_CONFIG)
    updated_config[INFER_TLS_CONFIG] = infer_tls_config

    engine_config = updated_config[ENGINE_CONFIG]

    if infer_tls_config and infer_tls_config[ENABLE_TLS]:
        engine_config[SSL_KEYFILE] = infer_tls_config[KEY_FILE]
        engine_config[SSL_CERTFILE] = infer_tls_config[CERT_FILE]
        engine_config[SSL_CA_CERTS] = infer_tls_config[CA_FILE]

    if mgmt_tls_config and mgmt_tls_config[ENABLE_TLS]:
        if KV_TRANSFER_CONFIG not in engine_config:
            engine_config[KV_TRANSFER_CONFIG] = {}
        kv_transfer_config = engine_config[KV_TRANSFER_CONFIG]
        if KV_CONNECTOR_EXTRA_CONFIG not in kv_transfer_config:
            kv_transfer_config[KV_CONNECTOR_EXTRA_CONFIG] = {}
        kv_connector_config = kv_transfer_config[KV_CONNECTOR_EXTRA_CONFIG]
        if TLS_CONFIG not in kv_connector_config:
            kv_connector_config[TLS_CONFIG] = {}
        tls_config = kv_connector_config[TLS_CONFIG]
        tls_config[SSL_ENABLE] = True
        tls_config[SSL_KEYFILE] = infer_tls_config[KEY_FILE]
        tls_config[SSL_CERTFILE] = infer_tls_config[CERT_FILE]
        tls_config[SSL_CA_CERTS] = infer_tls_config[CA_FILE]


def _update_instances_num(
    updated_config: dict[str, Any],
    user_config_data: dict[str, Any],
) -> None:
    if not isinstance(user_config_data, dict):
        return
    deploy_config = user_config_data.get(MOTOR_DEPLOY_CONFIG)
    if not isinstance(deploy_config, dict):
        return

    hybrid_instances = deploy_config.get(HYBRID_INSTANCES_NUM)
    if hybrid_instances is not None:
        updated_config[DEPLOY_CONFIG] = {
            P_INSTANCES_NUM: hybrid_instances,
            D_INSTANCES_NUM: hybrid_instances,
            HYBRID_INSTANCES_NUM: hybrid_instances,
            SINGLE_HYBRID_INSTANCE_POD_NUM: deploy_config.get(SINGLE_HYBRID_INSTANCE_POD_NUM),
            HYBRID_POD_NPU_NUM: deploy_config.get(HYBRID_POD_NPU_NUM),
        }
        return

    updated_config[DEPLOY_CONFIG] = {
        P_INSTANCES_NUM: deploy_config.get(P_INSTANCES_NUM, 1),
        D_INSTANCES_NUM: deploy_config.get(D_INSTANCES_NUM, 1),
    }


def resolve_engine_model_paths(user_config_data: dict[str, Any]) -> list[str]:
    """Collect the distinct served model directories declared by engine sections.

    Used by data-obfuscation to read model-side parameters (image geometry) when the user does
    not configure them explicitly; the result is order-preserving and de-duplicated so a PD
    deployment sharing one weights directory yields a single entry. Engine-specific key variants
    and the legacy ``model_config.model_path`` fallback are owned by ``ConfigResolver``, so this
    helper is limited to the multi-section walk and de-duplication.
    """
    if not isinstance(user_config_data, dict):
        return []
    paths: list[str] = []
    for section_name in ENGINE_MODEL_PATH_SECTIONS:
        section = user_config_data.get(section_name)
        if not isinstance(section, dict):
            continue
        model = ConfigResolver(section).get_model_path()
        if isinstance(model, str) and model.strip() and model not in paths:
            paths.append(model)
    return paths


def _lora_name(module: str | dict[str, Any], field: str) -> str:
    if isinstance(module, str) and module.lstrip().startswith("{"):
        try:
            module = json.loads(module)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} contains invalid JSON: {exc}") from exc

    if isinstance(module, dict):
        name, path = module.get("name"), module.get("path")
    elif isinstance(module, str) and module.count("=") == 1 and "," not in module:
        name, path = module.split("=")
    else:
        raise ValueError(f"{field} must be name=path or a JSON object with name and path")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{field} must declare a nonempty name")
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"{field} must declare a nonempty path")
    return name


def serving_model_roles(user_config: dict[str, Any]) -> tuple[str, ...]:
    """Select the serving pool before reading aliases from possibly inactive sections."""
    deploy = user_config.get(MOTOR_DEPLOY_CONFIG) or {}
    has_pd = user_config.get(MOTOR_ENGINE_PREFILL_CONFIG) and user_config.get(MOTOR_ENGINE_DECODE_CONFIG)
    if HYBRID_INSTANCES_NUM in deploy or (user_config.get(MOTOR_ENGINE_UNION_CONFIG) and not has_pd):
        return ("union",)
    return ("prefill", "decode")


def resolve_vllm_model_names(user_config: dict[str, Any]) -> dict[str, list[str]]:
    """Validate aliases across split roles. A hybrid pool has its own model."""
    roles = serving_model_roles(user_config)
    count = (user_config.get(MOTOR_DEPLOY_CONFIG) or {}).get("e_instances_num")
    if "prefill" in roles and isinstance(count, int) and not isinstance(count, bool) and count > 0:
        roles += ("encode",)
    names = {}
    for role in roles:
        section = user_config.get(f"motor_engine_{role}_config")
        if not section or not isinstance(section, dict) or section.get("engine_type", "vllm").lower() != "vllm":
            continue
        names[role] = ConfigResolver(section).get_served_model_names()
        if role != "prefill" and "prefill" in names and names["prefill"] != names[role]:
            raise ValueError(f"prefill and {role} served_model_name must match in value and order")
    return names


def resolve_request_model_map(user_config_data: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Map configured vLLM model aliases to Base or their actual loaded LoRA name."""
    result: dict[str, dict[str, str]] = {}
    for role in serving_model_roles(user_config_data):
        section_name = f"motor_engine_{role}_config"
        section = user_config_data.get(section_name)
        if not isinstance(section, dict) or section.get("engine_type", "vllm").lower() != "vllm":
            continue
        engine = normalize_keys(section.get("engine_config", {}))
        names = ConfigResolver(section).get_served_model_names()
        mapping = {name: {"kind": "base"} for name in names}
        if engine.get("enable_lora"):
            modules = engine.get("lora_modules", [])
            field = f"{section_name}.engine_config.lora_modules"
            if not isinstance(modules, list):
                raise ValueError(f"{field} must be a list")
            for index, module in enumerate(modules):
                name = _lora_name(module, f"{field}[{index}]")
                if name in mapping:
                    raise ValueError(f"LoRA name {name!r} conflicts with a served base model")
                mapping[name] = {"kind": "lora", "name": name}
        for name, adapter in mapping.items():
            if name in result and result[name] != adapter:
                raise ValueError(f"Request model {name!r} has conflicting cache identities across engines")
            result[name] = adapter
    return result


def _resolve_re_register_interval_sec(user_config_data: dict[str, Any]) -> int:
    motor_coordinator_config = user_config_data.get(ConfigKey.MOTOR_COORDINATOR.value)
    if not isinstance(motor_coordinator_config, dict):
        return DEFAULT_RE_REGISTER_INTERVAL_SEC

    prefill_kv_config = motor_coordinator_config.get(PREFILL_KV_EVENT_CONFIG)
    if isinstance(prefill_kv_config, dict):
        interval = prefill_kv_config.get(RE_REGISTER_INTERVAL_SEC)
        if interval is not None:
            return int(interval)
    return DEFAULT_RE_REGISTER_INTERVAL_SEC


def _resolve_kv_conductor_http_port(user_config_data: dict[str, Any]) -> int:
    kv_conductor_config = user_config_data.get(KV_CONDUCTOR_CONFIG)
    if isinstance(kv_conductor_config, dict):
        port = kv_conductor_config.get(HTTP_SERVER_PORT)
        if port is not None:
            return int(port)
    return DEFAULT_KV_CONDUCTOR_HTTP_PORT


def _build_prefill_kv_event_from_engine_section(
    engine_section: dict[str, Any],
    user_config_data: dict[str, Any],
) -> dict[str, Any] | None:
    engine_config = engine_section.get(ENGINE_CONFIG)
    if not isinstance(engine_config, dict):
        logger.warning("engine_config is not dict")
        return None

    kv_events_config = engine_config.get(KV_EVENTS_CONFIG)
    tokenizer_metadata_needed = (
        _is_context_budget_enabled(user_config_data)
        or _is_render_enabled(user_config_data)
        or _is_dynamic_bucket_enabled(user_config_data)
    )
    if not isinstance(kv_events_config, dict) and not tokenizer_metadata_needed:
        return None
    if not isinstance(kv_events_config, dict):
        kv_events_config = {}

    resolver = ConfigResolver(engine_section)
    return {
        ENDPOINT: kv_events_config.get(ENDPOINT, ""),
        REPLAY_ENDPOINT: kv_events_config.get(REPLAY_ENDPOINT, ""),
        BLOCK_SIZE: engine_config.get("block-size", 128),
        HTTP_SERVER_PORT: _resolve_kv_conductor_http_port(user_config_data),
        MODEL_PATH: resolver.get_model_path(""),
        RE_REGISTER_INTERVAL_SEC: _resolve_re_register_interval_sec(user_config_data),
    }


def _is_context_budget_enabled(user_config_data: dict[str, Any]) -> bool:
    coordinator_config = user_config_data.get(ConfigKey.MOTOR_COORDINATOR.value)
    if not isinstance(coordinator_config, dict):
        return False
    return coordinator_config.get(CONTEXT_BUDGET_MODE) == CONTEXT_BUDGET_ON


def _is_render_enabled(user_config_data: dict[str, Any]) -> bool:
    return resolve_render_enabled(user_config_data)


def resolve_render_enabled(user_config_data: dict[str, Any]) -> bool:
    """Resolve Render intent, with an explicit switch overriding the KV-affinity default."""
    coordinator_config = user_config_data.get(ConfigKey.MOTOR_COORDINATOR.value)
    if not isinstance(coordinator_config, dict):
        coordinator_config = user_config_data
    render_config = coordinator_config.get(RENDER_CONFIG)
    if isinstance(render_config, dict) and ENABLE in render_config:
        return render_config.get(ENABLE) is True

    scheduler_config = coordinator_config.get("scheduler_config")
    if not isinstance(scheduler_config, dict):
        return False
    prefill_scheduler_type = scheduler_config.get(
        "prefill_scheduler_type",
        scheduler_config.get("scheduler_type"),
    )
    if not isinstance(prefill_scheduler_type, str) or prefill_scheduler_type.lower() != "kv_cache_affinity":
        return False

    deploy_config = user_config_data.get(MOTOR_DEPLOY_CONFIG, {})
    if HYBRID_INSTANCES_NUM in deploy_config or MOTOR_ENGINE_PREFILL_CONFIG not in user_config_data:
        section_names = [MOTOR_ENGINE_UNION_CONFIG]
    else:
        section_names = [MOTOR_ENGINE_PREFILL_CONFIG]
        if MOTOR_ENGINE_DECODE_CONFIG in user_config_data:
            section_names.append(MOTOR_ENGINE_DECODE_CONFIG)
    for section_name in section_names:
        section = user_config_data.get(section_name)
        if not isinstance(section, dict) or section.get(ENGINE_TYPE, "vllm") != "vllm":
            logger.warning("Render auto-enable skipped: %s must describe a vllm engine", section_name)
            return False
    return True


def _is_dynamic_bucket_enabled(user_config_data: dict[str, Any]) -> bool:
    coordinator_config = user_config_data.get(ConfigKey.MOTOR_COORDINATOR.value)
    if not isinstance(coordinator_config, dict):
        return False
    scheduler_config = coordinator_config.get("scheduler_config")
    if not isinstance(scheduler_config, dict):
        return False
    # Omitted P/D fields later receive scheduler_type via setdefault.
    legacy = scheduler_config.get("scheduler_type")
    return any(
        scheduler_config.get(key, legacy) == "dynamic_bucket"
        for key in ("prefill_scheduler_type", "decode_scheduler_type")
    )


def _select_kv_event_engine_section(user_config_data: dict[str, Any]) -> dict[str, Any] | None:
    if MOTOR_ENGINE_PREFILL_CONFIG in user_config_data:
        prefill_section = user_config_data.get(MOTOR_ENGINE_PREFILL_CONFIG)
        if isinstance(prefill_section, dict):
            return prefill_section
    if MOTOR_ENGINE_UNION_CONFIG in user_config_data:
        union_section = user_config_data.get(MOTOR_ENGINE_UNION_CONFIG)
        if isinstance(union_section, dict):
            return union_section
    return None


KV_CONDUCTOR_CONFIG = "kv_conductor_config"


def _update_prefill_kv_event_config(updated_config: dict[str, Any], user_config_data: dict[str, Any]) -> None:
    try:
        engine_section = _select_kv_event_engine_section(user_config_data)
        if engine_section is None:
            return

        prefill_kv_event = _build_prefill_kv_event_from_engine_section(engine_section, user_config_data)
        if prefill_kv_event is None:
            return

        existing = updated_config.get(PREFILL_KV_EVENT_CONFIG)
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(prefill_kv_event)
        updated_config[PREFILL_KV_EVENT_CONFIG] = merged
    except Exception as e:
        logger.warning("Failed to get kv event engine config: %s", e)


def _redirect_prefill_kv_event_config(updated_config: dict[str, Any], user_config_data: dict[str, Any]) -> None:
    """Redirect legacy / top-level kv conductor settings into scheduler_config.

    1. Merge top-level ``user_config.kv_conductor_config`` into
       ``scheduler_config.kv_conductor_config`` (deployer convention).
    2. If the user config still has a ``prefill_kv_event_config`` section, merge its
       fields into ``kv_conductor_config`` (backward compat).
    3. Auto-derive connection info from engine sections when fields are unset.
    """
    try:
        reg = updated_config.setdefault("scheduler_config", {}).setdefault(KV_CONDUCTOR_CONFIG, {})

        # ── Top-level user_config.kv_conductor_config (deployer) ──────
        top_level = user_config_data.get(KV_CONDUCTOR_CONFIG)
        if isinstance(top_level, dict):
            for key, value in top_level.items():
                # Coordinator validates identity_mode conflicts before merging that field.
                if key != "identity_mode" and value not in (None, "") and not reg.get(key):
                    reg[key] = value

        # ── Backward compat: migrate old prefill_kv_event_config ──────
        old_config = updated_config.pop(PREFILL_KV_EVENT_CONFIG, None)
        if isinstance(old_config, dict):
            logger.warning(
                "prefill_kv_event_config is deprecated and will be removed in a future version. "
                "Please migrate to top-level kv_conductor_config (or scheduler_config.kv_conductor_config). "
                "See docs/zh/user_guide/features/inference_scheduling/kvcache_affinity.md for details."
            )
            for key in (
                "conductor_service",
                "http_server_port",
                "engine_type",
                "model_path",
                "block_size",
                "endpoint",
                "replay_endpoint",
                "re_register_interval_sec",
            ):
                if key in old_config and not reg.get(key):
                    reg[key] = old_config[key]

        # ── Auto-derive from engine sections ──────────────────────────
        engine_section = _select_kv_event_engine_section(user_config_data)
        if engine_section is not None:
            derived = _build_prefill_kv_event_from_engine_section(engine_section, user_config_data)
            if isinstance(derived, dict):
                for key in ("http_server_port", "model_path", "endpoint", "replay_endpoint", "block_size"):
                    if key in derived and not reg.get(key):
                        reg[key] = derived[key]
    except Exception as e:
        logger.warning("Failed to redirect kv event config: %s", e)


def log_json_config_format_error(json_path: str | None, exc: Exception) -> None:
    logger.warning(
        "Configuration file %s format error: %s, using default configuration",
        json_path,
        exc,
    )


def log_json_config_read_error(json_path: str | None, exc: Exception) -> None:
    logger.warning(
        "Unable to read configuration file %s: %s, using default configuration",
        json_path,
        exc,
    )


def log_json_config_load_error(json_path: str | None, exc: Exception) -> None:
    if isinstance(exc, json.JSONDecodeError):
        log_json_config_format_error(json_path, exc)
    else:
        log_json_config_read_error(json_path, exc)


def refresh_master_lock_key(standby_config: Any, component: str) -> None:
    if standby_config.master_lock_key == "/master_lock":
        standby_config.master_lock_key = LOCK_SLASH + component + standby_config.master_lock_key


def apply_standby_persistence_rule(instance: Any) -> None:
    """If master/standby is enabled, automatically enable ETCD persistence.

    When enable_master_standby is True, the system must persist Coordinator state
    in ETCD so the standby can resume on failover. Without persistence the standby
    cannot restore runtime state, which defeats the purpose of master/standby.
    """
    standby = instance.standby_config
    etcd = instance.etcd_config
    if standby.enable_master_standby and not etcd.enable_etcd_persistence:
        etcd.enable_etcd_persistence = True
        logger.info("Auto-enabled etcd persistence because master/standby mode is enabled")


def init_motor_config(instance: Any, component: str) -> None:
    refresh_master_lock_key(instance.standby_config, component)
    apply_standby_persistence_rule(instance)
    instance.validate_config()


def resolve_config_json_path(json_path: str | None) -> tuple[str | None, Path | None]:
    if json_path is None:
        json_path = Env.user_config_path
    return json_path, Path(json_path) if json_path else None


def has_motor_controller_config(json_path: str | None = None) -> bool:
    """Return whether the user config file includes motor_controller_config."""
    _, config_path = resolve_config_json_path(json_path)
    if not config_path or not config_path.exists():
        return False
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                return False
            raw = json.loads(content)
            if not isinstance(raw, dict):
                return False
            return ConfigKey.MOTOR_CONTROLLER.value in raw
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Failed to inspect motor_controller_config presence: %s", e)
        return False


def apply_config_path_metadata(config: Any, config_path: Path | None) -> None:
    if config_path:
        config.config_path = str(config_path)
        if config_path.exists():
            config.last_modified = config_path.stat().st_mtime
    else:
        config.config_path = None


def log_config_file_loaded(config_path: Path | None) -> None:
    if config_path:
        logger.info("Loading configuration file: %s", config_path)
        if config_path.exists():
            logger.info("Successfully loaded configuration file: %s", config_path)
        else:
            logger.warning(
                "Configuration file does not exist, using default configuration: %s",
                config_path,
            )


def finalize_json_config_load(config_path: Path | None, *, no_path_message: str) -> None:
    log_config_file_loaded(config_path)
    if not config_path:
        logger.info(no_path_message)
    logger.info("Configuration loading completed")


def raise_if_config_errors(errors: list[str]) -> None:
    if errors:
        error_msg = "Configuration validation failed:\n" + "\n".join(f"  - {error}" for error in errors)
        logger.error(error_msg)
        raise ValueError(error_msg)


def sync_dataclass_fields_from(
    target: Any,
    source: Any,
    *,
    skip: frozenset[str] = frozenset(),
    skip_private: bool = True,
) -> None:
    """Copy dataclass field values from source onto target."""
    for dc_field in fields(target):
        name = dc_field.name
        if skip_private and name.startswith("_"):
            continue
        if name in skip:
            continue
        setattr(target, name, getattr(source, name))


def reload_dataclass_config_from_json(
    instance: Any,
    loader: Callable[[str], Any],
    *,
    skip: frozenset[str] = frozenset(),
    skip_private: bool = True,
    success_message: str = "Configuration reload successful",
    error_message: str = "Configuration reload failed: %s",
) -> bool:
    if not instance.config_path or not os.path.exists(instance.config_path):
        logger.warning("Configuration file path does not exist, cannot reload")
        return False

    try:
        current_mtime = os.path.getmtime(instance.config_path)
        if instance.last_modified and current_mtime <= instance.last_modified:
            logger.debug("Configuration file not modified, skipping reload")
            return True

        logger.info("Configuration file change detected, reloading...")
        new_config = loader(instance.config_path)
        sync_dataclass_fields_from(instance, new_config, skip=skip, skip_private=skip_private)
        instance.last_modified = current_mtime
        reconfigure_logging(instance.logging_config)
        logger.info(success_message)
        return True
    except Exception as exc:
        logger.error(error_message, exc)
        return False


def persist_config_to_json(
    save_path: str,
    config_key: ConfigKey,
    config_dict: dict[str, Any],
    *,
    file_encoding: str,
    component_name: str,
) -> bool:
    try:
        save_config_to_json(
            save_path,
            config_key,
            config_dict,
            file_encoding=file_encoding,
            component_name=component_name,
        )
        logger.info("Configuration saved to: %s", save_path)
        return True
    except Exception as exc:
        logger.error("Failed to save configuration: %s", exc)
        return False


def save_instance_config_to_json(
    instance: Any,
    json_path: str | None,
    *,
    config_key: ConfigKey,
    file_encoding: str,
    component_name: str,
    missing_path_message: str = "Save path not specified",
) -> bool:
    save_path = json_path or instance.config_path
    if not save_path:
        logger.error(missing_path_message)
        return False
    return persist_config_to_json(
        save_path,
        config_key,
        instance.to_dict(),
        file_encoding=file_encoding,
        component_name=component_name,
    )


def format_config_summary_header(title: str) -> str:
    separator = "=" * 80
    return f"{separator}\n{title}\n{separator}\n"


def _section(config: Mapping, key: str) -> Mapping:
    value = config.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("%s must be a JSON object or null" % key)
    return value


def _timeout(config: Mapping, key: str, default: float) -> float:
    value = config.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("%s must be a finite non-negative number" % key)
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError("%s must be a finite non-negative number" % key) from error
    if not math.isfinite(number) or number < 0:
        raise ValueError("%s must be a finite non-negative number" % key)
    return number


def fast_recovery_budget(user_config: Mapping) -> int:
    """Cover status collection, two recovery rounds and instance reassembly, with margin."""
    from motor.config.controller import (  # pylint: disable=import-outside-toplevel,cyclic-import
        FaultToleranceConfig,
        InstanceConfig,
    )

    defaults = FaultToleranceConfig()
    instance_defaults = InstanceConfig()
    controller = _section(user_config, ConfigKey.MOTOR_CONTROLLER.value)
    ft = dict(_section(controller, FAULT_TOLERANCE_CONFIG_KEY))
    if not ft.get("enable_fault_tolerance", defaults.enable_fault_tolerance) or not ft.get(
        "enable_fast_recovery", defaults.enable_fast_recovery
    ):
        return 0
    policies = ("enable_hbm_uce_recovery", "enable_token_reinference", "enable_no_fault_code_recovery")
    if not any(ft.get(policy, getattr(defaults, policy)) for policy in policies):
        return 0
    instance = _section(controller, INSTANCE_CONFIG_KEY)
    return math.ceil(
        _timeout(ft, "fault_collection_timeout_seconds", defaults.fault_collection_timeout_seconds)
        + max(
            2 * _timeout(ft, "recovery_round_timeout_sec", defaults.recovery_round_timeout_sec)
            if ft.get("enable_no_fault_code_recovery", defaults.enable_no_fault_code_recovery)
            or ft.get("enable_token_reinference", defaults.enable_token_reinference)
            else 0,
            _timeout(ft, "recovery_round_timeout_sec", defaults.recovery_round_timeout_sec)
            + _timeout(ft, "hbm_uce_clearance_timeout_sec", defaults.hbm_uce_clearance_timeout_sec)
            if ft.get("enable_hbm_uce_recovery", defaults.enable_hbm_uce_recovery)
            else 0,
        )
        + max(
            _timeout(instance, "instance_assemble_timeout", instance_defaults.instance_assemble_timeout),
            _timeout(ft, "engine_relaunch_complete_timeout_sec", defaults.engine_relaunch_complete_timeout_sec)
            if ft.get("enable_engine_relaunch", defaults.enable_engine_relaunch)
            else 0,
        )
        + 30
    )
