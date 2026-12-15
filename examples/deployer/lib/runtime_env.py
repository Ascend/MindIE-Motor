# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Normalize runtime settings derived from environment configuration."""

from __future__ import annotations

import lib.constant as C


def kv_store_enabled(user_config: dict) -> bool:
    engine_section = user_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG) or user_config.get(C.MOTOR_ENGINE_UNION_CONFIG, {})
    kv_connector = engine_section.get(C.ENGINE_CONFIG, {}).get(C.KV_TRANSFER_CONFIG, {}).get(C.KV_CONNECTOR, "")
    kv_store_cfg = user_config.get(C.KV_CACHE_STORE_CONFIG)
    return kv_connector == C.MULTI_CONNECTOR or (isinstance(kv_store_cfg, dict) and bool(kv_store_cfg))


def needs_memcache_provider_lock(user_config: dict, env_config: dict, role: str | None, *, container_env=()) -> bool:
    """Whether this engine participates in A5 standalone provider election on its node."""
    if role not in C.RBG_ENGINE_ROLES:
        return False
    kv = user_config.get(C.KV_CACHE_STORE_CONFIG)
    if not isinstance(kv, dict):
        kv = {}
    section = user_config.get(f"motor_engine_{role}_config") or {}
    if section.get(C.ENGINE_TYPE, C.ENGINE_TYPE_VLLM) != C.ENGINE_TYPE_VLLM or kv.get("mode") == "separated":
        return False
    role_defaults = env_config.get(C.MOTOR_ENGINE_PREFILL_ENV, {}) if role == C.ROLE_UNION else {}
    role_env = env_config.get(f"motor_engine_{role}_env", role_defaults)
    env = {item[C.NAME]: item[C.VALUE] for item in container_env if C.NAME in item and C.VALUE in item}
    env.update(env_config.get(C.MOTOR_COMMON_ENV, {}))
    env.update(role_env)
    mode = kv.get(C.MMC_LOCAL_SERVICE_CONFIG_KEY) or env.get(C.ENV_MMC_LOCAL_SERVICE_MODE)
    if mode != "standalone":
        return False
    if kv_store_enabled(user_config):
        return kv.get(C.KV_STORE_BACKEND, C.DEFAULT_KV_STORE_BACKEND) == C.MMC_STORE_BACKEND
    return env.get(C.ENV_KV_STORE_BACKEND) == C.MMC_STORE_BACKEND


def apply_decode_timeout(user_config: dict, env_config: dict) -> None:
    """Align Coordinator's timeout with the selected engine abort timeout."""
    from lib.utils import logger

    common_env = env_config.get(C.MOTOR_COMMON_ENV, {})
    prefill_env = env_config.get(C.MOTOR_ENGINE_PREFILL_ENV, {})
    if not isinstance(common_env, dict) or not isinstance(prefill_env, dict):
        return
    if C.MOONCAKE_ABORT_TIMEOUT_ENV in prefill_env:
        source_section = C.MOTOR_ENGINE_PREFILL_ENV
        raw_timeout = prefill_env[C.MOONCAKE_ABORT_TIMEOUT_ENV]
    elif C.MOONCAKE_ABORT_TIMEOUT_ENV in common_env:
        source_section = C.MOTOR_COMMON_ENV
        raw_timeout = common_env[C.MOONCAKE_ABORT_TIMEOUT_ENV]
    else:
        return

    if isinstance(raw_timeout, bool):
        raise ValueError(f"{source_section}.{C.MOONCAKE_ABORT_TIMEOUT_ENV} must be a positive integer")  # noqa: TRY004 -- preserve public JSON validation errors
    try:
        timeout = int(raw_timeout)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{source_section}.{C.MOONCAKE_ABORT_TIMEOUT_ENV} must be a positive integer") from error
    if timeout <= 0 or str(raw_timeout).strip() != str(timeout):
        raise ValueError(f"{source_section}.{C.MOONCAKE_ABORT_TIMEOUT_ENV} must be a positive integer")

    coordinator_config = user_config.setdefault(C.MOTOR_COORDINATOR_CONFIG, {})
    exception_config = coordinator_config.setdefault(C.EXCEPTION_CONFIG, {})
    exception_config[C.DECODE_STREAM_TIMEOUT_FIELD] = timeout
    logger.info(
        "Set %s.%s.%s to %s from %s.%s",
        C.MOTOR_COORDINATOR_CONFIG,
        C.EXCEPTION_CONFIG,
        C.DECODE_STREAM_TIMEOUT_FIELD,
        timeout,
        source_section,
        C.MOONCAKE_ABORT_TIMEOUT_ENV,
    )


def vllm_served_names(engine_section: dict, model: str) -> list[str]:
    """Preserve all aliases for Render and fall back to the model for explicit empty names."""
    engine = engine_section.get("engine_config", {})
    legacy = engine_section.get("model_config", {}).get("model_name")
    names = engine.get("served_model_name", engine.get("served-model-name", legacy))
    if names is None or names == "" or names == []:
        names = model
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names or any(not isinstance(n, str) or not n.strip() for n in names):
        raise ValueError("served_model_name must be a string or a list of nonblank strings")
    return names


def model_engine_section(user_config: dict) -> dict:
    """Select the active model configuration, including when scaling Union to zero."""
    union = user_config.get(C.MOTOR_ENGINE_UNION_CONFIG, {})
    if C.HYBRID_INSTANCES_NUM in user_config.get(C.MOTOR_DEPLOY_CONFIG, {}):
        return union
    return user_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG) or union


def resolve_model_name(engine_section: dict, default: str = "Unknown") -> str:
    """Resolve the primary model name for deployment environment variables."""
    engine_config = engine_section.get("engine_config", {})
    engine_type = engine_section.get("engine_type", "vllm")
    model_config = engine_section.get("model_config", {})
    if engine_type == "vllm":
        model = engine_config.get("model") or model_config.get("model_path") or default
        return vllm_served_names(engine_section, model)[0]
    if engine_type == "sglang":
        return engine_config.get("served-model-name") or model_config.get("model_name", default)
    if "served_model_name" in engine_config:
        return engine_config["served_model_name"] or engine_config.get("model", default)
    return model_config.get("model_name", default)
