# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import ipaddress
import json
import math
import os
import re
import tempfile
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from enum import Enum
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from motor.common.http.key_encryption import set_default_key_encryption_by_name
from motor.common.logger import get_logger
from motor.common.utils.env import Env
from motor.config.config_utils import (
    ETCD_TLS_CONFIG,
    INFER_TLS_CONFIG,
    MGMT_TLS_CONFIG,
    MOTOR_ENGINE_UNION_CONFIG,
    ConfigKey,
    _redirect_prefill_kv_event_config,
    _update_instances_num,
    _update_prefill_kv_event_config,
    _update_tls_config,
    apply_config_path_metadata,
    apply_standby_persistence_rule,
    finalize_json_config_load,
    init_motor_config,
    log_json_config_load_error,
    reload_dataclass_config_from_json,
    resolve_config_json_path,
    resolve_engine_model_paths,
    resolve_render_enabled,
    resolve_request_model_map,
    resolve_vllm_model_names,
    save_instance_config_to_json,
    serving_model_roles,
)
from motor.config.etcd import EtcdConfig
from motor.config.log_config import LoggingConfig
from motor.config.port_allocator_config import PortAllocatorConfig
from motor.config.resolver import ConfigResolver, normalize_keys
from motor.config.standby import StandbyConfig
from motor.config.tls_config import TLSConfig
from motor.config.validators import validate_log_level, validate_port, validate_positive

FILE_ENCODING = "utf-8"

AIGW = "aigw"
ENGINE_CONFIG = "engine_config"
MAX_MODEL_LEN = "max_model_len"
AIGW_ID = "id"
AIGW_OBJECT = "object"
AIGW_OWNED_BY = "owned_by"
AIGW_OBJECT_MODEL = "model"
AIGW_OWNED_BY_MOTOR = "motor"
AIGW_P_MAX_SEQLEN = "p_max_seqlen"
AIGW_D_MAX_SEQLEN = "d_max_seqlen"
SLO_TTFT = "slo_ttft"
SLO_TPOT = "slo_tpot"

logger = get_logger(__name__)

MGMT_API_KEY_HEADER = "X-Motor-Management-Key"


def merge_identity_config(coordinator: dict[str, Any], user_config: dict[str, Any]) -> None:
    """Merge the identity mode and reject conflicting top-level/nested values."""
    top_level = user_config.get("kv_conductor_config", {})
    if not isinstance(top_level, dict) or "identity_mode" not in top_level:
        return
    nested = coordinator.setdefault("scheduler_config", {}).setdefault("kv_conductor_config", {})
    if "identity_mode" in nested and nested["identity_mode"] != top_level["identity_mode"]:
        raise ValueError("Conflicting kv_conductor_config.identity_mode values")
    nested["identity_mode"] = top_level["identity_mode"]


def _require_engine_config(engine_section: dict[str, Any], *, source: str) -> dict[str, Any]:
    if ENGINE_CONFIG not in engine_section:
        raise KeyError(
            f"'{ENGINE_CONFIG}' not found in {source} config. Available keys: {sorted(engine_section.keys())}"
        )
    return normalize_keys(engine_section[ENGINE_CONFIG])


def _decode_runtime_guard_enabled(raw: dict[str, Any]) -> bool:
    """Derive the observer switch from Decode's configured detectors."""
    decode = raw.get(ConfigKey.MOTOR_ENGINE_DECODE.value, {})
    engine = decode.get(ENGINE_CONFIG, {}) if isinstance(decode, dict) else {}
    if not isinstance(engine, dict):
        return False
    additional = engine.get("additional_config", engine.get("additional-config", {}))
    if isinstance(additional, str):
        try:
            additional = json.loads(additional)
        except (ValueError, TypeError):
            return False
    runtime = additional.get("runtime_config", {}) if isinstance(additional, dict) else {}
    detectors = runtime.get("detector", {}) if isinstance(runtime, dict) else {}
    return isinstance(detectors, dict) and any(
        isinstance(detector, dict) and detector.get("enabled") is True for detector in detectors.values()
    )


def _require_max_model_len(engine_cfg: dict[str, Any], *, source: str) -> Any:
    if MAX_MODEL_LEN not in engine_cfg:
        raise KeyError(
            f"'{MAX_MODEL_LEN}' not found in {source} engine_config. Available keys: {sorted(engine_cfg.keys())}"
        )
    return engine_cfg[MAX_MODEL_LEN]


def _apply_aigw_common_fields(aigw: dict[str, Any], *, model_id: str) -> None:
    aigw.setdefault(AIGW_ID, model_id)
    aigw.setdefault(AIGW_OBJECT, AIGW_OBJECT_MODEL)
    aigw.setdefault(AIGW_OWNED_BY, AIGW_OWNED_BY_MOTOR)
    aigw.setdefault(SLO_TTFT, 1000)
    aigw.setdefault(SLO_TPOT, 50)


def _build_aigw_model_metadata(cfg: dict[str, Any], user_config_data: dict[str, Any]) -> None:
    """Fill ``cfg['aigw']`` from engine sections when possible.

    Use the configured pool, preferring complete PD when the mode is implicit. Only missing
    ``aigw`` keys are filled; explicit user values in ``motor_coordinator_config.aigw``
    are preserved.
    """
    prefill = user_config_data.get(ConfigKey.MOTOR_ENGINE_PREFILL.value)
    decode = user_config_data.get(ConfigKey.MOTOR_ENGINE_DECODE.value)
    union = user_config_data.get(MOTOR_ENGINE_UNION_CONFIG)

    if prefill and decode and "prefill" in serving_model_roles(user_config_data):
        prefill_engine = _require_engine_config(prefill, source="prefill")
        decode_engine = _require_engine_config(decode, source="decode")
        model_id = ConfigResolver(prefill).get_model_name()
        _apply_aigw_common_fields(cfg.setdefault(AIGW, {}), model_id=model_id)
        cfg[AIGW].setdefault(AIGW_P_MAX_SEQLEN, _require_max_model_len(prefill_engine, source="prefill"))
        cfg[AIGW].setdefault(AIGW_D_MAX_SEQLEN, _require_max_model_len(decode_engine, source="decode"))
        return

    if isinstance(union, dict) and union:
        union_engine = _require_engine_config(union, source="union")
        model_id = ConfigResolver(union).get_model_name()
        _apply_aigw_common_fields(cfg.setdefault(AIGW, {}), model_id=model_id)
        max_model_len = _require_max_model_len(union_engine, source="union")
        # Hybrid has one engine; expose the same limit on both P/D fields for API parity.
        cfg[AIGW].setdefault(AIGW_P_MAX_SEQLEN, max_model_len)
        cfg[AIGW].setdefault(AIGW_D_MAX_SEQLEN, max_model_len)


# Role shm and heartbeat (Coordinator Daemon liveness).
# Not configurable; use these constants so Daemon and Mgmt stay in sync.
ROLE_SHM_NAME = "coordinator_standby_role"
ROLE_SHM_SIZE = 9  # 1 byte role (byte0) + 8 bytes heartbeat (bytes 1-8, little-endian uint64)
ROLE_SHM_MASTER = 1  # byte0 value when this node is master
ROLE_SHM_STANDBY = 0  # byte0 value when standby or unknown
ROLE_SHM_ISOLATED = 2  # lock renew failed; must leave the inference Service now
ROLE_HEARTBEAT_INTERVAL_SEC = 2.0
ROLE_HEARTBEAT_STALE_SEC = 5.0


def _default_skip_paths() -> set[str]:
    return {
        "/",
        "/startup",
        "/readiness",
        "/liveness",
        "/metrics",
        "/instances/refresh",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/favicon.ico",
        "/v1/metaserver",
    }


def default_rate_limit_skip_paths() -> list[str]:
    return [
        "/liveness",
        "/readiness",
        "/metrics",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/favicon.ico",
        "/startup",
        "/v1/metaserver",
    ]


def _merge_kv_store_metrics_config(cfg: dict, raw: dict) -> None:
    """Populate ``prometheus_metrics_config`` defaults from ``kv_cache_store_config``.

    Only fills fields that are NOT already explicitly set in the prometheus config.
    Called during ``CoordinatorConfig.from_json()``, before the dict is applied to
    the dataclass.
    """
    kv = raw.get("kv_cache_store_config", {}) if isinstance(raw, dict) else {}
    if not isinstance(kv, dict) or not kv:
        return
    pm = cfg.setdefault("prometheus_metrics_config", {})
    pm.setdefault("kv_store_backend", kv.get("backend", ""))
    pm.setdefault(
        "kv_store_service",
        kv.get("service", "") or os.getenv("KVS_MASTER_SERVICE", ""),
    )
    pm.setdefault("kv_store_metrics_port", kv.get("metrics_port", 0) or int(os.getenv("KV_STORE_METRICS_PORT", "0")))
    pm.setdefault(
        "kv_store_metrics_endpoint",
        os.getenv("KV_STORE_METRICS_URL", ""),
    )
    if not pm.get("enable_kv_store_metrics"):
        # Auto-enable only when there is a scrape target. An HA master address
        # ("etcd://..."/"redis://...") exposes no single host, so the endpoint must be
        # configured explicitly; otherwise stay disabled instead of warning every cycle.
        pm["enable_kv_store_metrics"] = bool(pm.get("kv_store_service") or pm.get("kv_store_metrics_endpoint"))


class SchedulerType(Enum):
    LOAD_BALANCE = "load_balance"
    ROUND_ROBIN = "round_robin"
    KV_CACHE_AFFINITY = "kv_cache_affinity"
    DYNAMIC_BUCKET = "dynamic_bucket"

    @classmethod
    def from_string(cls, value: str) -> "SchedulerType | None":
        """Convert string to SchedulerType enum."""
        try:
            return cls[value.upper()]
        except (KeyError, AttributeError):
            logger.warning("Invalid scheduler type: %s", value)
            return None


# Sub-strategy selected by SchedulerConfig.kv_affinity.mode when a role uses kv_cache_affinity.
#   "unified"    - single score fusing affinity and live load (default).
#   "load_gated" - keep the N least-loaded endpoints, then pick the longest cached prefix.
KV_AFFINITY_MODE_UNIFIED = "unified"
KV_AFFINITY_MODE_LOAD_GATED = "load_gated"
KV_AFFINITY_MODES = (KV_AFFINITY_MODE_UNIFIED, KV_AFFINITY_MODE_LOAD_GATED)

CONTEXT_BUDGET_MODE = "context_budget_mode"
CONTEXT_BUDGET_OFF = "off"
CONTEXT_BUDGET_ON = "on"
CONTEXT_BUDGET_MODES = (
    CONTEXT_BUDGET_OFF,
    CONTEXT_BUDGET_ON,
)

# Legacy flat scheduler_config keys → nested kv_affinity field names.
_LEGACY_KV_AFFINITY_FLAT_KEYS = {
    "kv_affinity_mode": "mode",
    "kv_affinity_load_weight": "load_weight",
    "kv_affinity_overlap_credit": "overlap_credit",
    "kv_affinity_prefill_load_scale": "prefill_load_scale",
    "kv_affinity_load_gate_topn": "load_gate_topn",
    "kv_affinity_w_npu": "w_npu",
    "kv_affinity_w_cpu": "w_cpu",
    "kv_affinity_w_disk": "w_disk",
    "kv_affinity_w_cpu_remote": "w_cpu_remote",
    "kv_affinity_w_disk_remote": "w_disk_remote",
}


def _migrate_legacy_scheduler_type(scheduler_dict: dict[str, Any]) -> None:
    """Map deprecated ``scheduler_type`` onto both P/D fields when they are omitted."""
    if "scheduler_type" not in scheduler_dict:
        return
    legacy = scheduler_dict.pop("scheduler_type")
    scheduler_dict.setdefault("prefill_scheduler_type", legacy)
    scheduler_dict.setdefault("decode_scheduler_type", legacy)
    logger.warning(
        "scheduler_config.scheduler_type is deprecated; set prefill_scheduler_type and decode_scheduler_type instead"
    )


def _migrate_legacy_kv_affinity_flat_keys(scheduler_dict: dict[str, Any]) -> None:
    """Move deprecated flat ``kv_affinity_*`` keys into ``scheduler_config.kv_affinity``.

    Nested ``kv_affinity`` values win when both forms are present.
    """
    legacy: dict[str, Any] = {}
    for old_key, new_key in _LEGACY_KV_AFFINITY_FLAT_KEYS.items():
        if old_key in scheduler_dict:
            legacy[new_key] = scheduler_dict.pop(old_key)
    if not legacy:
        return
    logger.warning(
        "scheduler_config.kv_affinity_* flat keys are deprecated; "
        "migrate to scheduler_config.kv_affinity.{mode,load_weight,...}"
    )
    nested = scheduler_dict.setdefault("kv_affinity", {})
    if not isinstance(nested, dict):
        scheduler_dict["kv_affinity"] = dict(legacy)
        return
    for key, value in legacy.items():
        nested.setdefault(key, value)


# Deprecated flat two-bucket tunables replaced by the list-based layout.
_LEGACY_DYNAMIC_BUCKET_KEYS = (
    "dynamic_bucket_short_median",
    "dynamic_bucket_long_median",
    "dynamic_bucket_border",
    "dynamic_bucket_length_scale",
    "dynamic_bucket_load_scale",
    "dynamic_bucket_short_bucket_count",
    "dynamic_bucket_long_bucket_count",
)

# List-based layout fields; their presence means the legacy layout is superseded.
_DYNAMIC_BUCKET_LAYOUT_KEYS = (
    "dynamic_bucket_boundaries",
    "dynamic_bucket_medians",
    "dynamic_bucket_counts",
    "dynamic_bucket_length_scales",
    "dynamic_bucket_load_scales",
)


def _migrate_legacy_dynamic_bucket_keys(scheduler_dict: dict[str, Any]) -> None:
    """Translate the deprecated two-bucket tunables into the list-based layout.

    The legacy keys described exactly one short/long split.  When the config
    already uses any list-based layout field, the new form wins and the legacy
    keys are dropped with a warning.  Otherwise the legacy values (or their
    historical defaults) are applied so existing tuning keeps working after an
    upgrade.
    """
    legacy_keys = [key for key in _LEGACY_DYNAMIC_BUCKET_KEYS if key in scheduler_dict]
    if not legacy_keys:
        return

    short_median = scheduler_dict.pop("dynamic_bucket_short_median", 16 * 1024)
    long_median = scheduler_dict.pop("dynamic_bucket_long_median", 96 * 1024)
    border = scheduler_dict.pop("dynamic_bucket_border", 32 * 1024)
    length_scale = scheduler_dict.pop("dynamic_bucket_length_scale", 1.0)
    load_scale = scheduler_dict.pop("dynamic_bucket_load_scale", 4.0)
    short_count = scheduler_dict.pop("dynamic_bucket_short_bucket_count", 0)
    long_count = scheduler_dict.pop("dynamic_bucket_long_bucket_count", 0)

    if any(key in scheduler_dict for key in _DYNAMIC_BUCKET_LAYOUT_KEYS):
        logger.warning(
            "scheduler_config legacy dynamic_bucket keys (%s) are ignored because "
            "the list-based dynamic bucket layout is configured",
            ", ".join(legacy_keys),
        )
        return

    logger.warning(
        "scheduler_config.dynamic_bucket_* flat keys are deprecated; use "
        "dynamic_bucket_boundaries/medians/counts/length_scales/load_scales instead"
    )
    scheduler_dict["dynamic_bucket_boundaries"] = [border]
    scheduler_dict["dynamic_bucket_medians"] = [short_median, long_median]
    scheduler_dict["dynamic_bucket_counts"] = [short_count, long_count]
    scheduler_dict["dynamic_bucket_length_scales"] = [length_scale, length_scale]
    scheduler_dict["dynamic_bucket_load_scales"] = [load_scale, load_scale]
    scheduler_dict["dynamic_bucket_legacy_layout"] = True


@dataclass
class KvConductorConfig:
    """KV cache event registration configuration for kv-conductor.

    Controls how the Coordinator connects to and registers endpoints with
    the kv-conductor.  Behaviour varies by ``store_backend``:

    - Mooncake / Memcache: register the pool once (``pool_endpoint``) +
      per-DP HBM via ``npu_endpoint``.
    - YuanRong: per-DP NPU via ``npu_endpoint`` (port + ``dp_rank``);
      CPU/Disk once per node via ``cpu_endpoint`` / ``disk_endpoint``
      (base port, no ``dp_rank`` offset).

    Endpoint patterns use ``*`` as IP placeholder. NPU (and Mooncake/Memcache
    HBM) add ``dp_rank`` to the port, e.g. ``"tcp://*:15557"`` resolves to
    ``tcp://<endpoint_ip>:<15557 + dp_rank>``. YuanRong CPU/Disk use the
    base port on the node IP (no ``dp_rank`` offset).

    This config replaces the legacy ``prefill_kv_event_config`` —
    connection info (``conductor_service``, ``http_server_port``) and
    engine metadata (``engine_type``, ``model_path``) are now part of
    this unified config.
    """

    # ── Conductor connection ──────────────────────────────────────────
    conductor_service: str = field(default_factory=lambda: Env.conductor_service or "")
    """kv-conductor hostname / IP. Empty disables the KV conductor."""

    http_server_port: int = 13333
    """kv-conductor HTTP API port."""

    query_encoding: str = "msgpack"
    """Wire encoding for ``/query`` requests to the kv-conductor.

    - ``"msgpack"`` (default): MessagePack body + ``application/msgpack``
      Content-Type; ~2× faster decode and ~50% smaller payloads on
      long-context (1M+ token) queries.
    - ``"json"``: legacy JSON encoding (for older kv-conductor versions).
    """

    global_hit: bool = False
    """Ask kv-conductor to compute the shared-pool global hit fields.

    Default ``False`` keeps the ownership-agnostic global walk off; set
    ``True`` (together with a positive ``w_cpu_remote`` / ``w_disk_remote``)
    to enable shared-pool scoring. The response carries zero global fields
    while disabled.
    """

    # ── KV cache identity ─────────────────────────────────────────────
    identity_mode: str = "legacy"
    """``v1`` requires a resolved identity and server protocol confirmation for cache scores."""

    store_backend: str = ""
    """KV cache pooling backend: "Mooncake", "Memcache", "YuanRong"."""

    block_size: int = 128
    """KV block size in tokens — determines token→hash granularity.

    Must match the main-attention KV event ``block_size``, not necessarily
    the engine ``--block-size`` / scheduler LCM. In hybrid-KV models (e.g.
    DeepSeek-V4 MLA = 128 while ``--block-size`` may be 32), register the
    MLA event grain or events are dropped as ``block_size_mismatch``.
    Default 128."""

    engine_type: str = "vLLM"
    """Inference engine type, sent to conductor on registration."""

    model_path: str = ""
    """Model path / name, used as ``modelname`` in registration."""

    # ── Endpoint patterns ─────────────────────────────────────────────
    pool_endpoint: str = ""
    """Pool service endpoint for centralized backends, e.g. "tcp://kvp-master:5557"."""

    npu_endpoint: str = ""
    """Per-DP HBM ZMQ PUB endpoint pattern, e.g. "tcp://*:50090"."""

    xpu_endpoint: str = ""
    """Deprecated alias of ``npu_endpoint``; used when ``npu_endpoint`` is empty."""

    cpu_endpoint: str = ""
    """Per-DP CPU/DDR ZMQ PUB endpoint pattern, e.g. "tcp://*:15558"."""

    disk_endpoint: str = ""
    """Per-DP DISK/SSD ZMQ PUB endpoint pattern, e.g. "tcp://*:15558"."""

    endpoint: str = ""
    """Legacy fallback endpoint pattern for all media."""

    replay_endpoint: str = ""
    """Per-DP replay endpoint pattern, e.g. "tcp://*:6667".
    vLLM's ZMQ ROUTER for re-broadcasting buffered KV events on
    conductor restart recovery. Resolved via IP + dp_rank like other endpoints."""

    re_register_interval_sec: int = 0
    """Interval in seconds for periodic KV instance re-registration.
    0 or negative disables the re-registration timer."""


@dataclass
class KvAffinityConfig:
    """Tunables for ``kv_cache_affinity`` (used when a role selects that policy).

    Nested under ``scheduler_config.kv_affinity`` in user JSON.
    """

    # Which kv_cache_affinity sub-strategy to use (see KV_AFFINITY_MODES):
    #   "unified"    - single score fusing affinity and live load, pick the minimum (default).
    #   "load_gated" - keep the N least-loaded endpoints, then pick the longest cached prefix.
    mode: str = KV_AFFINITY_MODE_UNIFIED
    # Weight of an endpoint's live workload in the "unified" score. 1.0 puts load on equal footing
    # with the affinity-discounted prefill cost; 0 makes the unified score affinity-only (longest
    # prefix wins, load-blind).
    load_weight: float = 1.0
    # How much a cached prefix discounts prefill work (default 1.0).
    overlap_credit: float = 1.0
    # Weight of the (affinity-discounted) prefill cost in the unified score (default 1.0).
    prefill_load_scale: float = 1.0
    # Number of least-loaded endpoints kept by the "load_gated" mode before the affinity
    # tie-break. Only used when mode="load_gated"; 0 (default) falls back to 2.
    load_gate_topn: int = 0
    # Weights for exclusive per-medium matched blocks from kv-conductor.
    # Defaults ignore Disk when scoring affinity.
    w_npu: float = 1.0
    w_cpu: float = 1.0
    w_disk: float = 0.0
    # Weights for pool-global blocks beyond the local coverage (blocks stored
    # by another node of the same shared pool). Default 0 keeps the previous
    # local-only scoring; enable only when the store backend is cluster-wide.
    w_cpu_remote: float = 0.0
    w_disk_remote: float = 0.0
    # Minimum prefix hit rate required to keep affinity routing. 0 disables the gate
    # (always score by affinity). Values in (0, 1] require
    # max(matched_tokens) / prompt_tokens > threshold; otherwise fall back to load_balance.
    hit_rate_threshold: float = 0.0


@dataclass
class PolicyPluginConfig:
    """External endpoint policy configuration shared by one configured role group."""

    role: list[str] = field(default_factory=list)
    name: str = ""
    options: dict[str, Any] = field(default_factory=dict)
    timeout_ms: int = 50
    startup_timeout_ms: int = 5000
    cooldown_seconds: float = 30.0

    def validate(self) -> None:
        """Reject malformed configuration without importing any plugin code."""
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 128:
            raise ValueError("policy_plugin.name must be a non-empty string of at most 128 characters")
        if not isinstance(self.options, dict):
            raise ValueError("policy_plugin.options must be a JSON object")
        json.dumps(self.options, allow_nan=False)
        if (
            not isinstance(self.role, list)
            or not self.role
            or any(
                not isinstance(role, str) or role not in ("prefill", "decode", "union", "encode") for role in self.role
            )
            or len(set(self.role)) != len(self.role)
        ):
            raise ValueError("policy_plugin.role must be a non-empty list of unique roles: prefill/decode/union/encode")
        for key in ("timeout_ms", "startup_timeout_ms"):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 60000:
                raise ValueError("policy_plugin.%s must be an integer in [1, 60000]" % key)
        value = self.cooldown_seconds
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 1:
            raise ValueError("policy_plugin.cooldown_seconds must be finite and >= 1")


SESSION_AFFINITY_REBALANCE_ROLES = ("prefill", "decode", "union", "encode")
_SESSION_AFFINITY_REBALANCE_FIELDS = frozenset(
    {
        "enabled",
        "roles",
        "budget",
        "budget_window_s",
        "cooldown_s",
        "load_weight",
        "min_cost",
        "skew_ratio",
        "state_dir",
    }
)


@dataclass
class SessionAffinityRebalanceConfig:
    """Motor-owned admission policy for built-in session-affinity rebalancing."""

    enabled: bool = False
    roles: list[str] = field(default_factory=lambda: ["prefill", "union"])
    budget: float = 0.0
    budget_window_s: float = 10.0
    cooldown_s: float = 30.0
    load_weight: float = 1.0
    min_cost: float = 0.0
    skew_ratio: float = 0.3
    state_dir: str = "/dev/shm"  # nosec B108 -- POSIX shared memory namespace

    def validate(self) -> None:
        """Validate all rebalance settings before workers start."""
        prefix = "session_affinity_rebalance"
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{prefix}.enabled must be a boolean")
        if not isinstance(self.roles, list) or not self.roles:
            raise ValueError(f"{prefix}.roles must be a non-empty list of roles")
        if any(not isinstance(role, str) or role not in SESSION_AFFINITY_REBALANCE_ROLES for role in self.roles):
            allowed = ", ".join(SESSION_AFFINITY_REBALANCE_ROLES)
            raise ValueError(f"{prefix}.roles must contain only: {allowed}")
        if len(set(self.roles)) != len(self.roles):
            raise ValueError(f"{prefix}.roles must not contain duplicates")

        def require_number(name: str, *, positive: bool = False) -> None:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{prefix}.{name} must be a finite number")
            if positive and value <= 0:
                raise ValueError(f"{prefix}.{name} must be greater than 0")
            if not positive and value < 0:
                raise ValueError(f"{prefix}.{name} cannot be negative")

        require_number("budget")
        require_number("budget_window_s", positive=True)
        require_number("cooldown_s")
        require_number("load_weight")
        require_number("min_cost")
        require_number("skew_ratio")
        if self.enabled and self.budget <= 0:
            raise ValueError(f"{prefix}.budget must be greater than 0 when enabled")
        if (
            not isinstance(self.state_dir, str)
            or not self.state_dir
            or self.state_dir != self.state_dir.strip()
            or "\x00" in self.state_dir
            or not os.path.isabs(self.state_dir)
        ):
            raise ValueError(f"{prefix}.state_dir must be a non-empty absolute path")


def normalize_session_affinity_rebalance_config(value: Any) -> SessionAffinityRebalanceConfig:
    """Normalize and validate the nested rebalance configuration."""
    if value is None:
        config = SessionAffinityRebalanceConfig()
    elif isinstance(value, SessionAffinityRebalanceConfig):
        config = value
    elif isinstance(value, dict):
        unknown = set(value) - _SESSION_AFFINITY_REBALANCE_FIELDS
        if unknown:
            raise ValueError("session_affinity_rebalance has unknown key(s): %s" % ", ".join(sorted(unknown)))
        try:
            config = SessionAffinityRebalanceConfig(**value)
        except TypeError as exc:
            raise ValueError("session_affinity_rebalance: %s" % exc) from exc
    else:
        raise ValueError("session_affinity_rebalance must be an object")
    config.validate()
    return config


def normalize_policy_plugins(value: Any) -> list[PolicyPluginConfig]:
    """Validate and normalize role-scoped plugin entries with indexed errors."""
    if isinstance(value, dict):
        if "roles" in value:
            raise ValueError(
                "scheduler_config.policy_plugin uses the old object/roles schema; use a list of items with role"
            )
        raise ValueError("scheduler_config.policy_plugin must be a list of role plugin objects")
    if not isinstance(value, list):
        raise ValueError("scheduler_config.policy_plugin must be a list")
    allowed = {"role", "name", "options", "timeout_ms", "startup_timeout_ms", "cooldown_seconds"}
    roles = set()
    plugins = []
    for index, item in enumerate(value):
        path = "scheduler_config.policy_plugin[%d]" % index
        if isinstance(item, PolicyPluginConfig):
            plugin = item
        elif isinstance(item, dict):
            unknown = set(item) - allowed
            if unknown:
                raise ValueError("%s has unknown key(s): %s" % (path, ", ".join(sorted(unknown))))
            for required in ("role", "name"):
                if required not in item:
                    raise ValueError("%s.%s is required" % (path, required))
            try:
                plugin = PolicyPluginConfig(**item)
            except TypeError as exc:
                raise ValueError("%s: %s" % (path, exc)) from exc
        else:
            raise ValueError("%s must be an object" % path)
        try:
            plugin.validate()
        except (TypeError, ValueError) as exc:
            raise ValueError("%s: %s" % (path, exc)) from exc
        overlap = roles.intersection(plugin.role)
        if overlap:
            raise ValueError("%s.role duplicates role(s): %s" % (path, ", ".join(sorted(overlap))))
        roles.update(plugin.role)
        plugins.append(plugin)
    return plugins


@dataclass
class SchedulerConfig:
    prefill_scheduler_type: SchedulerType = field(default=SchedulerType.LOAD_BALANCE)
    decode_scheduler_type: SchedulerType = field(default=SchedulerType.LOAD_BALANCE)
    policy_plugin: list[PolicyPluginConfig] = field(default_factory=list)
    session_affinity_rebalance: SessionAffinityRebalanceConfig = field(default_factory=SessionAffinityRebalanceConfig)
    enable_pd_separation_fallback_to_hybrid: bool = True
    # Weight of the instance average workload in endpoint-first load balancing.
    # 0 means pure global endpoint minimum; small values preserve instance pressure awareness.
    endpoint_instance_score_weight: float = 0.05
    # Dynamic sequence-length bucket tunables. Boundaries are inclusive upper
    # bounds in tokens: bucket i covers (boundaries[i-1], boundaries[i]] and the
    # last bucket is open-ended. Medians/counts/scales are aligned one-to-one with
    # the buckets; an empty scales list broadcasts the default to every bucket.
    dynamic_bucket_length_scales: list[float] = field(default_factory=list)
    dynamic_bucket_load_scales: list[float] = field(default_factory=list)
    dynamic_bucket_boundaries: list[int] = field(default_factory=lambda: [32 * 1024])
    dynamic_bucket_medians: list[int] = field(default_factory=list)
    dynamic_bucket_counts: list[int] = field(default_factory=list)
    # Internal migration marker: retain the historical two-bucket constraints and counts.
    dynamic_bucket_legacy_layout: bool = False
    # Window (seconds) for per-worker per-DP telemetry: one log line per DP
    # with request count and SHM active_tokens (dp_stats). Independent of
    # kv_affinity hit telemetry. 0 disables emission.
    dp_stats_window: int = 60
    # Soft-priority admission (Agent Hint `priority`), Phase 3. Both default off.
    # priority_load_threshold: endpoint workload score (active tokens) above which an
    # endpoint is considered overloaded for NORMAL-priority requests; 0 disables the
    # gate. The gate never fails a request (falls back to the unfiltered pool).
    priority_load_threshold: int = 0
    # priority_admission_level: hint priority >= this value bypasses the soft-load
    # gate and consumes the rate limiter's priority reserve. Single source shared by
    # the scheduler gate and the rate limiter.
    priority_admission_level: int = 3
    # Soft session-affinity capacity gate. 0 disables it (historical hard
    # stickiness). When > 0, a pinned instance whose SHM active-token load is
    # above ``min_load * (1 + ratio)`` loses the pin and the request falls back
    # to load_balance. This implements the handoff's "affinity is a preference,
    # never a capacity override" rule.
    affinity_load_gate_ratio: float = 0.0
    # kv_cache_affinity tunables (affinity + load + per-medium weights).
    kv_affinity: KvAffinityConfig = field(default_factory=KvAffinityConfig)
    # KV event registration config for kv-conductor.
    kv_conductor_config: KvConductorConfig = field(default_factory=KvConductorConfig)

    def __post_init__(self) -> None:
        self.policy_plugin = normalize_policy_plugins(self.policy_plugin)
        self.session_affinity_rebalance = normalize_session_affinity_rebalance_config(self.session_affinity_rebalance)

    def type_for_role(self, role: object | None = None) -> SchedulerType:
        """Return the scheduling policy for a PD role.

        Prefill / encode / union use ``prefill_scheduler_type``. Decode uses
        ``decode_scheduler_type``.
        """
        role_value = getattr(role, "value", role)
        if role_value == "decode":
            return self.decode_scheduler_type
        return self.prefill_scheduler_type

    def uses_kv_cache_affinity(self) -> bool:
        """Prefill / encode / union affinity only; decode never takes the KVA path."""
        return self.prefill_scheduler_type == SchedulerType.KV_CACHE_AFFINITY

    def uses_dynamic_bucket(self) -> bool:
        """Return whether either scheduling plane uses dynamic buckets."""
        return SchedulerType.DYNAMIC_BUCKET in (self.prefill_scheduler_type, self.decode_scheduler_type)

    @property
    def scheduler_type(self) -> SchedulerType:
        """Deprecated alias of ``prefill_scheduler_type`` for in-process callers."""
        return self.prefill_scheduler_type

    @scheduler_type.setter
    def scheduler_type(self, value: SchedulerType | str) -> None:
        if isinstance(value, str):
            parsed = SchedulerType.from_string(value)
            if parsed is None:
                return
            value = parsed
        self.prefill_scheduler_type = value
        self.decode_scheduler_type = value


@dataclass
class CapacityPlanningConfig:
    """HPA capacity planning (demand-driven autoscaling) tunables.

    Field names map one-to-one onto the CapacityPlanner's PlannerConfig,
    plus the PD-ratio suggestion smoothing/clamping parameters.
    """

    # Target per-instance utilization the replica derivation aims for.
    target_utilization: float = 0.8
    # Target KV cache utilization for the decode KV constraint.
    kv_target_utilization: float = 0.9
    # EMA coefficient for demand / capacity / wait-time smoothing.
    # Samples are already 3s-window aggregate means, so heavy smoothing is
    # unnecessary: 0.85 converges within 3 collection cycles; transient spikes
    # are absorbed by the downstream HPA stabilization window.
    ema_alpha: float = 0.85
    # Slow decay applied to the decode capacity peak per interval.
    capacity_decay: float = 0.005
    # Capacity priors (tokens/s per instance). 0 means "no prior": the
    # estimate is uncalibrated until the first valid online sample.
    prefill_tps_capacity_prior: float = 0.0
    decode_tps_capacity_prior: float = 0.0
    # Sliding-window length (in planning cycles) for the decode capacity decay
    # floor: the estimate never decays below max(prior, window sample peak).
    capacity_window_cycles: int = 200
    # --- PD ratio suggestion tunables ---
    pd_ratio_smooth_alpha: float = 0.3  # EMA coefficient; lower = smoother
    pd_ratio_min: float = 0.05  # clamp bounds for motor:pd_ratio_suggested
    pd_ratio_max: float = 20.0


@dataclass
class PrometheusMetricsConfig:
    """Prometheus metrics configuration class"""

    reuse_time: int = 3
    # --- KV store metrics (auto-populated from kv_cache_store_config) ---
    enable_kv_store_metrics: bool = False
    kv_store_metrics_endpoint: str = ""
    kv_store_backend: str = ""  # e.g. "memcache", "mooncake"
    kv_store_service: str = ""  # default falls back to $KVS_MASTER_SERVICE
    kv_store_metrics_port: int = 0  # 0 → auto: 50088 (mooncake) / 50090 (default)
    # --- HPA capacity planning (planner + PD ratio suggestion) ---
    capacity_planning: CapacityPlanningConfig = field(default_factory=CapacityPlanningConfig)


@dataclass
class ProfilingConfig:
    """Coordinator-unified profiling trigger (vLLM-Ascend PyTorch Profiler).

    The Coordinator exposes ``POST /profiling/start`` and ``POST /profiling/stop``
    on the Observability port. Requests run serially with up to eight engine calls per request.
    ``enable=False`` keeps the profiling API closed (HTTP 404).
    """

    enable: bool = False
    request_timeout_seconds: float = 10.0
    max_targets: int = 1024


@dataclass
class RescheduleConfig:
    # Cache token IDs so a streaming request can be rescheduled after a transient transport failure.
    # Engine-side recompute is independent of this switch.
    enable: bool = False


@dataclass
class ExceptionConfig:
    """Exception handling configuration class"""

    reschedule_config: RescheduleConfig = field(default_factory=RescheduleConfig)

    max_retry: int = 5
    transport_max_retry: int | None = None
    retry_delay: float = 0.2
    first_token_timeout: int = 600  # 10 minutes
    decode_first_token_timeout: int = 480  # 8 minutes
    infer_timeout: int = 3600  # 60 minutes
    connect_timeout: float = 5.0  # TCP connect phase only; set 0 to inherit the request timeout
    upstream_error_body_max_bytes: int = 64 * 1024

    @property
    def transport_retry_limit(self) -> int:
        return self.transport_max_retry if self.transport_max_retry is not None else self.max_retry

    @property
    def reschedule_enabled(self) -> bool:
        return self.reschedule_config.enable

    @reschedule_enabled.setter
    def reschedule_enabled(self, value: bool) -> None:
        self.reschedule_config.enable = value


@dataclass
class PrecisionDetectionConfig:
    """Precision detection configuration for online token/logprob sampling per PD instance group.

    For each Decode instance, at most one request injects token_ids and
    logprobs within interval_seconds. Detection results remain attributed to
    the final P+D instance group.
    When precision_check_enabled=False, no sampling or request modification
    occurs — zero performance overhead.
    """

    interval_seconds: float = 30.0  # Minimum injection interval per Decode instance (seconds)
    logprobs_count: int = 1  # Number of top_logprobs (chat) / logprobs (completion) injected during sampling
    # Also determines the detection types enabled for msprobe:
    # 1 → repetition; >=3 → +garbled; >=5 → +rare characters (requires multiple keys)
    precision_check_enabled: bool = False  # Master switch: enables sampling + precision detection/probe/alarm
    precision_issue_threshold: int = 10  # Consecutive precision anomaly count before triggering probe and alarm
    precision_clear_threshold: int = 10  # Consecutive valid normal samples before clearing an active alarm
    probe_max_attempts: int = 3  # Number of probe attempts
    probe_timeout_seconds: float = (
        600.0  # Single probe request timeout (seconds); no extra interval between consecutive probes
    )


@dataclass
class CircuitConfig:
    """Coordinator instance circuit-breaker (self-fusing) configuration.

    Applied when the circuit breaker manager is constructed at Coordinator
    startup; changing these requires a Coordinator restart.
    """

    enable: bool = True  # Master switch; False disarms counting/tripping entirely
    failure_threshold: int = 3  # Consecutive failures before the circuit trips
    probe_interval_s: float = 30.0  # Fixed interval (seconds) for active and recovery probes
    probe_timeout_s: float = 20.0  # Engine generation deadline for both probe types


@dataclass
class TimeoutConfig:
    request_timeout: int = 30
    connection_timeout: int = 10
    read_timeout: int = 15
    write_timeout: int = 15
    keep_alive_timeout: int = 60
    engine_client_keepalive_expiry: float = 3.0


@dataclass
class CountTokensConfig:
    """Limits for native tokenizer requests in one inference worker."""

    timeout_seconds: float = 30.0
    max_inflight: int = 32


@dataclass
class APIKeyConfig:
    enable_api_key: bool = False
    valid_keys: set[str] = field(default_factory=set)
    header_name: str = "Authorization"
    key_prefix: str = "Bearer "
    skip_paths: set[str] = field(default_factory=_default_skip_paths)
    encryption_algorithm: str = "PBKDF2_SHA256"  # Encryption algorithm to use

    def __post_init__(self):
        """Initialize encryption algorithm after dataclass creation"""
        self._setup_encryption()

    def _setup_encryption(self):
        """Setup the encryption algorithm based on configuration"""

        try:
            set_default_key_encryption_by_name(self.encryption_algorithm)
            logger.info("Using encryption algorithm: %s", self.encryption_algorithm)
        except ValueError as e:
            logger.error("Invalid encryption algorithm: %s", e)
            raise ValueError(f"Invalid encryption algorithm '{self.encryption_algorithm}': {e}") from e


@dataclass
class MgmtAPIKeyConfig:
    """Shared-secret authentication for privileged management APIs."""

    enable_api_key: bool = False
    api_key_file: str = ""

    def load_api_key(self) -> str:
        """Read the management API key without exposing it in JSON configuration."""
        try:
            api_key = Path(self.api_key_file).read_text(encoding=FILE_ENCODING).strip()
        except OSError as e:
            raise ValueError(f"Failed to read management API key file '{self.api_key_file}': {e}") from e
        if not api_key:
            raise ValueError("Management API key file cannot be empty")
        if "\n" in api_key or "\r" in api_key:
            raise ValueError("Management API key file must contain exactly one line")
        return api_key


@dataclass
class InferenceWorkersConfig:
    num_workers: int = 4  # Number of inference API worker processes; >1 = multiprocess
    # Base port for per-worker metaserver; 0=disabled. Worker i listens on base+i.
    worker_metaserver_base_port: int = 12000
    normalize_http_errors: bool = True  # Read when the inference worker starts.


@dataclass
class SchedulerProcessConfig:
    """Scheduler process configuration (default only; not user-configurable in first version)."""

    ipc_dir: str = ""  # Base dir for IPC sockets; empty => system temp directory.
    timeout: float = 5.0  # Client request timeout (seconds)
    reconnect_interval: float = 5.0  # Client reconnect interval (seconds)

    def _resolved_ipc_base(self) -> str:
        return (self.ipc_dir or tempfile.gettempdir()).rstrip("/")

    @property
    def frontend_address(self) -> str:
        """IPC address for ROUTER (API Server <-> Scheduler). Derived from ipc_dir."""
        return f"ipc://{self._resolved_ipc_base()}/scheduler_frontend"

    @property
    def instance_pub_address(self) -> str:
        """IPC address for instance-change PUB. Derived from ipc_dir."""
        return f"ipc://{self._resolved_ipc_base()}/scheduler_instance_pub"


# First version: single default instance used by all scheduler process / client code.
DEFAULT_SCHEDULER_PROCESS_CONFIG = SchedulerProcessConfig()


@dataclass
class AgentStatusConfig:
    """Agent session lifecycle state machine configuration.

    Normalized requests carry lifecycle state in-band via request-body
    ``agent_hint.session.state``. ``enabled`` gates the per-session state machine when
    ``kvc_lifecycle_config`` is off; no public status endpoint is exposed.
    The flag is read at process start. ``session_ttl_s`` / ``max_sessions``
    hot-reload via the coordinator config watcher.
    """

    enabled: bool = False
    session_ttl_s: int = 3600
    max_sessions: int = 65536
    # When True, one process (Obs) owns the session state machine and KVC
    # lifecycle; inference workers forward every in-band state transition to it.
    # Required for correctness with SO_REUSEPORT multi-worker inference: a
    # per-worker state machine cannot see a transition delivered to another
    # worker. Default False keeps the historical per-worker path.
    central_lifecycle: bool = False


@dataclass
class KvcLifecycleConfig:
    """Agent-hint KV-cache lifecycle (KVC) management.

    Default off, so baseline behaviour is unchanged. ``enabled`` gates the
    lifecycle state machine and local residency ledger. Explicit engine edits
    travel in the inference request; the fallback dispatcher only handles
    resume prefetch and finalize evict when they were not carried in-band.
    """

    enabled: bool = False
    manage_timeout_s: float = 5.0
    queue_size: int = 1024
    # Pull an offloaded session back on the next in-band ``resume``.
    prefetch_enabled: bool = True
    # Shared-memory region used to export KVC counters to the Obs process.
    # Empty disables export; the name must match in every coordinator process.
    metrics_shm_name: str = "motor_kvc_metrics"


@dataclass
class StrictPriorityConfig:
    """Agent Hint `strict_priority` trust bootstrap (WP-E2).

    ``enabled`` gates every strict_priority consumption path (default off —
    zero behavior change). ``tokens`` lists the control-plane credentials
    accepted in the ``X-Strict-Priority-Token`` header; a request whose token
    does not match has its strict_priority stripped at the entry (anti-forgery:
    consuming an untrusted claim would equal trusting arbitrary clients).
    """

    enabled: bool = False
    tokens: list[str] = field(default_factory=list)


@dataclass
class RateLimitConfig:
    """Rate limiting configuration class"""

    enable_rate_limit: bool = False
    provider: str = "simple"

    max_requests: int = 1000
    window_size: int = 60
    scope: str = "global"
    skip_paths: list[str] = field(default_factory=default_rate_limit_skip_paths)
    error_message: str = "too many requests, please try again later"
    error_status_code: int = 429
    # Maximum request body size, in MB (1 MB = 1024*1024 bytes), supports decimal values (e.g., 0.5 means 0.5 MB); <= 0 means no limit.
    max_request_body_size: float = 0
    # Fraction of the token-bucket capacity reserved for high-priority requests
    # (Agent Hint `priority` >= scheduler_config.priority_admission_level). Normal
    # requests stop consuming at the reserve floor; high-priority requests may dip
    # into it. 0 disables the reserve (default, plain global bucket).
    priority_reserve_ratio: float = 0.0

    olc_config_path: str = ""


@dataclass
class ApiConfig:
    """API configuration class"""

    # coordinator API configuration
    coordinator_api_host: str = field(default_factory=lambda: Env.pod_ip or "127.0.0.1")
    coordinator_api_dns: str = field(default_factory=lambda: Env.coordinator_service or "127.0.0.1")
    coordinator_api_infer_dns: str = field(
        default_factory=lambda: Env.coordinator_infer_service or Env.coordinator_service or "127.0.0.1"
    )
    coordinator_api_obs_dns: str = field(
        default_factory=lambda: Env.coordinator_obs_service or Env.coordinator_service or "127.0.0.1"
    )
    coordinator_api_infer_port: int = 1025
    coordinator_api_mgmt_port: int = 1026
    coordinator_obs_port: int = 1027


@dataclass
class DualActiveConfig:
    """Coordinator peer workload synchronization settings for dual-active mode."""

    enable_dual_active: bool = False
    peer_service: str = field(default_factory=lambda: os.getenv("COORDINATOR_PEER_SERVICE", ""))
    cluster_id: str = field(default_factory=lambda: os.getenv("INFER_SERVICE_NAME", ""))
    pod_ip: str = field(default_factory=lambda: os.getenv("POD_IP", ""))
    pod_uid: str = field(default_factory=lambda: os.getenv("POD_UID", ""))
    peer_port: int = 1030
    peer_discovery_interval_seconds: float = 5.0
    full_sync_interval_ms: int = 500  # Full snapshots for startup and gap repair.
    enable_incremental_sync: bool = True
    enable_staggered_scheduling: bool = True
    stagger_score_tolerance: float = 8.0
    sync_window_ms: int = 10
    sync_change_threshold: int = 8
    quiet_window_ms: int = 40

    def validate_sync_window(self) -> list[str]:
        """Validate notification counts and deadlines measured from the first change."""
        errors = []
        for name in ("sync_window_ms", "sync_change_threshold", "quiet_window_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                errors.append(f"dual_active_config.{name} must be a positive integer")
        if not errors and self.quiet_window_ms < self.sync_window_ms:
            errors.append("dual_active_config.quiet_window_ms must be >= sync_window_ms")
        return errors


@dataclass
class DeployConfig:
    """Deploy configuration class"""

    p_instances_num: int = 1
    d_instances_num: int = 1
    hybrid_instances_num: int | None = None
    single_hybrid_instance_pod_num: int | None = None
    hybrid_pod_npu_num: int | None = None


@dataclass
class TracerConfig:
    """Tracer configuration class"""

    endpoint: str = ""
    root_sampling_rate: float = 1.0
    remote_parent_sampled: float = 1.0
    remote_parent_not_sampled: float = 1.0
    local_parent_sampled: float = 1.0
    local_parent_not_sampled: float = 1.0


@dataclass
class PrefillKvEventConfig:
    """
    Prefill kv event configuration class
    If the value of conductor_service is empty, the kv conductor is disabled.
    """

    conductor_service: str = field(default_factory=lambda: Env.conductor_service or "")
    http_server_port: int = 13333
    block_size: int = 128
    """Must match main-attention KV event ``block_size`` (hybrid KV ≠
    engine ``--block-size``; e.g. DeepSeek-V4 MLA = 128). Default 128."""
    endpoint: str = ""
    replay_endpoint: str = ""
    engine_type: str = "vLLM"
    model_path: str = ""
    re_register_interval_sec: int = 0


@dataclass
class RenderEndpointConfig:
    """vLLM Render sidecar endpoint."""

    host: str = "127.0.0.1"
    port: int = 8100


@dataclass
class RenderConfig:
    """Coordinator frontend tokenization through a vLLM Render sidecar."""

    enable: bool = False
    backend: str = "rust"
    enable_token_only_decode: bool = False
    endpoint: RenderEndpointConfig = field(default_factory=RenderEndpointConfig)
    timeout_ms: int = 5000
    image_name: str = ""
    launch_args: dict[str, Any] = field(default_factory=dict)


IMAGE_OBFUSCATION_GEOMETRY_FIELDS = (
    "patch_size",
    "merge_size",
    "temporal_patch_size",
    "longest_edge",
    "shortest_edge",
)


@dataclass
class ImageObfuscationConfig:
    """Vision data permutation matching the data-obfuscated multimodal weights.

    Geometry mirrors the model's image processor, so every field may be left at ``0``: an unset
    field is read from the served model directory (``preprocessor_config.json``) at startup, and an
    explicitly configured value always wins. ``model_path`` optionally pins that directory when it
    cannot be taken from the engine sections (e.g. standalone deployment). See the data-obfuscation
    feature guide.
    """

    enable: bool = False
    model_path: str = ""
    patch_size: int = 0
    merge_size: int = 0
    longest_edge: int = 0
    shortest_edge: int = 0
    temporal_patch_size: int = 0


@dataclass
class TokenObfuscationConfig:
    """Data-obfuscation settings matching the data-obfuscated weights.

    ``vocab_size`` / ``token_white_list`` / ``seed_content`` drive prompt token permutation; the
    nested ``image_config`` shares the same data seed for multimodal (vision tensor) permutation.
    All of them are model-specific (they must match the offline weight obfuscation) and the code
    ships no built-in default: unset values are ``0`` / ``[]`` / ``""``. ``vocab_size`` is read from
    the served model directory when unset; ``token_white_list`` and ``seed_content`` always have to
    be configured. ``model_path`` optionally pins that directory when it cannot be taken from the
    engine sections. See the data-obfuscation feature guide.
    """

    enable: bool = False
    model_path: str = ""
    vocab_size: int = 0
    token_white_list: list[int] = field(default_factory=list)
    seed_content: str = ""
    image_config: ImageObfuscationConfig = field(default_factory=ImageObfuscationConfig)


@dataclass
class EpdConfig:
    """Opt-in EC metadata routing. Strict mode rejects failed encodes."""

    enabled: bool = False
    strict: bool = False
    # Explicit EC address for one consumer, or derive it from the selected DP rank.
    consumer_zmq: str = ""
    consumer_ec_ip: str = ""
    consumer_ec_port: int = 19019
    # EC port for DP rank r is consumer_ec_port + r * p_tp_size.
    p_dp_size: int = 0
    p_tp_size: int = 0
    max_images: int = 8
    encode_timeout_s: int = 30
    meta_codec: str = "json"


@dataclass
class CoordinatorConfig:
    """Coordinator configuration class with validation, reload and error handling support"""

    # Tokenize the prompt once and clamp the client output budget before routing.
    # Applies uniformly to every scheduler type.
    context_budget_mode: str = CONTEXT_BUDGET_OFF

    logging_config: LoggingConfig = field(default_factory=LoggingConfig)
    prometheus_metrics_config: PrometheusMetricsConfig = field(default_factory=PrometheusMetricsConfig)
    profiling_config: ProfilingConfig = field(default_factory=ProfilingConfig)
    exception_config: ExceptionConfig = field(default_factory=ExceptionConfig)
    scheduler_config: SchedulerConfig = field(default_factory=SchedulerConfig)
    inference_workers_config: InferenceWorkersConfig = field(default_factory=InferenceWorkersConfig)
    infer_tls_config: TLSConfig = field(default_factory=TLSConfig)
    mgmt_tls_config: TLSConfig = field(default_factory=TLSConfig)
    etcd_tls_config: TLSConfig = field(default_factory=TLSConfig)
    timeout_config: TimeoutConfig = field(default_factory=TimeoutConfig)
    count_tokens_config: CountTokensConfig = field(default_factory=CountTokensConfig, kw_only=True)
    api_key_config: APIKeyConfig = field(default_factory=APIKeyConfig)
    mgmt_api_key_config: MgmtAPIKeyConfig = field(default_factory=MgmtAPIKeyConfig)
    rate_limit_config: RateLimitConfig = field(default_factory=RateLimitConfig)
    agent_status_config: AgentStatusConfig = field(default_factory=AgentStatusConfig)
    kvc_lifecycle_config: KvcLifecycleConfig = field(default_factory=KvcLifecycleConfig)
    strict_priority_config: StrictPriorityConfig = field(default_factory=StrictPriorityConfig)
    standby_config: StandbyConfig = field(default_factory=StandbyConfig)
    dual_active_config: DualActiveConfig = field(default_factory=DualActiveConfig, kw_only=True)

    etcd_config: EtcdConfig = field(default_factory=EtcdConfig)
    aigw_model: dict[str, Any] | None = None
    api_config: ApiConfig = field(default_factory=ApiConfig)
    deploy_config: DeployConfig = field(default_factory=DeployConfig)
    tracer_config: TracerConfig = field(default_factory=TracerConfig)
    render_config: RenderConfig = field(default_factory=RenderConfig)
    token_obfuscation_config: TokenObfuscationConfig = field(default_factory=TokenObfuscationConfig)
    prefill_kv_event_config: PrefillKvEventConfig = field(default_factory=PrefillKvEventConfig)
    precision_detection_config: PrecisionDetectionConfig = field(default_factory=PrecisionDetectionConfig)
    circuit_config: CircuitConfig = field(default_factory=CircuitConfig)
    port_allocator_config: PortAllocatorConfig = field(default_factory=PortAllocatorConfig)
    epd_config: EpdConfig = field(default_factory=EpdConfig)

    # internal fields
    config_path: str | None = field(default=None, init=False)
    last_modified: float | None = field(default=None, init=False)
    engine_model_paths: list[str] = field(default_factory=list, init=False)
    vllm_model_names: dict[str, list[str]] = field(default_factory=dict, init=False)
    request_model_map: dict[str, dict[str, str]] = field(default_factory=dict, init=False)
    discover_registered_model: bool = field(default=False, init=False, repr=False)
    runtime_guard_enabled: bool = field(default=False, init=False)
    _errors: list[str] = field(default_factory=list, init=False)
    worker_index: int | None = field(default=None, repr=False)
    worker_metaserver_port: int | None = field(default=None, repr=False)

    def __post_init__(self):
        """Validate configuration after initialization"""
        init_motor_config(self, "coordinator")

    @classmethod
    def from_json(cls, json_path: str = None) -> "CoordinatorConfig":
        """Load configuration from JSON file"""
        json_path, config_path = resolve_config_json_path(json_path)

        cfg = {}
        raw = {}
        user_config_data = None
        try:
            if config_path and config_path.exists():
                with open(config_path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                    if content:  # Only parse if file is not empty
                        raw = json.loads(content)
                        if isinstance(raw, dict) and "motor_coordinator_config" in raw:
                            user_config_data = raw
                            cfg = raw.get("motor_coordinator_config", {})
                        else:
                            cfg = raw
                        cls._normalize_document(cfg, raw)
        except Exception as e:
            log_json_config_load_error(json_path, e)

        return cls._from_document(cfg, raw, user_config_data, config_path)

    @staticmethod
    def _normalize_document(cfg: dict, raw: dict) -> None:
        _update_tls_config([MGMT_TLS_CONFIG, INFER_TLS_CONFIG, ETCD_TLS_CONFIG], cfg, raw)
        _update_instances_num(cfg, raw)
        _redirect_prefill_kv_event_config(cfg, raw)
        _update_prefill_kv_event_config(cfg, raw)
        _merge_kv_store_metrics_config(cfg, raw)
        cfg["engine_model_paths"] = resolve_engine_model_paths(raw)

    @classmethod
    def from_standalone_document(cls, raw: dict, host: str, port: int) -> "CoordinatorConfig":
        """Build one startup snapshot without consulting cluster configuration files."""
        if not isinstance(raw, dict):
            raise ValueError("configuration root must be a JSON object")
        raw = deepcopy(raw)
        wrapped = "motor_coordinator_config" in raw
        cfg = raw["motor_coordinator_config"] if wrapped else raw
        if not isinstance(cfg, dict):
            raise ValueError("motor_coordinator_config must be a JSON object")
        known = {f.name for f in fields(cls) if f.init} | {"aigw"}
        if wrapped and (conflicts := known.intersection(raw)):
            raise ValueError(f"Coordinator fields outside motor_coordinator_config: {sorted(conflicts)}")
        if unknown := cfg.keys() - known:
            raise ValueError(f"unknown Coordinator fields: {sorted(unknown)}")
        for name in ("api_config", "scheduler_config", "render_config"):
            if not isinstance(cfg.setdefault(name, {}), dict):
                raise ValueError(f"{name} must be a JSON object")
        api = cfg["api_config"]
        api.setdefault("coordinator_api_host", host)
        api.setdefault("coordinator_api_infer_port", port)
        scheduler = cfg["scheduler_config"]
        scheduler.setdefault("enable_pd_separation_fallback_to_hybrid", False)
        kv = scheduler.setdefault("kv_conductor_config", {})
        if not isinstance(kv, dict):
            raise ValueError("scheduler_config.kv_conductor_config must be a JSON object")
        kv.setdefault("conductor_service", "")
        if scheduler["enable_pd_separation_fallback_to_hybrid"]:
            for role in ("prefill", "decode"):
                key = f"motor_engine_{role}_config"
                section = raw.get(key)
                if not wrapped or not isinstance(section, dict) or not isinstance(section.get("engine_config"), dict):
                    raise ValueError(f"hybrid fallback requires {key}.engine_config in a wrapped configuration")
        cls._normalize_document(cfg, raw)
        return cls._from_document(cfg, raw, raw if wrapped else None, None, standalone=True)

    @classmethod
    def _from_document(
        cls, cfg: dict, raw: dict, user_config_data: dict | None, config_path: Path | None, *, standalone: bool = False
    ) -> "CoordinatorConfig":
        try:
            if isinstance(raw, dict):
                merge_identity_config(cfg, raw)
            config = cls()
            config.discover_registered_model = standalone
            config.vllm_model_names = resolve_vllm_model_names(raw)
            if isinstance(user_config_data, dict):
                config.runtime_guard_enabled = _decode_runtime_guard_enabled(user_config_data)

            def update_config_from_dict(config_obj, config_dict, special_handlers=None, prefix=""):
                """Update configuration object fields from dictionary, only for existing keys.
                Nested dicts are merged into existing dataclass attributes (e.g. inference_workers_config).
                """
                if standalone and not isinstance(config_dict, dict):
                    raise ValueError(f"{prefix} must be a JSON object")
                hints = get_type_hints(type(config_obj)) if standalone else {}
                for key, value in config_dict.items():
                    path = f"{prefix}.{key}"
                    if special_handlers and key in special_handlers:
                        special_handlers[key](config_obj, key, value)
                    elif hasattr(config_obj, key):
                        existing = getattr(config_obj, key)
                        if is_dataclass(existing) and isinstance(value, dict):
                            update_config_from_dict(existing, value, special_handlers, path)
                        else:
                            if standalone:
                                hint = hints.get(key, type(existing))
                                variants = get_args(hint) if get_origin(hint) in (Union, UnionType) else (hint,)
                                accepted = {get_origin(t) or t for t in variants}
                                if float in accepted:
                                    accepted.add(int)
                                if is_dataclass(existing) or (
                                    accepted <= {str, int, float, bool, dict, list, type(None)}
                                    and type(value) not in accepted
                                ):
                                    raise ValueError(f"{path} must have type {hint}")
                            setattr(config_obj, key, value)

            def set_enum_field(obj, key, value, enum_class):
                """Set enum field value from string"""
                if standalone and (not isinstance(value, str) or enum_class.from_string(value) is None):
                    raise ValueError(f"scheduler_config.{key}: unknown scheduler {value!r}")
                if isinstance(value, str):
                    enum_value = enum_class.from_string(value)
                    if enum_value is not None:
                        setattr(obj, key, enum_value)

            def set_session_affinity_rebalance(obj, key, value):
                if value is None:
                    raise ValueError("session_affinity_rebalance must be an object")
                setattr(obj, key, normalize_session_affinity_rebalance_config(value))

            scheduler_handlers = {
                "prefill_scheduler_type": lambda obj, key, value: set_enum_field(obj, key, value, SchedulerType),
                "decode_scheduler_type": lambda obj, key, value: set_enum_field(obj, key, value, SchedulerType),
                "session_affinity_rebalance": set_session_affinity_rebalance,
            }

            exception_config_data = cfg.get("exception_config", {})

            def set_deprecated_recompute_enabled(obj, _key, value):
                if "reschedule_config" in exception_config_data:
                    logger.warning(
                        "exception_config.recompute_enabled is deprecated and ignored because "
                        "reschedule_config is also configured"
                    )
                    return
                logger.warning(
                    "exception_config.recompute_enabled is deprecated; use reschedule_config. "
                    "Engine-side recompute is not controlled by Coordinator."
                )
                obj.reschedule_config.enable = value

            def ignore_removed_recompute_retry(_obj, _key, _value):
                logger.warning(
                    "exception_config.recompute_max_retry is no longer supported and is ignored; "
                    "Coordinator does not perform engine recompute"
                )

            exception_handlers = {
                "recompute_enabled": set_deprecated_recompute_enabled,
                "recompute_max_retry": ignore_removed_recompute_retry,
            }

            def ignore_removed_pin_ttl(_obj, _key, _value):
                logger.warning(
                    "kvc_lifecycle_config.pin_ttl_s is deprecated and ignored; "
                    "cache_control.type=pin is no longer supported"
                )

            def ignore_removed_idle_offload(_obj, _key, _value):
                logger.warning(
                    "kvc_lifecycle_config.idle_offload_s is deprecated and ignored; "
                    "KVC lifecycle actions are driven only by in-band session state"
                )

            def ignore_removed_idle_evict(_obj, _key, _value):
                logger.warning(
                    "kvc_lifecycle_config.idle_evict_s is deprecated and ignored; "
                    "KVC lifecycle actions are driven only by in-band session state"
                )

            def ignore_removed_offload_high_water(_obj, _key, _value):
                logger.warning(
                    "kvc_lifecycle_config.offload_kv_usage_high_water is deprecated and ignored; "
                    "KVC lifecycle actions are driven only by in-band session state"
                )

            def ignore_removed_agent_status_require_infer_auth(_obj, _key, _value):
                logger.warning(
                    "agent_status_config.require_infer_auth is deprecated and ignored; "
                    "the public /agent-status endpoint has been removed"
                )

            def ignore_removed_circuit_timeout(_obj, key, _value):
                logger.warning("circuit_config.%s is deprecated and ignored, use probe_interval_s instead", key)

            circuit_handlers = dict.fromkeys(("base_timeout_s", "max_timeout_s"), ignore_removed_circuit_timeout)
            agent_status_handlers = {
                "require_infer_auth": ignore_removed_agent_status_require_infer_auth,
            }
            kvc_lifecycle_handlers = {
                "pin_ttl_s": ignore_removed_pin_ttl,
                "idle_offload_s": ignore_removed_idle_offload,
                "idle_evict_s": ignore_removed_idle_evict,
                "offload_kv_usage_high_water": ignore_removed_offload_high_water,
            }

            # Build AIGW model metadata from engine configs.
            # This runs whenever engine sections are present, regardless of
            # whether the user wrote an "aigw" key in motor_coordinator_config.
            if user_config_data:
                try:
                    _build_aigw_model_metadata(cfg, user_config_data)
                except KeyError as e:
                    logger.warning("Failed to build aigw model metadata: %s", e)

            # Update configuration sections if they exist in JSON
            config_mappings = [
                ("logging_config", config.logging_config, None),
                ("prometheus_metrics_config", config.prometheus_metrics_config, None),
                ("profiling_config", config.profiling_config, None),
                ("exception_config", config.exception_config, exception_handlers),
                ("scheduler_config", config.scheduler_config, scheduler_handlers),
                ("inference_workers_config", config.inference_workers_config, None),
                ("timeout_config", config.timeout_config, None),
                ("count_tokens_config", config.count_tokens_config, None),
                ("api_key_config", config.api_key_config, None),
                ("mgmt_api_key_config", config.mgmt_api_key_config, None),
                ("rate_limit_config", config.rate_limit_config, None),
                ("agent_status_config", config.agent_status_config, agent_status_handlers),
                ("kvc_lifecycle_config", config.kvc_lifecycle_config, kvc_lifecycle_handlers),
                ("strict_priority_config", config.strict_priority_config, None),
                ("standby_config", config.standby_config, None),
                ("dual_active_config", config.dual_active_config, None),
                ("infer_tls_config", config.infer_tls_config, None),
                ("mgmt_tls_config", config.mgmt_tls_config, None),
                ("etcd_tls_config", config.etcd_tls_config, None),
                ("api_config", config.api_config, None),
                ("deploy_config", config.deploy_config, None),
                ("tracer_config", config.tracer_config, None),
                ("render_config", config.render_config, None),
                ("token_obfuscation_config", config.token_obfuscation_config, None),
                ("prefill_kv_event_config", config.prefill_kv_event_config, None),
                ("precision_detection_config", config.precision_detection_config, None),
                ("circuit_config", config.circuit_config, circuit_handlers),
                ("port_allocator_config", config.port_allocator_config, None),
                ("epd_config", config.epd_config, None),
            ]

            if "scheduler_config" in cfg and isinstance(cfg["scheduler_config"], dict):
                _migrate_legacy_scheduler_type(cfg["scheduler_config"])
                _migrate_legacy_kv_affinity_flat_keys(cfg["scheduler_config"])
                _migrate_legacy_dynamic_bucket_keys(cfg["scheduler_config"])

            for section_name, config_obj, special_handlers in config_mappings:
                if section_name in cfg:
                    update_config_from_dict(config_obj, cfg[section_name], special_handlers, section_name)

            config._apply_pd_fallback_guard(raw)

            render_config_data = cfg.get("render_config")
            render_enable_is_explicit = isinstance(render_config_data, dict) and "enable" in render_config_data
            if not render_enable_is_explicit:
                config.render_config.enable = resolve_render_enabled(user_config_data or cfg)

            if "etcd_config" in cfg:
                config.etcd_config = EtcdConfig.from_dict(cfg["etcd_config"])

            if CONTEXT_BUDGET_MODE in cfg:
                config.context_budget_mode = cfg[CONTEXT_BUDGET_MODE]

            if "precision_detection_config" not in cfg and "token_sampling_config" in cfg:
                logger.warning(
                    "token_sampling_config is deprecated; use precision_detection_config for precision detection."
                )
                update_config_from_dict(config.precision_detection_config, cfg["token_sampling_config"])

            if "aigw" in cfg:
                if standalone and not isinstance(cfg["aigw"], dict):
                    raise ValueError("aigw must be a JSON object")
                config.aigw_model = dict(cfg["aigw"])

            config.engine_model_paths = list(cfg.get("engine_model_paths", []))
            if config.scheduler_config.kv_conductor_config.identity_mode == "v1":
                config.request_model_map = resolve_request_model_map(raw)

            apply_config_path_metadata(config, config_path)

            # Auto-enable etcd persistence when master/standby is enabled
            apply_standby_persistence_rule(config)

            # Re-validate configuration after applying values from JSON
            config.validate_config()

            if standalone:
                return config
            finalize_json_config_load(
                config_path,
                no_path_message="No configuration file specified, using default configuration",
            )

            return config

        except Exception as e:
            logger.error("Failed to create configuration instance: %s", e)
            raise

    def _apply_pd_fallback_guard(self, raw: dict[str, Any]) -> None:
        """Disable PD degradation when an engine cannot safely run both stages."""
        if not self.scheduler_config.enable_pd_separation_fallback_to_hybrid:
            return
        conflicts = []
        for role in ("prefill", "decode"):
            section = raw.get(f"motor_engine_{role}_config")
            if not isinstance(section, dict):
                continue
            resolver = ConfigResolver(section)
            pp_size = resolver.get_parallel_config().get("pp_size", 1)
            if int(pp_size) > 1:
                conflicts.append(f"{role} pp_size={pp_size}")
            if role != "decode":
                continue
            additional = resolver.engine_config.get("additional_config") or {}
            if isinstance(additional, str):
                additional = normalize_keys(json.loads(additional))
            if not isinstance(additional, dict):
                continue
            scheduler = additional.get("scheduler_config", {})
            sources = [additional, scheduler] if isinstance(scheduler, dict) else [additional]
            if any(
                str(source.get("recompute_scheduler_enable", False)).strip().lower() == "true" for source in sources
            ):
                conflicts.append("decode recompute_scheduler_enable=true")
        if conflicts:
            self.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
            logger.warning(
                "Automatically disabled scheduler_config.enable_pd_separation_fallback_to_hybrid: "
                "incompatible engine features (%s). PD separation without a usable P/D pair will return 503.",
                ", ".join(conflicts),
            )

    def _obfuscation_model_path_issue(self, explicit_model_path: str) -> str:
        """Describe why model-side obfuscation params cannot be auto-resolved ('' when they can).

        Model-side parameters (``vocab_size``, vision geometry) are read from the served weights
        directory. An explicitly configured ``model_path`` always works; otherwise the directory
        declared by the engine sections is used, and it must be unambiguous.
        """
        if isinstance(explicit_model_path, str) and explicit_model_path.strip():
            return ""
        if not self.engine_model_paths:
            return "no model directory is configured (set model_path, or ensure engine_config.model is set)"
        if len(self.engine_model_paths) > 1:
            return (
                "model_path is required because multiple model directories are served: "
                f"{', '.join(self.engine_model_paths)}"
            )
        return ""

    @property
    def dual_active_enabled(self) -> bool:
        return self.dual_active_config.enable_dual_active is True and not self.standby_config.enable_master_standby

    def validate_config(self) -> None:
        """Validate the validity of configuration values"""
        self.etcd_config.validate_hosts(self.etcd_tls_config.enable_tls)
        self._errors = []

        # Validate logging configuration
        if error := validate_log_level(self.logging_config.log_level):
            self._errors.append(error)

        self._validate_positive_number(self.logging_config.log_max_line_length, "log_max_line_length")

        timeout = self.count_tokens_config.timeout_seconds
        self._validate_positive_number(timeout, "count_tokens_config.timeout_seconds")
        if isinstance(timeout, float) and timeout == -math.inf:
            # Negative infinity has historically produced both the range and finite-value errors.
            self._errors.append("count_tokens_config.timeout_seconds must be finite")
        max_inflight = self.count_tokens_config.max_inflight
        if isinstance(max_inflight, bool) or not isinstance(max_inflight, int) or max_inflight <= 0:
            self._errors.append("count_tokens_config.max_inflight must be a positive integer")

        # Validate timeout configuration
        self._validate_positive_number(self.timeout_config.request_timeout, "request_timeout")
        self._validate_positive_number(self.timeout_config.connection_timeout, "connection_timeout")
        self._validate_positive_number(self.timeout_config.read_timeout, "read_timeout")
        self._validate_positive_number(self.timeout_config.write_timeout, "write_timeout")
        self._validate_positive_number(self.timeout_config.keep_alive_timeout, "keep_alive_timeout")
        self._validate_positive_number(
            self.timeout_config.engine_client_keepalive_expiry,
            "engine_client_keepalive_expiry",
        )

        allowed_scheduler_types = ", ".join(item.value for item in SchedulerType)
        try:
            self.scheduler_config.policy_plugin = normalize_policy_plugins(self.scheduler_config.policy_plugin)
        except (TypeError, ValueError) as exc:
            self._errors.append(str(exc))
        try:
            self.scheduler_config.session_affinity_rebalance = normalize_session_affinity_rebalance_config(
                self.scheduler_config.session_affinity_rebalance
            )
        except (TypeError, ValueError) as exc:
            self._errors.append(str(exc))
        if not isinstance(self.scheduler_config.prefill_scheduler_type, SchedulerType):
            self._errors.append(f"prefill_scheduler_type must be one of: {allowed_scheduler_types}")
        if not isinstance(self.scheduler_config.decode_scheduler_type, SchedulerType):
            self._errors.append(f"decode_scheduler_type must be one of: {allowed_scheduler_types}")
        self._validate_dynamic_bucket_config()
        if self.scheduler_config.decode_scheduler_type == SchedulerType.KV_CACHE_AFFINITY:
            logger.warning(
                "decode_scheduler_type=kv_cache_affinity is ignored for decode instance selection; "
                "decode still uses load_balance"
            )

        # Validate exception configuration
        self._validate_positive_number(self.exception_config.max_retry, "max_retry", allow_zero=True)
        if self.exception_config.transport_max_retry is not None:
            self._validate_positive_number(
                self.exception_config.transport_max_retry,
                "transport_max_retry",
                allow_zero=True,
            )
        self._validate_positive_number(self.exception_config.retry_delay, "retry_delay")
        self._validate_positive_number(self.exception_config.first_token_timeout, "first_token_timeout")
        self._validate_positive_number(
            self.exception_config.decode_first_token_timeout,
            "decode_first_token_timeout",
        )
        self._validate_positive_number(self.exception_config.infer_timeout, "infer_timeout")
        self._validate_positive_number(self.exception_config.connect_timeout, "connect_timeout", allow_zero=True)
        self._validate_positive_number(
            self.exception_config.upstream_error_body_max_bytes,
            "upstream_error_body_max_bytes",
            allow_zero=True,
        )

        # Validate tracer_config configuration
        self._validate_positive_number(self.tracer_config.root_sampling_rate, "root_sampling_rate")
        self._validate_positive_number(self.tracer_config.remote_parent_sampled, "remote_parent_sampled")
        # 0 means the child span is never recorded when its parent was not sampled.
        self._validate_positive_number(
            self.tracer_config.remote_parent_not_sampled, "remote_parent_not_sampled", allow_zero=True
        )
        self._validate_positive_number(self.tracer_config.local_parent_sampled, "local_parent_sampled")
        self._validate_positive_number(
            self.tracer_config.local_parent_not_sampled, "local_parent_not_sampled", allow_zero=True
        )

        # Validate HTTP configuration
        self._validate_port_range(self.api_config.coordinator_api_infer_port, "coordinator_api_infer_port")
        self._validate_port_range(self.api_config.coordinator_api_mgmt_port, "coordinator_api_mgmt_port")
        if self.discover_registered_model:
            self._validate_port_range(self.api_config.coordinator_obs_port, "coordinator_obs_port")
        self._validate_positive_number(
            self.inference_workers_config.num_workers,
            "num_workers",
        )
        self._validate_worker_metaserver_ports()

        if not isinstance(self.inference_workers_config.normalize_http_errors, bool):
            self._errors.append("inference_workers_config.normalize_http_errors must be a boolean")

        self._validate_ip_or_hostname(self.render_config.endpoint.host, "render_config.endpoint.host")
        self._validate_port_range(self.render_config.endpoint.port, "render_config.endpoint.port")
        self._validate_positive_number(self.render_config.timeout_ms, "render_config.timeout_ms")
        if not isinstance(self.render_config.enable, bool):
            self._errors.append("render_config.enable must be a bool")
        if self.render_config.backend not in ("rust", "python"):
            self._errors.append("render_config.backend must be 'rust' or 'python'")
        if (
            self.render_config.enable
            and self.render_config.backend == "rust"
            and self.render_config.enable_token_only_decode is True
        ):
            self._errors.append(
                "Rust Render has no Derender; enable_token_only_decode=true requires render_config.backend='python'"
            )
        if not isinstance(self.render_config.enable_token_only_decode, bool):
            self._errors.append("render_config.enable_token_only_decode must be a bool")
        if not isinstance(self.render_config.image_name, str):
            self._errors.append("render_config.image_name must be a string")
        elif self.render_config.image_name and not self.render_config.image_name.strip():
            self._errors.append("render_config.image_name cannot contain only whitespace")
        if not isinstance(self.render_config.launch_args, dict):
            self._errors.append("render_config.launch_args must be an object")

        obfuscation = self.token_obfuscation_config
        if not isinstance(obfuscation.enable, bool):
            self._errors.append("token_obfuscation_config.enable must be a bool")
        if obfuscation.enable and not self.render_config.enable:
            self._errors.append("token_obfuscation_config requires render_config.enable=true")
        if obfuscation.enable and not self.render_config.enable_token_only_decode:
            self._errors.append("token_obfuscation_config requires render_config.enable_token_only_decode=true")
        if not isinstance(obfuscation.vocab_size, int) or isinstance(obfuscation.vocab_size, bool):
            self._errors.append("token_obfuscation_config.vocab_size must be an integer")
        elif obfuscation.vocab_size < 0:
            self._errors.append("token_obfuscation_config.vocab_size must not be negative")
        elif obfuscation.enable and obfuscation.vocab_size == 0:
            # Unset vocab_size is read from the served model directory (config.json).
            reason = self._obfuscation_model_path_issue(obfuscation.model_path)
            if reason:
                self._errors.append(
                    "token_obfuscation_config.vocab_size must be explicitly configured or resolvable from the "
                    f"served model directory: {reason}"
                )
        white_list = obfuscation.token_white_list
        if not isinstance(white_list, list) or any(
            not isinstance(token_id, int) or isinstance(token_id, bool) or token_id < 0 for token_id in white_list
        ):
            self._errors.append("token_obfuscation_config.token_white_list must contain non-negative integer token ids")
        elif obfuscation.enable and not white_list:
            self._errors.append(
                "token_obfuscation_config.token_white_list must be explicitly configured when obfuscation is enabled"
            )
        elif obfuscation.vocab_size > 0 and any(token_id >= obfuscation.vocab_size for token_id in white_list):
            self._errors.append(
                "token_obfuscation_config.token_white_list must contain integer token ids within vocab_size"
            )
        if not isinstance(obfuscation.seed_content, str):
            self._errors.append("token_obfuscation_config.seed_content must be a string")
        elif obfuscation.enable and not obfuscation.seed_content:
            self._errors.append(
                "token_obfuscation_config.seed_content must be explicitly configured when obfuscation is enabled"
            )

        if obfuscation.enable:
            image = obfuscation.image_config
            if not isinstance(image.enable, bool):
                self._errors.append("token_obfuscation_config.image_config.enable must be a bool")
            if image.enable and not self.render_config.enable:
                self._errors.append("token_obfuscation_config.image_config requires render_config.enable=true")
            if image.enable and not self.render_config.enable_token_only_decode:
                self._errors.append(
                    "token_obfuscation_config.image_config requires render_config.enable_token_only_decode=true"
                )
            unset_geometry = []
            for field_name in IMAGE_OBFUSCATION_GEOMETRY_FIELDS:
                value = getattr(image, field_name)
                field_path = f"token_obfuscation_config.image_config.{field_name}"
                if not isinstance(value, int) or isinstance(value, bool):
                    self._errors.append(f"{field_path} must be an integer")
                elif value < 0:
                    self._errors.append(f"{field_path} must not be negative")
                elif value == 0:
                    unset_geometry.append(field_name)
            if image.enable and unset_geometry:
                # Unset fields are read from the served weights directory; without one they must be given.
                reason = self._obfuscation_model_path_issue(image.model_path)
                if reason:
                    self._errors.append(
                        "token_obfuscation_config.image_config requires explicit geometry "
                        f"({', '.join(unset_geometry)}) or a readable served model directory: {reason}"
                    )
            if (
                image.enable
                and image.longest_edge > 0
                and image.shortest_edge > 0
                and image.longest_edge < image.shortest_edge
            ):
                self._errors.append(
                    "token_obfuscation_config.image_config.longest_edge must be greater than or equal to shortest_edge"
                )

        # Validate scheduler score configuration
        self._validate_positive_number(
            self.scheduler_config.endpoint_instance_score_weight,
            "endpoint_instance_score_weight",
            allow_zero=True,
        )
        affinity = self.scheduler_config.kv_affinity
        self._validate_positive_number(
            affinity.load_weight,
            "kv_affinity.load_weight",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.overlap_credit,
            "kv_affinity.overlap_credit",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.prefill_load_scale,
            "kv_affinity.prefill_load_scale",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.load_gate_topn,
            "kv_affinity.load_gate_topn",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.w_npu,
            "kv_affinity.w_npu",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.w_cpu,
            "kv_affinity.w_cpu",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.w_disk,
            "kv_affinity.w_disk",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.w_cpu_remote,
            "kv_affinity.w_cpu_remote",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.w_disk_remote,
            "kv_affinity.w_disk_remote",
            allow_zero=True,
        )
        self._validate_positive_number(
            affinity.hit_rate_threshold,
            "kv_affinity.hit_rate_threshold",
            allow_zero=True,
        )
        if (
            isinstance(affinity.hit_rate_threshold, (int, float))
            and not isinstance(affinity.hit_rate_threshold, bool)
            and affinity.hit_rate_threshold > 1.0
        ):
            self._errors.append(f"kv_affinity.hit_rate_threshold must be in [0, 1], got {affinity.hit_rate_threshold}")
        self._validate_positive_number(
            self.scheduler_config.dp_stats_window,
            "scheduler_config.dp_stats_window",
            allow_zero=True,
        )
        if affinity.mode not in KV_AFFINITY_MODES:
            self._errors.append(f"kv_affinity.mode must be one of {KV_AFFINITY_MODES}, got {affinity.mode!r}")
        if self.context_budget_mode not in CONTEXT_BUDGET_MODES:
            self._errors.append(
                f"context_budget_mode must be one of {CONTEXT_BUDGET_MODES}, got {self.context_budget_mode!r}"
            )
        if self.context_budget_mode == CONTEXT_BUDGET_ON:
            model_path = self.scheduler_config.kv_conductor_config.model_path or getattr(
                self.prefill_kv_event_config, "model_path", ""
            )
            if not model_path:
                self._errors.append("kv_conductor_config.model_path is required when context_budget_mode='on'")
            aigw_model = self.get_aigw_models() or {}
            context_limits = (
                aigw_model.get(AIGW_P_MAX_SEQLEN),
                aigw_model.get(AIGW_D_MAX_SEQLEN),
            )
            if not any(
                isinstance(value, int) and not isinstance(value, bool) and value > 0 for value in context_limits
            ):
                self._errors.append("aigw.p_max_seqlen or aigw.d_max_seqlen is required when context_budget_mode='on'")

        # Validate kv-conductor query wire encoding
        conductor = self.scheduler_config.kv_conductor_config
        if conductor.identity_mode not in ("legacy", "v1"):
            self._errors.append("kv_conductor_config.identity_mode must be legacy or v1")
        valid_query_encodings = ["msgpack", "json"]
        query_encoding = self.scheduler_config.kv_conductor_config.query_encoding
        if query_encoding not in valid_query_encodings:
            self._errors.append(
                f"kv_conductor_config.query_encoding must be one of {valid_query_encodings}, got {query_encoding!r}"
            )

        def _positive_number(value: object) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0

        if not isinstance(conductor.global_hit, bool):
            self._errors.append("kv_conductor_config.global_hit must be a boolean")
        elif not conductor.global_hit and (
            _positive_number(affinity.w_cpu_remote) or _positive_number(affinity.w_disk_remote)
        ):
            self._errors.append(
                "kv_conductor_config.global_hit=false conflicts with a positive kv_affinity.w_cpu_remote/w_disk_remote"
            )

        # Validate host address
        self._validate_ip_or_hostname(self.api_config.coordinator_api_host, "coordinator_api_host")

        # Validate rate limit configuration
        self._validate_positive_number(self.rate_limit_config.max_requests, "max_requests")
        self._validate_positive_number(self.rate_limit_config.window_size, "window_size")
        if self.rate_limit_config.max_request_body_size < 0:
            self._errors.append("max_request_body_size cannot be negative")
        if not 0 <= self.rate_limit_config.priority_reserve_ratio <= 0.9:
            self._errors.append("rate_limit_config.priority_reserve_ratio must be in range [0, 0.9]")

        # Validate soft-priority admission configuration (Agent Hint Phase 3)
        if self.scheduler_config.priority_load_threshold < 0:
            self._errors.append("scheduler_config.priority_load_threshold cannot be negative")
        if self.scheduler_config.priority_admission_level < 0:
            self._errors.append("scheduler_config.priority_admission_level cannot be negative")
        if self.scheduler_config.affinity_load_gate_ratio < 0:
            self._errors.append("scheduler_config.affinity_load_gate_ratio cannot be negative")

        # Validate agent lifecycle state machine limits
        if self.agent_status_config.session_ttl_s <= 0:
            self._errors.append("agent_status_config.session_ttl_s must be positive")
        if self.agent_status_config.max_sessions <= 0:
            self._errors.append("agent_status_config.max_sessions must be positive")
        # KVC lifecycle limits must be positive.
        if self.kvc_lifecycle_config.manage_timeout_s <= 0:
            self._errors.append("kvc_lifecycle_config.manage_timeout_s must be positive")
        if self.kvc_lifecycle_config.queue_size <= 0:
            self._errors.append("kvc_lifecycle_config.queue_size must be positive")
        # WP-E2: a strict channel enabled without credentials is a misconfig
        # (every strict_priority would be stripped at the entry gate).
        if self.strict_priority_config.enabled and not [
            t for t in self.strict_priority_config.tokens if isinstance(t, str) and t.strip()
        ]:
            self._errors.append("strict_priority_config.tokens must contain at least one non-empty token when enabled")

        if not (100 <= self.rate_limit_config.error_status_code <= 599):
            self._errors.append("error_status_code must be in range 100-599")

        if self.rate_limit_config.provider not in ("simple", "olc"):
            self._errors.append(
                f"rate_limit_config.provider must be 'simple' or 'olc', got '{self.rate_limit_config.provider}'"
            )

        if self.rate_limit_config.enable_rate_limit and self.rate_limit_config.provider == "olc":
            if not self.rate_limit_config.olc_config_path:
                self._errors.append("rate_limit_config.olc_config_path is required when provider is 'olc'")
            elif not os.path.isdir(self.rate_limit_config.olc_config_path):
                self._errors.append(
                    f"rate_limit_config.olc_config_path does not exist: {self.rate_limit_config.olc_config_path}"
                )

        # Validate Prometheus metrics configuration
        self._validate_positive_number(self.prometheus_metrics_config.reuse_time, "reuse_time")
        self._validate_capacity_planning()

        # Validate unified profiling configuration
        if not isinstance(self.profiling_config.enable, bool):
            self._errors.append("profiling_config.enable must be a bool")
        self._validate_positive_number(
            self.profiling_config.request_timeout_seconds,
            "profiling_config.request_timeout_seconds",
        )
        max_targets = self.profiling_config.max_targets
        if isinstance(max_targets, bool) or not isinstance(max_targets, int):
            self._errors.append("profiling_config.max_targets must be an integer")
        elif max_targets < 1:
            self._errors.append("profiling_config.max_targets must be greater than 0")

        # Validate standby configuration
        if not isinstance(self.dual_active_config.enable_dual_active, bool):
            self._errors.append("dual_active_config.enable_dual_active must be a bool")
        if self.dual_active_enabled:
            dual = self.dual_active_config
            self._errors.extend(dual.validate_sync_window())
            for field_name in ("enable_incremental_sync", "enable_staggered_scheduling"):
                if not isinstance(getattr(dual, field_name), bool):
                    self._errors.append(f"dual_active_config.{field_name} must be a bool")
            # Controller imports CoordinatorConfig to build its Coordinator API client,
            # but it is not a workload-sync peer and has no Pod peer identity.
            if os.getenv("ROLE", "").strip().lower() != "controller":
                for field_name in ("peer_service", "cluster_id", "pod_ip", "pod_uid"):
                    if not str(getattr(dual, field_name, "")).strip():
                        self._errors.append(f"dual_active_config.{field_name} is required in dual mode")
            self._validate_port_range(dual.peer_port, "dual_active_config.peer_port")
            for field_name in ("coordinator_api_infer_port", "coordinator_api_mgmt_port", "coordinator_obs_port"):
                if dual.peer_port == getattr(self.api_config, field_name):
                    self._errors.append(f"dual_active_config.peer_port conflicts with {field_name}")
            self._validate_positive_number(
                dual.stagger_score_tolerance,
                "dual_active_config.stagger_score_tolerance",
                allow_zero=True,
            )
            if isinstance(dual.stagger_score_tolerance, (int, float)) and not math.isfinite(
                dual.stagger_score_tolerance
            ):
                self._errors.append("dual_active_config.stagger_score_tolerance must be finite")
            # Bound control-plane traffic even if a deployment accidentally uses seconds for milliseconds.
            if not isinstance(dual.full_sync_interval_ms, int) or dual.full_sync_interval_ms < 50:
                self._errors.append("dual_active_config.full_sync_interval_ms must be an integer >= 50")
            discovery = dual.peer_discovery_interval_seconds
            if type(discovery) not in (int, float) or not math.isfinite(discovery) or discovery < 1:
                self._errors.append("dual_active_config.peer_discovery_interval_seconds must be finite and >= 1")
            if self.rate_limit_config.enable_rate_limit and self.rate_limit_config.provider == "simple":
                logger.warning(
                    "Dual-active simple rate limits apply independently on each Coordinator. "
                    "Use an ingress quota if a cluster-wide limit is required."
                )

        self._validate_positive_number(
            self.standby_config.master_standby_check_interval,
            "master_standby_check_interval",
        )
        self._validate_positive_number(self.standby_config.master_lock_ttl, "master_lock_ttl")
        self._validate_positive_number(self.standby_config.master_lock_retry_interval, "master_lock_retry_interval")
        self._validate_positive_number(
            self.standby_config.master_lock_max_failures,
            "master_lock_max_failures",
            allow_zero=True,
        )

        # Validate master lock key path
        self._validate_endpoint_path(self.standby_config.master_lock_key, "master_lock_key")

        # Validate ETCD configuration
        self._validate_port_range(self.etcd_config.etcd_port, "etcd_port")
        self._validate_positive_number(self.etcd_config.etcd_timeout, "etcd_timeout")

        # Validate precision_detection_config (fields always validated for positive values)
        self._validate_positive_number(
            self.precision_detection_config.interval_seconds, "precision_detection_config.interval_seconds"
        )
        self._validate_positive_number(
            self.precision_detection_config.logprobs_count, "precision_detection_config.logprobs_count"
        )
        self._validate_positive_number(
            self.precision_detection_config.precision_issue_threshold,
            "precision_detection_config.precision_issue_threshold",
        )
        self._validate_positive_number(
            self.precision_detection_config.precision_clear_threshold,
            "precision_detection_config.precision_clear_threshold",
        )
        self._validate_positive_number(
            self.precision_detection_config.probe_max_attempts, "precision_detection_config.probe_max_attempts"
        )
        self._validate_positive_number(
            self.precision_detection_config.probe_timeout_seconds, "precision_detection_config.probe_timeout_seconds"
        )

        # Validate circuit_config (self circuit breaker)
        self._validate_positive_number(self.circuit_config.failure_threshold, "circuit_config.failure_threshold")
        self._validate_positive_number(self.circuit_config.probe_interval_s, "circuit_config.probe_interval_s")
        self._validate_positive_number(self.circuit_config.probe_timeout_s, "circuit_config.probe_timeout_s")

        # CertUtil checks certificate paths and files when creating an SSL context.

        # Validate API key configuration
        if self.api_key_config.enable_api_key:
            if not self.api_key_config.valid_keys:
                self._errors.append("valid_keys cannot be empty when api_key authentication is enabled")
            if not self.api_key_config.header_name:
                self._errors.append("header_name cannot be empty when api_key authentication is enabled")
            if not self.api_key_config.key_prefix:
                self._errors.append("key_prefix cannot be empty when api_key authentication is enabled")

        if self.mgmt_api_key_config.enable_api_key and not self.mgmt_api_key_config.api_key_file:
            self._errors.append("api_key_file cannot be empty when management api_key authentication is enabled")

        if self._errors:
            error_msg = "Configuration validation failed:\n" + "\n".join(f"  - {error}" for error in self._errors)
            logger.error(error_msg)
            raise ValueError(error_msg)

    def get_aigw_models(self) -> dict[str, Any] | None:
        """Return configured AIGW model."""
        return self.aigw_model

    def reload(self) -> bool:
        """Reload configuration file"""
        return reload_dataclass_config_from_json(
            self,
            self.from_json,
            skip=frozenset(
                {"worker_index", "worker_metaserver_port", "runtime_guard_enabled", "discover_registered_model"}
            ),
            skip_private=True,
        )

    def to_dict(self, *, include_dual_defaults: bool = False) -> dict[str, Any]:
        """Convert configuration to dictionary with grouped structure"""

        # Use dataclasses.asdict to automatically serialize all config objects
        config_dict = asdict(self)
        # Keep explicit settings across save/reload without copying this Pod's identity.
        dual_settings = config_dict["dual_active_config"]
        dual_defaults = asdict(DualActiveConfig())
        if dual_settings == dual_defaults and not include_dual_defaults:
            del config_dict["dual_active_config"]
        else:
            for key in ("peer_service", "cluster_id", "pod_ip", "pod_uid"):
                if dual_settings[key] == dual_defaults[key]:
                    del dual_settings[key]

        # Remove internal fields that shouldn't be in the output
        config_dict.pop("config_path", None)
        config_dict.pop("last_modified", None)
        # Derived from the engine sections on load; never part of the public configuration surface
        config_dict.pop("engine_model_paths", None)
        config_dict.pop("request_model_map", None)
        config_dict.pop("vllm_model_names", None)
        config_dict.pop("runtime_guard_enabled", None)
        config_dict.pop("discover_registered_model", None)

        # Convert enums to their string values for JSON serialization
        if "scheduler_config" in config_dict:
            scheduler_config = config_dict["scheduler_config"]
            for key in ("prefill_scheduler_type", "decode_scheduler_type"):
                if key in scheduler_config and isinstance(scheduler_config[key], SchedulerType):
                    scheduler_config[key] = scheduler_config[key].value
        # Convert sets to lists for JSON serialization
        if "api_key_config" in config_dict:
            api_key_config = config_dict["api_key_config"]
            if "valid_keys" in api_key_config and isinstance(api_key_config["valid_keys"], set):
                api_key_config["valid_keys"] = list(api_key_config["valid_keys"])
            if "skip_paths" in api_key_config and isinstance(api_key_config["skip_paths"], set):
                api_key_config["skip_paths"] = list(api_key_config["skip_paths"])

        return config_dict

    def save_to_json(self, json_path: str | None = None) -> bool:
        """Save configuration to JSON file"""
        return save_instance_config_to_json(
            self,
            json_path,
            config_key=ConfigKey.MOTOR_COORDINATOR,
            file_encoding=FILE_ENCODING,
            component_name="coordinator",
        )

    def get_config_summary(self) -> str:
        """Get configuration summary information"""
        separator = "=" * 80
        title = " " * 20 + "Coordinator Configuration Summary"
        etcd_hosts = ", ".join(self.etcd_config.etcd_hosts)
        etcd_port = self.etcd_config.etcd_port
        etcd_timeout = self.etcd_config.etcd_timeout
        master_standby_check_interval = self.standby_config.master_standby_check_interval
        master_lock_ttl = self.standby_config.master_lock_ttl
        master_lock_key = self.standby_config.master_lock_key
        dual_summary = "    ├─ Dual Active:        True\n" if self.dual_active_enabled else ""
        deploy_summary = (
            f"    ├─ p_instances_num:     {self.deploy_config.p_instances_num}\n"
            f"    └─ d_instances_num:     {self.deploy_config.d_instances_num}\n"
        )
        if self.deploy_config.hybrid_instances_num is not None:
            deploy_summary = (
                f"    ├─ p_instances_num:        {self.deploy_config.p_instances_num}\n"
                f"    ├─ d_instances_num:        {self.deploy_config.d_instances_num}\n"
                f"    ├─ hybrid_instances_num:   {self.deploy_config.hybrid_instances_num}\n"
                f"    ├─ single_hybrid_instance_pod_num: "
                f"{self.deploy_config.single_hybrid_instance_pod_num}\n"
                f"    └─ hybrid_pod_npu_num:     {self.deploy_config.hybrid_pod_npu_num}\n"
            )
        return (
            f"{separator}\n"
            f"{title}\n"
            f"{separator}\n"
            "  Deploy Configuration:\n"
            f"{deploy_summary}"
            "  Logging Configuration:\n"
            f"    ├─ Log Level:           {self.logging_config.log_level}\n"
            f"    ├─ Log File:            {self.logging_config.host_log_dir}\n"
            f"    └─ Log Max Line Length: {self.logging_config.log_max_line_length}\n"
            "\n"
            "  Network Configuration:\n"
            f"    ├─ HTTP Pod IP:         {self.api_config.coordinator_api_host}\n"
            f"    ├─ HTTP Pod DNS:        {self.api_config.coordinator_api_dns}\n"
            f"    ├─ Inference Port:      {self.api_config.coordinator_api_infer_port}\n"
            f"    ├─ Management Port:     {self.api_config.coordinator_api_mgmt_port}\n"
            f"    └─ Observability Port:  {self.api_config.coordinator_obs_port}\n"
            "\n"
            "  Scheduler Configuration:\n"
            f"    ├─ Prefill Scheduler Type:     {self.scheduler_config.prefill_scheduler_type.value}\n"
            f"    ├─ Decode Scheduler Type:      {self.scheduler_config.decode_scheduler_type.value}\n"
            f"    ├─ Endpoint Instance Weight:   {self.scheduler_config.endpoint_instance_score_weight}\n"
            f"    ├─ KV Affinity Mode:           {self.scheduler_config.kv_affinity.mode}\n"
            f"    ├─ KV Affinity Load Weight:    {self.scheduler_config.kv_affinity.load_weight}\n"
            f"    ├─ KV Affinity Load Gate TopN: {self.scheduler_config.kv_affinity.load_gate_topn}\n"
            f"    ├─ KV Affinity W NPU:          {self.scheduler_config.kv_affinity.w_npu}\n"
            f"    ├─ KV Affinity W CPU:          {self.scheduler_config.kv_affinity.w_cpu}\n"
            f"    ├─ KV Affinity W Disk:         {self.scheduler_config.kv_affinity.w_disk}\n"
            f"    ├─ KV Affinity Hit Rate:       {self.scheduler_config.kv_affinity.hit_rate_threshold}\n"
            f"    ├─ DP Stats Window:            {self.scheduler_config.dp_stats_window}s\n"
            f"    └─ Context Budget Mode:        {self.context_budget_mode}\n"
            "\n"
            "  Multiprocess (Inference Workers):\n"
            f"    ├─ Num Workers: {self.inference_workers_config.num_workers}\n"
            f"    └─ Worker Metaserver Base: "
            f"{self.inference_workers_config.worker_metaserver_base_port or 'disabled'}\n"
            "\n"
            "  Security:\n"
            f"    ├─ Infer TLS:           {'Enabled' if self.infer_tls_config.enable_tls else 'Disabled'}\n"
            f"    ├─ Management TLS:      {'Enabled' if self.mgmt_tls_config.enable_tls else 'Disabled'}\n"
            f"    ├─ Etcd TLS:            {'Enabled' if self.etcd_tls_config.enable_tls else 'Disabled'}\n"
            f"    ├─ API Key Auth:        {'Enabled' if self.api_key_config.enable_api_key else 'Disabled'}\n"
            f"    ├─ Mgmt API Key Auth:   {'Enabled' if self.mgmt_api_key_config.enable_api_key else 'Disabled'}\n"
            f"    └─ Rate Limiting:       {'Enabled' if self.rate_limit_config.enable_rate_limit else 'Disabled'}\n"
            "\n"
            "  High Availability:\n"
            f"{dual_summary}"
            f"    ├─ ETCD:\n"
            f"    │   ├─ Persistence:       {'Enabled' if self.etcd_config.enable_etcd_persistence else 'Disabled'}\n"
            f"    │   ├─ Hosts:             {etcd_hosts}\n"
            f"    │   ├─ Port:              {etcd_port}\n"
            f"    │   └─ Timeout:           {etcd_timeout} seconds\n"
            f"    └─ Master/Standby:      {'Enabled' if self.standby_config.enable_master_standby else 'Disabled'}\n"
            f"        ├─ Check Interval:   {master_standby_check_interval} seconds\n"
            f"        ├─ Lock TTL:         {master_lock_ttl} seconds\n"
            f"        └─ Lock Key:         {master_lock_key}\n"
            "\n"
            "  Configuration:\n"
            f"    └─ Config Path: {self.config_path or 'Not set'}\n"
            f"{separator}"
        )

    def _validate_dynamic_bucket_config(self) -> None:
        """Reject invalid bucket tunables before scheduler workers are created."""
        config = self.scheduler_config
        boundaries = config.dynamic_bucket_boundaries
        medians = config.dynamic_bucket_medians
        counts = config.dynamic_bucket_counts
        length_scales = config.dynamic_bucket_length_scales
        load_scales = config.dynamic_bucket_load_scales
        if boundaries is None:
            boundaries = []
        if medians is None:
            medians = []
        if counts is None:
            counts = []
        if length_scales is None:
            length_scales = []
        if load_scales is None:
            load_scales = []
        if not isinstance(boundaries, list):
            self._errors.append("scheduler_config.dynamic_bucket_boundaries must be a list of integers")
            return
        if not boundaries:
            self._errors.append("scheduler_config.dynamic_bucket_boundaries must not be empty")
            return
        if not isinstance(medians, list):
            self._errors.append("scheduler_config.dynamic_bucket_medians must be a list of integers")
            medians = []
        if not isinstance(counts, list):
            self._errors.append("scheduler_config.dynamic_bucket_counts must be a list of integers")
            counts = []
        if not isinstance(length_scales, list):
            self._errors.append("scheduler_config.dynamic_bucket_length_scales must be a list of numbers")
            length_scales = []
        if not isinstance(load_scales, list):
            self._errors.append("scheduler_config.dynamic_bucket_load_scales must be a list of numbers")
            load_scales = []

        self._validate_multi_bucket_layout(boundaries, medians, counts, length_scales, load_scales)

    def _validate_multi_bucket_layout(
        self,
        boundaries: list,
        medians: list,
        counts: list,
        length_scales: list,
        load_scales: list,
    ) -> None:
        """Validate the N-bucket boundaries and their aligned medians/counts/scales."""
        bucket_total = len(boundaries) + 1
        previous_boundary = 0
        valid_boundaries = True
        for index, boundary in enumerate(boundaries):
            if isinstance(boundary, bool) or not isinstance(boundary, int) or boundary <= previous_boundary:
                self._errors.append(
                    "scheduler_config.dynamic_bucket_boundaries"
                    f"[{index}] must be a positive integer greater than the previous boundary"
                )
                valid_boundaries = False
                continue
            previous_boundary = boundary
        if not valid_boundaries:
            return

        lower_bounds = [0] + boundaries
        if medians:
            if len(medians) != bucket_total:
                self._errors.append(
                    f"scheduler_config.dynamic_bucket_medians must contain one integer per bucket ({bucket_total})"
                )
            else:
                previous_median = 0
                for index, median in enumerate(medians):
                    if isinstance(median, bool) or not isinstance(median, int):
                        self._errors.append(f"scheduler_config.dynamic_bucket_medians[{index}] must be an integer")
                        continue
                    if median <= lower_bounds[index] or (
                        not self.scheduler_config.dynamic_bucket_legacy_layout and median <= previous_median
                    ):
                        self._errors.append(
                            "scheduler_config.dynamic_bucket_medians"
                            f"[{index}] must be greater than the bucket lower bound and the previous median"
                        )
                        continue
                    previous_median = median

        if counts:
            if len(counts) != bucket_total:
                self._errors.append(
                    f"scheduler_config.dynamic_bucket_counts must contain one integer per bucket ({bucket_total})"
                )
            else:
                for index, count in enumerate(counts):
                    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                        self._errors.append(
                            f"scheduler_config.dynamic_bucket_counts[{index}] must be a non-negative integer"
                        )

        for name, values in (
            ("dynamic_bucket_length_scales", length_scales),
            ("dynamic_bucket_load_scales", load_scales),
        ):
            if not values:
                continue
            if len(values) != bucket_total:
                self._errors.append(f"scheduler_config.{name} must contain one number per bucket ({bucket_total})")
                continue
            for index, value in enumerate(values):
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    self._errors.append(f"scheduler_config.{name}[{index}] must be a number")
                elif value <= 0 or (isinstance(value, float) and not math.isfinite(value)):
                    self._errors.append(f"scheduler_config.{name}[{index}] must be finite and greater than 0")

    def _validate_positive_number(self, value: float | int, field_name: str, allow_zero: bool = False) -> None:
        """Validate that a number is positive (optionally allow zero)"""
        if error := validate_positive(value, field_name, allow_zero=allow_zero):
            self._errors.append(error)

    def _validate_capacity_planning(self) -> None:
        """Validate capacity_planning ranges at load time.

        Mirrors CapacityPlanner's PlannerConfig.__post_init__ checks so an
        invalid value fails fast at config load instead of surfacing as a
        per-collection-cycle planner error.
        """
        prefix = "prometheus_metrics_config.capacity_planning"
        cp = self.prometheus_metrics_config.capacity_planning

        def fraction(field_name: str, value: float) -> None:
            if not 0.0 < value <= 1.0:
                self._errors.append(f"{prefix}.{field_name} must be in (0, 1], got {value}")

        fraction("target_utilization", cp.target_utilization)
        fraction("kv_target_utilization", cp.kv_target_utilization)
        fraction("ema_alpha", cp.ema_alpha)
        fraction("pd_ratio_smooth_alpha", cp.pd_ratio_smooth_alpha)
        if not 0.0 <= cp.capacity_decay < 1.0:
            self._errors.append(f"{prefix}.capacity_decay must be in [0, 1), got {cp.capacity_decay}")
        self._validate_positive_number(
            cp.prefill_tps_capacity_prior, f"{prefix}.prefill_tps_capacity_prior", allow_zero=True
        )
        self._validate_positive_number(
            cp.decode_tps_capacity_prior, f"{prefix}.decode_tps_capacity_prior", allow_zero=True
        )
        if cp.capacity_window_cycles < 1:
            self._errors.append(f"{prefix}.capacity_window_cycles must be >= 1, got {cp.capacity_window_cycles}")
        if not 0.0 < cp.pd_ratio_min <= cp.pd_ratio_max:
            self._errors.append(
                f"{prefix} requires 0 < pd_ratio_min <= pd_ratio_max, "
                f"got pd_ratio_min={cp.pd_ratio_min}, pd_ratio_max={cp.pd_ratio_max}"
            )

    def _validate_worker_metaserver_ports(self) -> None:
        """Allow 0 (disabled); otherwise each worker port must fit in 1-65535."""
        base_port = self.inference_workers_config.worker_metaserver_base_port
        if base_port == 0:
            return
        if not isinstance(base_port, int) or isinstance(base_port, bool) or base_port < 1:
            self._errors.append("worker_metaserver_base_port must be 0 or a TCP port in 1-65535")
            return
        last_port = base_port + self.inference_workers_config.num_workers - 1
        if last_port > 65535:
            self._errors.append("worker_metaserver_base_port + num_workers - 1 must be in range 1-65535")
        peer_port = self.dual_active_config.peer_port
        if self.dual_active_enabled and isinstance(peer_port, int) and base_port <= peer_port <= last_port:
            self._errors.append("dual_active_config.peer_port conflicts with a worker metaserver port")

    def _validate_port_range(self, port: int, field_name: str) -> None:
        """Validate that a port number is in valid range (1-65535)"""
        if error := validate_port(port, field_name):
            self._errors.append(error)

    def _validate_ip_or_hostname(self, value: str, field_name: str) -> None:
        """Validate that a string is a valid IP address or hostname"""
        if not value or not isinstance(value, str):
            self._errors.append(f"{field_name} cannot be empty")
            return

        # Try to parse as IP address first
        try:
            ipaddress.ip_address(value)
            return
        except ValueError:
            pass

        # If not IP, validate as hostname (basic validation)
        if not re.match(
            r"^[a-zA-Z0-9]([a-zA-Z0-9\-]*[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9\-]*[a-zA-Z0-9])?)*$",
            value,
        ):
            self._errors.append(f"{field_name} must be a valid IP address or hostname")

    def _validate_endpoint_path(self, path: str, field_name: str) -> None:
        """Validate that an endpoint path starts with '/' and is not empty"""
        if not path or not isinstance(path, str):
            self._errors.append(f"{field_name} cannot be empty")
        elif not path.startswith("/"):
            self._errors.append(f"{field_name} must start with '/'")
