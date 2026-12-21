# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Docker deploy config parsing, role identity, start_motor rendering, and docker CLI."""

from __future__ import annotations

import copy
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import socket
import subprocess
import threading
from dataclasses import dataclass, field
from urllib.parse import quote

import lib.constant as C
from lib.runtime_env import kv_store_enabled
from lib.bind_mount import bind_mount_destination as bind_mount_destination  # pylint: disable=useless-import-alias
from lib.bind_mount import bind_mount_is_new as bind_mount_is_new  # pylint: disable=useless-import-alias
from lib.generator.render import is_render_enabled, render_listen_port
from lib.ccae import ccae_reporter_enabled
from lib.prepare_utils import prepare_rendered_local_configmap
from lib.runtime_env import resolve_model_name as resolve_model_name  # pylint: disable=useless-import-alias
from lib.yuanrong_config import validate_yuanrong_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

_PD_SEPARATION_DEPLOY_KEYS = {
    C.P_INSTANCES_NUM,
    C.D_INSTANCES_NUM,
    C.SINGER_P_INSTANCES_NUM,
    C.SINGER_D_INSTANCES_NUM,
    C.P_POD_NPU_NUM,
    C.D_POD_NPU_NUM,
}
_PD_HYBRID_REQUIRED_DEPLOY_KEYS = {
    C.HYBRID_INSTANCES_NUM,
    C.SINGLE_HYBRID_INSTANCE_POD_NUM,
    C.HYBRID_POD_NPU_NUM,
}
_DEFAULT_KVS_MASTER_SERVICE = "mindie-motor-kvs-master"


def read_json(file_path):
    with open(file_path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_json_by_path(data, path, default=None):
    keys = path.split(".")
    current = data
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key)
            if current is None:
                return default
        else:
            return default
    return current


def get_deploy_node_port(deploy_config, config_key, default=None):
    node_port = deploy_config.get(config_key, default)
    if node_port is None:
        return default
    if isinstance(node_port, str):
        node_port = node_port.strip()
        if node_port == "-":
            return None
        if not node_port:
            return default
    try:
        return int(node_port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{C.MOTOR_DEPLOY_CONFIG}.{config_key} must be an integer or '-'") from exc


def shell_escape(value):
    if not isinstance(value, str):
        return str(value)
    value = value.replace("\\", "\\\\")
    value = value.replace('"', '\\"')
    value = value.replace("`", "\\`")
    value = value.replace("\n", "\\n")
    value = value.replace("\r", "\\r")
    value = value.replace("\t", "\\t")
    return value


def update_shell_safely(script_path, env_config, component_key="", function_name="set_common_env"):
    all_env_vars = {}
    all_env_vars.update(env_config[C.MOTOR_COMMON_ENV])
    if component_key and component_key in env_config:
        all_env_vars.update(env_config[component_key])

    with open(script_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    start_idx, end_idx = -1, -1
    for i, line in enumerate(lines):
        if line.strip().startswith(f"function {function_name}()"):
            start_idx = i
        elif start_idx != -1 and line.strip() == "}":
            end_idx = i
            break

    new_function_lines = [
        f"function {function_name}() {{\n",
        *[
            f'    export {key}="{shell_escape(value)}"\n' if isinstance(value, str) else f"    export {key}={value}\n"
            for key, value in all_env_vars.items()
        ],
        "}\n",
    ]

    if start_idx != -1 and end_idx != -1:
        new_lines = lines[:start_idx] + new_function_lines + lines[end_idx + 1 :]
    else:
        new_lines = new_function_lines + lines

    with open(script_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def resolve_config_paths(config_dir, user_config_path, env_config_path):
    if not config_dir and not user_config_path and not env_config_path:
        logger.error("No configuration provided. Please use one of the following options:")
        logger.error("  --config_dir <dir>     : Directory containing user_config.json and env.json")
        logger.error("  --config <file>        : Path to user_config.json (requires --env)")
        logger.error("  --env <file>           : Path to env.json (requires --config)")
        raise ValueError("Missing required configuration. Use --config_dir or both --config and --env.")

    if config_dir and (user_config_path or env_config_path):
        raise ValueError(
            "Use either --config_dir, or both --config and --env; "
            "do not pass --config_dir together with --config/--env."
        )

    if config_dir:
        dir_user_config = os.path.join(config_dir, "user_config.json")
        dir_env_config = os.path.join(config_dir, "env.json")

        if not user_config_path:
            if os.path.exists(dir_user_config):
                user_config_path = dir_user_config
                logger.info("Using user_config.json from config_dir: %s", user_config_path)
            else:
                logger.error("user_config.json not found in %s", config_dir)
                raise FileNotFoundError(f"user_config.json not found in {config_dir}")

        if not env_config_path:
            if os.path.exists(dir_env_config):
                env_config_path = dir_env_config
                logger.info("Using env.json from config_dir: %s", env_config_path)
            else:
                logger.error("env.json not found in %s", config_dir)
                raise FileNotFoundError(f"env.json not found in {config_dir}")

    if user_config_path and not env_config_path:
        logger.error("--config is specified but --env is missing")
        raise ValueError("Both --config and --env must be specified together, or use --config_dir")

    if env_config_path and not user_config_path:
        logger.error("--env is specified but --config is missing")
        raise ValueError("Both --config and --env must be specified together, or use --config_dir")

    logger.info("%sUser config path: %s%s", C.GREEN, user_config_path, C.RESET)
    logger.info("%sEnv config path: %s%s", C.GREEN, env_config_path, C.RESET)
    return user_config_path, env_config_path


def validate_pd_hybrid_config(user_config):
    deploy_config = user_config.get(C.MOTOR_DEPLOY_CONFIG, {})
    if not isinstance(deploy_config, dict):
        raise ValueError("motor_deploy_config is required for PD hybrid.")

    missing_keys = _PD_HYBRID_REQUIRED_DEPLOY_KEYS - deploy_config.keys()
    if missing_keys:
        raise ValueError(f"PD hybrid config missing required keys: {sorted(missing_keys)}")

    mixed_deploy_keys = _PD_SEPARATION_DEPLOY_KEYS & deploy_config.keys()
    if mixed_deploy_keys:
        raise ValueError(f"PD hybrid config cannot include separation keys: {sorted(mixed_deploy_keys)}")

    if "engine_topology" in deploy_config:
        raise ValueError("PD hybrid config must not include motor_deploy_config.engine_topology.")

    if C.MOTOR_ENGINE_UNION_CONFIG not in user_config:
        raise ValueError("PD hybrid config requires motor_engine_union_config.")
    if C.MOTOR_ENGINE_PREFILL_CONFIG in user_config or C.MOTOR_ENGINE_DECODE_CONFIG in user_config:
        raise ValueError("PD hybrid config cannot include prefill/decode engine config sections.")


def _obtain_engine_instance_total(deploy_config):
    if C.HYBRID_INSTANCES_NUM in deploy_config:
        try:
            hybrid_instances = int(deploy_config[C.HYBRID_INSTANCES_NUM])
        except (TypeError, ValueError) as e:
            raise ValueError(f"{C.HYBRID_INSTANCES_NUM} must be an integer") from e
        return hybrid_instances, 0

    if C.P_INSTANCES_NUM not in deploy_config:
        raise KeyError(f"{C.P_INSTANCES_NUM} is required in motor_deploy_config")
    if C.D_INSTANCES_NUM not in deploy_config:
        raise KeyError(f"{C.D_INSTANCES_NUM} is required in motor_deploy_config")
    try:
        p_instances = int(deploy_config[C.P_INSTANCES_NUM])
        d_instances = int(deploy_config[C.D_INSTANCES_NUM])
    except (TypeError, ValueError) as e:
        raise ValueError(f"{C.P_INSTANCES_NUM} and {C.D_INSTANCES_NUM} must be integers") from e
    return p_instances, d_instances


def validate_instance_nums(user_config):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    if C.HYBRID_INSTANCES_NUM in deploy_config:
        hybrid_total, _ = _obtain_engine_instance_total(deploy_config)
        if hybrid_total <= C.INSTANCE_NUM_ZERO:
            raise ValueError(f"{C.HYBRID_INSTANCES_NUM} must be greater than {C.INSTANCE_NUM_ZERO}")
        if hybrid_total > C.INSTANCE_NUM_MAX:
            raise ValueError(f"{C.HYBRID_INSTANCES_NUM} must not exceed {C.INSTANCE_NUM_MAX}")
        return

    p_total, d_total = _obtain_engine_instance_total(deploy_config)
    if p_total <= C.INSTANCE_NUM_ZERO:
        raise ValueError(f"{C.P_INSTANCES_NUM} must be greater than {C.INSTANCE_NUM_ZERO}")
    if p_total > C.INSTANCE_NUM_MAX:
        raise ValueError(f"{C.P_INSTANCES_NUM} must not exceed {C.INSTANCE_NUM_MAX}")
    if d_total <= C.INSTANCE_NUM_ZERO:
        raise ValueError(f"{C.D_INSTANCES_NUM} must be greater than {C.INSTANCE_NUM_ZERO}")
    if d_total > C.INSTANCE_NUM_MAX:
        raise ValueError(f"{C.D_INSTANCES_NUM} must not exceed {C.INSTANCE_NUM_MAX}")


DEFAULT_KV_CONDUCTOR_PORT = 13333
KV_CACHE_AFFINITY = "kv_cache_affinity"
ROLE_KV_CONDUCTOR = "kv_conductor"
DOCKER_KV_CONDUCTOR_NAME = "motor-kvc"


def kv_conductor_http_port(user_config: dict) -> int:
    kv_cfg = user_config.get(C.KV_CONDUCTOR_CONFIG)
    if not isinstance(kv_cfg, dict):
        return 0
    port = kv_cfg.get(C.KV_CONDUCTOR_PORT, 0)
    try:
        return int(port)
    except (TypeError, ValueError):
        return 0


def kv_conductor_enabled(user_config: dict) -> bool:
    return kv_conductor_http_port(user_config) != 0


def kv_affinity_scheduler_enabled(user_config: dict) -> bool:
    sched = (user_config.get(C.MOTOR_COORDINATOR_CONFIG) or {}).get("scheduler_config") or {}
    if not isinstance(sched, dict):
        return False
    values = (sched.get("prefill_scheduler_type"), sched.get("scheduler_type"))
    return any(str(value).strip() == KV_CACHE_AFFINITY for value in values if value not in (None, ""))


def validate_docker_kv_conductor(user_config: dict) -> None:
    """Fail closed when Docker KV affinity is requested without a conductor."""
    enabled = kv_conductor_enabled(user_config)
    affinity = kv_affinity_scheduler_enabled(user_config)
    if affinity and not enabled:
        raise ValueError(
            "prefill_scheduler_type is kv_cache_affinity but kv_conductor_config.http_server_port "
            "is missing. KV affinity needs a running kv_conductor; "
            "set http_server_port (for example 13333)."
        )
    if enabled and not affinity:
        logger.warning(
            "kv_conductor_config.http_server_port is set but prefill_scheduler_type is not "
            "kv_cache_affinity. Conductor will start; Coordinator will not use KV affinity "
            "until the scheduler type is set."
        )


def normalize_kv_cache_store_config(user_config):
    kv_config = user_config.get(C.KV_CACHE_STORE_CONFIG)
    if not isinstance(kv_config, dict):
        raise ValueError(f"Missing or invalid '{C.KV_CACHE_STORE_CONFIG}' in user config")
    if C.KV_CACHE_STORE_PORT not in kv_config:
        kv_config[C.KV_CACHE_STORE_PORT] = C.DEFAULT_KV_CACHE_STORE_PORT
    if C.KV_STORE_BACKEND not in kv_config:
        kv_config[C.KV_STORE_BACKEND] = C.DEFAULT_KV_STORE_BACKEND
    # Yuanrong-specific validation (single source of truth for docker path)
    if kv_config[C.KV_STORE_BACKEND] == C.YUANRONG_STORE_BACKEND:
        validate_yuanrong_config(kv_config)
    return kv_config


def gen_kv_store_env(kv_store_config):
    service_port = kv_store_config.get(C.KV_CACHE_STORE_PORT)
    backend = kv_store_config.get(C.KV_STORE_BACKEND, C.DEFAULT_KV_STORE_BACKEND)
    items = [
        {C.NAME: C.ENV_KVS_MASTER_SERVICE, C.VALUE: _DEFAULT_KVS_MASTER_SERVICE},
        {C.NAME: C.ENV_KV_STORE_BACKEND, C.VALUE: backend},
        {C.NAME: C.ENV_KV_CACHE_STORE_PORT, C.VALUE: str(service_port)},
    ]
    if backend == "mooncake":
        missing_keys = []
        if C.KV_STORE_EVICTION_HIGH_WATERMARK_RATIO not in kv_store_config:
            missing_keys.append(C.KV_STORE_EVICTION_HIGH_WATERMARK_RATIO)
        if C.KV_STORE_EVICTION_RATIO not in kv_store_config:
            missing_keys.append(C.KV_STORE_EVICTION_RATIO)
        if missing_keys:
            raise ValueError(
                f"Missing required kv cache pool config: {missing_keys}. "
                f"Please configure them in '{C.KV_CACHE_STORE_CONFIG}'."
            )
        lease_ttl = kv_store_config.get(C.DEFAULT_KV_LEASE_TTL, 11000)
        items.append(
            {
                C.NAME: C.ENV_KV_STORE_EVICTION_HIGH_WATERMARK_RATIO,
                C.VALUE: str(kv_store_config[C.KV_STORE_EVICTION_HIGH_WATERMARK_RATIO]),
            }
        )
        items.append({C.NAME: C.ENV_KV_STORE_EVICTION_RATIO, C.VALUE: str(kv_store_config[C.KV_STORE_EVICTION_RATIO])})
        items.append({C.NAME: C.ENV_DEFAULT_KV_LEASE_TTL, C.VALUE: str(lease_ttl)})
    elif backend == C.MMC_STORE_BACKEND:
        mmc_config_store_port = kv_store_config.get(C.MMC_CONFIG_STORE_PORT_KEY, C.DEFAULT_MMC_CONFIG_STORE_PORT)
        mmc_metrics_port = kv_store_config.get(C.MMC_METRICS_PORT_KEY, C.DEFAULT_MMC_METRICS_PORT)
        items.append({C.NAME: C.ENV_MMC_CONFIG_STORE_URL, C.VALUE: f"tcp://0.0.0.0:{mmc_config_store_port}"})
        items.append({C.NAME: C.ENV_MMC_METRICS_URL, C.VALUE: f"http://0.0.0.0:{mmc_metrics_port}"})
    elif backend == C.YUANRONG_STORE_BACKEND:
        etcd_address = kv_store_config.get(C.YUANRONG_ETCD_ADDRESS_KEY, "")
        if etcd_address:
            items.append({C.NAME: C.ENV_ETCD_ADDRESS, C.VALUE: str(etcd_address)})
    return items


CONTAINER_CONFIG_PATH = "/usr/local/Ascend/Motor/conf"
_CONFIG_DIR_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

_API_CONFIG = "api_config"
_COORD_INFER_PORT = "coordinator_api_infer_port"
_COORD_MGMT_PORT = "coordinator_api_mgmt_port"
_COORD_OBS_PORT = "coordinator_obs_port"
DEFAULT_COORD_INFER_PORT = 1025
DEFAULT_COORD_MGMT_PORT = 1026
DEFAULT_COORD_OBS_PORT = C.DEFAULT_COORDINATOR_OBS_PORT
DEFAULT_CONTROLLER_API_PORT = C.DEFAULT_CONTROLLER_API_PORT
DEFAULT_CONTROLLER_OBS_PORT = C.DEFAULT_CONTROLLER_OBS_PORT
# Docker shares the host network. Coordinator already uses 1026/1027, so an unset
# Controller moves to these fixed ports. Every container reads the same values.
DOCKER_CONTROLLER_API_PORT = 2026
DOCKER_CONTROLLER_OBS_PORT = 2027
DEFAULT_INFER_NODE_PORT = 31015
DEFAULT_OBS_NODE_PORT = 31017


@dataclass
class DockerDeployParams:
    image: str
    weight_mount_path: str
    hardware_type: str
    is_a5: bool
    required_npu_num: int
    infer_container_port: int
    obs_container_port: int
    infer_host_port: int
    obs_host_port: int
    deploy_mode: str
    kv_store_enabled: bool
    kv_store_env: dict = field(default_factory=dict)
    dshm_size: str | None = None
    kv_conductor_enabled: bool = False
    kv_conductor_port: int = DEFAULT_KV_CONDUCTOR_PORT
    render_enabled: bool = False
    render_port: int = 8100
    probe_ips: dict[str, list[str]] = field(default_factory=dict)
    # CCAE Reporter publishes these Controller ports to the reporter container.
    controller_api_port: int = DEFAULT_CONTROLLER_API_PORT
    controller_obs_port: int = DEFAULT_CONTROLLER_OBS_PORT
    coordinator_mgmt_port: int = DEFAULT_COORD_MGMT_PORT


def _known_hardware_types() -> list[str]:
    return [*sorted(C.HARDWARE_TYPE_A2), *sorted(C.HARDWARE_TYPE_A3), *sorted(C.HARDWARE_TYPE_A5)]


def _is_a5(hardware_type: str) -> bool:
    if hardware_type in C.HARDWARE_TYPE_A5:
        return True
    if hardware_type in C.HARDWARE_TYPE_A2 or hardware_type in C.HARDWARE_TYPE_A3:
        return False
    raise ValueError(f"Unknown hardware_type '{hardware_type}'. Supported values: {_known_hardware_types()}")


def npu_docker_card_count(hardware_type: str) -> int:
    """Host davinci nodes for a pure-docker create: A3/A5-Pod16=16, A2/A5=8."""
    _is_a5(hardware_type)
    if hardware_type in C.HARDWARE_TYPE_A3 or hardware_type in C.HARDWARE_TYPE_A5_POD16:
        return 16
    return 8


def _engine_config_normalized(engine_section: dict) -> dict:
    raw = engine_section.get(C.ENGINE_CONFIG) or {}
    if not isinstance(raw, dict):
        return {}
    return {str(key).replace("-", "_"): value for key, value in raw.items()}


def _engine_world_size(engine_section: dict) -> int:
    """Match NodeManager: world_size = dp * pcp * tp * pp (defaults 1)."""
    cfg = _engine_config_normalized(engine_section or {})
    engine_type = str((engine_section or {}).get(C.ENGINE_TYPE, "")).strip().lower()
    if engine_type == C.ENGINE_TYPE_SGLANG:
        dp = int(cfg.get("dp_size") or cfg.get("data_parallel_size") or 1)
        tp = int(cfg.get("tp_size") or cfg.get("tensor_parallel_size") or 1)
        pp = int(cfg.get("pp_size") or cfg.get("pipeline_parallel_size") or 1)
        pcp = 1
        if cfg.get("enable_prefill_context_parallel") and cfg.get("context_parallel_size"):
            pcp = int(cfg["context_parallel_size"])
        if cfg.get("enable_dp_attention"):
            return max(1, tp * pp * pcp)
        return max(1, dp * tp * pp * pcp)
    dp = int(cfg.get("data_parallel_size") or cfg.get("dp_size") or 1)
    tp = int(cfg.get("tensor_parallel_size") or cfg.get("tp_size") or 1)
    pp = int(cfg.get("pipeline_parallel_size") or cfg.get("pp_size") or 1)
    pcp = int(cfg.get("prefill_context_parallel_size") or 1)
    return max(1, dp * pcp * tp * pp)


def required_visible_device_count(user_config: dict) -> int:
    """Total NPUs when one container holds every instance (single-container)."""
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    if C.HYBRID_INSTANCES_NUM in deploy_config:
        instances = int(deploy_config[C.HYBRID_INSTANCES_NUM])
        pod_npu = validate_role_pod_layout(user_config, "union")
        pod_num = _require_instance_pod_num(user_config, "union")
        return instances * pod_num * pod_npu
    p_instances = int(deploy_config[C.P_INSTANCES_NUM])
    d_instances = int(deploy_config[C.D_INSTANCES_NUM])
    p_npu = validate_role_pod_layout(user_config, "prefill")
    d_npu = validate_role_pod_layout(user_config, "decode")
    p_pods = _require_instance_pod_num(user_config, "prefill")
    d_pods = _require_instance_pod_num(user_config, "decode")
    return p_instances * p_pods * p_npu + d_instances * d_pods * d_npu


def in_place_config_path(container_name: str | None, job_name: str | None, *, isolate: bool) -> str:
    """Config directory for one --start.

    One container can run several --start commands. When --devices limits this
    command to its own cards, keep the config and sync pid under a directory
    named by the container and instance.
    """
    if not isolate:
        return CONTAINER_CONFIG_PATH
    parts: list[str] = []
    for raw in (container_name, job_name):
        name = (raw or "").strip()
        if not name:
            continue
        if _CONFIG_DIR_NAME.fullmatch(name) is None:
            raise ValueError(
                f"cannot isolate config directory for name {name!r}. Use letters, digits, '.', '_' or '-'."
            )
        parts.append(name)
    if not parts:
        raise ValueError(
            "--devices on --start needs --container-name or --instance-name "
            "so each command gets its own config directory."
        )
    return "/".join([CONTAINER_CONFIG_PATH, *parts])


def parse_visible_device_ids(raw: str) -> list[int]:
    parts = [part.strip() for part in raw.split(",")]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("ASCEND_VISIBLE_DEVICES is empty")
    ids: list[int] = []
    seen: set[int] = set()
    for part in parts:
        try:
            device_id = int(part, 10)
        except ValueError as exc:
            raise ValueError(f"invalid device id '{part}' (expected non-negative integers)") from exc
        if device_id < 0:
            raise ValueError(f"invalid device id '{part}' (expected non-negative integers)")
        if device_id in seen:
            raise ValueError(f"duplicate device id {device_id}")
        seen.add(device_id)
        ids.append(device_id)
    return ids


def _host_port(deploy_config: dict, config_key: str, default: int) -> int:
    port = get_deploy_node_port(deploy_config, config_key, default=default)
    if port is None:
        logger.info("%s is '-', using default host port %s", config_key, default)
        return default
    return int(port)


def _derive_kv_store_env(user_config: dict) -> tuple[bool, dict]:
    if not kv_store_enabled(user_config):
        return False, {
            C.ENV_KV_STORE_BACKEND: "",
            C.ENV_KVS_MASTER_SERVICE: "",
        }

    kv_store_config = normalize_kv_cache_store_config(user_config)
    env_items = gen_kv_store_env(kv_store_config)
    env_dict = {item[C.NAME]: item[C.VALUE] for item in env_items}
    return True, env_dict


_K8S_QUANTITY_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<unit>[KMGTPE]i?)$", re.IGNORECASE)
_IEC_MULTIPLIER = {
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
}
_SI_MULTIPLIER = {
    "K": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "E": 10**18,
}


def k8s_quantity_to_docker_shm(size: str) -> str:
    raw = (size or "").strip()
    match = _K8S_QUANTITY_RE.fullmatch(raw)
    if not match:
        raise ValueError(
            f"'{C.DSHM_SIZE}' = {size!r} is not a Kubernetes quantity with a unit; use a value like '4Gi' or '512Mi'."
        )
    num_s, unit = match.group("num"), match.group("unit")
    if unit[-1].lower() == "i":
        multiplier = _IEC_MULTIPLIER[unit[0].upper() + "i"]
    else:
        multiplier = _SI_MULTIPLIER[unit.upper()]
    nbytes = int(float(num_s) * multiplier)
    if nbytes <= 0:
        raise ValueError(f"'{C.DSHM_SIZE}' = {size!r} must be a positive size.")
    for docker_unit, factor in (("g", 1024**3), ("m", 1024**2), ("k", 1024)):
        if nbytes % factor == 0:
            return f"{nbytes // factor}{docker_unit}"
    return f"{nbytes}b"


def _derive_dshm_size(deploy_config: dict) -> str | None:
    dshm_size = deploy_config.get(C.DSHM_SIZE)
    if dshm_size is None or dshm_size == "" or dshm_size is False:
        return None
    if dshm_size is True:
        raise ValueError(
            f"'{C.DSHM_SIZE}' = true is not a size; use a quantity like '4Gi', or "
            "false/omit to keep the docker-run template default."
        )
    if isinstance(dshm_size, (int, float)) or (
        isinstance(dshm_size, str) and re.fullmatch(r"\d+(\.\d+)?", dshm_size.strip())
    ):
        raise ValueError(
            f"'{C.DSHM_SIZE}' = '{dshm_size}' has no unit; did you mean '{dshm_size}Gi'? Use a quantity like '4Gi'."
        )
    if not isinstance(dshm_size, str):
        raise ValueError(f"'{C.DSHM_SIZE}' = {dshm_size!r} must be a string quantity like '4Gi'.")
    k8s_quantity_to_docker_shm(dshm_size)
    return dshm_size.strip()


def derive_params(user_config: dict, *, probe_ips: dict[str, list[str]]) -> DockerDeployParams:
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]

    image = deploy_config[C.IMAGE_NAME]
    weight_mount_path = str(deploy_config.get(C.WEIGHT_MOUNT_PATH) or "").strip()
    hardware_type = deploy_config[C.HARDWARE_TYPE]
    is_a5 = _is_a5(hardware_type)
    # 计算需要使用的NPU数量
    required_npu_num = required_visible_device_count(user_config)

    coord_api = get_json_by_path(user_config, f"{C.MOTOR_COORDINATOR_CONFIG}.{_API_CONFIG}", {}) or {}
    infer_container_port = int(coord_api.get(_COORD_INFER_PORT, DEFAULT_COORD_INFER_PORT))
    obs_container_port = int(coord_api.get(_COORD_OBS_PORT, DEFAULT_COORD_OBS_PORT))
    coordinator_mgmt_port = int(coord_api.get(_COORD_MGMT_PORT, DEFAULT_COORD_MGMT_PORT))
    infer_host_port = _host_port(deploy_config, C.COORDINATOR_INFER_NODE_PORT, DEFAULT_INFER_NODE_PORT)
    obs_host_port = _host_port(deploy_config, C.COORDINATOR_OBS_NODE_PORT, DEFAULT_OBS_NODE_PORT)

    deploy_mode = deploy_config.get(C.DEPLOY_MODE_CONFIG_KEY, "")
    kv_store_enabled, kv_store_env = _derive_kv_store_env(user_config)
    dshm_size = _derive_dshm_size(deploy_config)
    conductor_enabled = kv_conductor_enabled(user_config)
    conductor_port = kv_conductor_http_port(user_config) or DEFAULT_KV_CONDUCTOR_PORT
    render_on = is_render_enabled(user_config)
    render_port = render_listen_port(user_config) if render_on else 8100
    controller_api_port, controller_obs_port = docker_controller_ports(user_config)

    return DockerDeployParams(
        image=image,
        weight_mount_path=weight_mount_path,
        hardware_type=hardware_type,
        is_a5=is_a5,
        required_npu_num=required_npu_num,
        infer_container_port=infer_container_port,
        obs_container_port=obs_container_port,
        infer_host_port=infer_host_port,
        obs_host_port=obs_host_port,
        deploy_mode=deploy_mode,
        kv_store_enabled=kv_store_enabled,
        kv_store_env=kv_store_env,
        dshm_size=dshm_size,
        kv_conductor_enabled=conductor_enabled,
        kv_conductor_port=conductor_port,
        render_enabled=render_on,
        render_port=render_port,
        probe_ips=probe_ips,
        controller_api_port=controller_api_port,
        controller_obs_port=controller_obs_port,
        coordinator_mgmt_port=coordinator_mgmt_port,
    )


def create_env_from_config(user_config_path: str, deployer_dir: str) -> dict[str, str]:
    user_config_path = os.path.abspath(os.path.expanduser((user_config_path or "").strip()))
    if not os.path.isfile(user_config_path):
        raise ValueError(f"user_config.json not found: {user_config_path}")
    with open(user_config_path, encoding="utf-8") as handle:
        user_config = json.load(handle)
    if not isinstance(user_config, dict):
        raise ValueError(f"{user_config_path} must be a JSON object.")
    deploy = user_config.get(C.MOTOR_DEPLOY_CONFIG)
    if not isinstance(deploy, dict):
        raise ValueError(f"{user_config_path} is missing motor_deploy_config.")
    image = str(deploy.get(C.IMAGE_NAME) or "").strip()
    if not image:
        raise ValueError("Set motor_deploy_config.image_name in user_config.json.")
    env = {
        "EXAMPLES": os.path.dirname(os.path.abspath(deployer_dir)),
        "IMAGE": image,
    }
    weight = str(deploy.get(C.WEIGHT_MOUNT_PATH) or "").strip()
    if weight:
        env["WEIGHT"] = weight
    return env


DOCKER_MULTI_ROLES = (
    "coordinator",
    "controller",
    "coordinator_controller",
    "ccae_reporter",
    "prefill",
    "decode",
    "union",
    "kv_store",
    ROLE_KV_CONDUCTOR,
    "render",
)
ENGINE_ROLES = ("prefill", "decode", "union")
CONTROL_ROLES = ("coordinator", "controller", "coordinator_controller")
ROLE_COORDINATOR_CONTROLLER = "coordinator_controller"
ROLE_RENDER = "render"
ROLE_CCAE_REPORTER = C.ROLE_CCAE_REPORTER
_SINGLETON_ROLES = ("kv_store", ROLE_KV_CONDUCTOR, ROLE_RENDER, ROLE_CCAE_REPORTER)
_ENGINE_SECTION = {
    "prefill": C.MOTOR_ENGINE_PREFILL_CONFIG,
    "decode": C.MOTOR_ENGINE_DECODE_CONFIG,
    "union": C.MOTOR_ENGINE_UNION_CONFIG,
}
_ROLE_ALIASES = {
    "coordinator,controller": ROLE_COORDINATOR_CONTROLLER,
    "controller,coordinator": ROLE_COORDINATOR_CONTROLLER,
}


_CONTROL_ENGINE_SPLIT = (
    "Control-plane and engine cannot share a container. "
    "Use --role coordinator,controller (or coordinator / controller) in one container, "
    "and --role prefill/decode/union in another."
)


def split_docker_role(role: str | None) -> tuple[str | None, str | None]:
    if not role:
        return None, None
    if role in CONTROL_ROLES:
        return role, None
    return None, role


def engine_role_of(role: str | None) -> str | None:
    _, engine = split_docker_role(role)
    return engine if engine in ENGINE_ROLES else None


def control_role_of(role: str | None) -> str | None:
    control, _ = split_docker_role(role)
    return control if control in CONTROL_ROLES else None


def is_supported_docker_role(role: str | None) -> bool:
    return bool(role) and role in DOCKER_MULTI_ROLES


def _compose_role_from_tokens(tokens: list[str]) -> str:
    control: list[str] = []
    others: list[str] = []
    for token in tokens:
        mapped = _ROLE_ALIASES.get(token, token)
        if mapped == ROLE_COORDINATOR_CONTROLLER:
            control.extend(["coordinator", "controller"])
        elif mapped in ("coordinator", "controller"):
            control.append(mapped)
        elif mapped in ENGINE_ROLES or mapped in _SINGLETON_ROLES:
            others.append(mapped)
        else:
            raise ValueError(
                f"Unknown --role '{token}'. Valid: {', '.join(DOCKER_MULTI_ROLES)}. "
                "coordinator,controller is an alias for coordinator_controller."
            )
    control = list(dict.fromkeys(control))
    others = list(dict.fromkeys(others))
    for singleton in _SINGLETON_ROLES:
        if singleton in others and (control or len(others) > 1):
            raise ValueError(f"{singleton} cannot be combined with other --role values.")
    if len(others) > 1:
        raise ValueError("Use one of prefill, decode, union, kv_store, or kv_conductor per container.")
    control_role = None
    if len(control) == 2:
        control_role = ROLE_COORDINATOR_CONTROLLER
    elif len(control) == 1:
        control_role = control[0]
    other_role = others[0] if others else None
    if not control_role and not other_role:
        raise ValueError("Empty --role.")
    if control_role and other_role:
        raise ValueError(_CONTROL_ENGINE_SPLIT)
    return control_role or other_role


def normalize_docker_role(role: str | None) -> str | None:
    if role is None:
        return None
    compact = "".join(str(role).split())
    if not compact:
        return None
    if compact in _ROLE_ALIASES:
        return _ROLE_ALIASES[compact]
    if compact in DOCKER_MULTI_ROLES:
        return compact
    if "+" in compact:
        raise ValueError(_CONTROL_ENGINE_SPLIT)
    return _compose_role_from_tokens([token for token in compact.split(",") if token])


def role_needs_docker_kv_conductor(role: str | None) -> bool:
    """True when this Docker role co-locates Coordinator (owns motor-kvc)."""
    if not role:
        return False
    try:
        normalized = normalize_docker_role(role)
    except ValueError:
        return False
    return control_role_of(normalized) in ("coordinator", ROLE_COORDINATOR_CONTROLLER)


def docker_kv_conductor_container_name() -> str:
    return DOCKER_KV_CONDUCTOR_NAME


@dataclass
class DockerRuntimeIdentity:
    role: str
    job_name: str
    pod_ip: str
    coordinator_ip: str
    controller_ip: str
    kv_store_ip: str
    host_network: bool
    attach_npu: bool
    kv_conductor_ip: str = ""
    nic_name: str = ""


@dataclass
class EnginePortOverrides:
    node_manager_port: int | None = None
    data_parallel_rpc_port: int | None = None
    kv_port: int | None = None
    base_port: int | None = None

    def specified(self) -> list[str]:
        flags = []
        if self.node_manager_port is not None:
            flags.append("--node-manager-port")
        if self.data_parallel_rpc_port is not None:
            flags.append("--data-parallel-rpc-port")
        if self.kv_port is not None:
            flags.append("--kv-port")
        if self.base_port is not None:
            flags.append("--base-port")
        return flags


def ip_from_nic(nic: str) -> str:
    name = (nic or "").strip()
    if not name or any(ch in name for ch in "/ \\"):
        raise ValueError(f"Invalid --nic-name {nic!r}.")
    try:
        import fcntl
        import struct

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = struct.pack("256s", name.encode("utf-8")[:15])
            info = fcntl.ioctl(sock.fileno(), 0x8915, packed)
        finally:
            sock.close()
        ip = socket.inet_ntoa(info[20:24])
    except (OSError, ImportError, ValueError) as exc:
        raise ValueError(f"Failed to get IPv4 for --nic-name {name!r}.") from exc
    if not ip or ip.startswith("127."):
        raise ValueError(f"--nic-name {name!r} resolved to loopback {ip!r}.")
    return ip


def _canon_ipv4(text: str, flag: str) -> str:
    try:
        return socket.inet_ntoa(socket.inet_aton(text))
    except OSError as exc:
        raise ValueError(f"{flag} {text!r} is not a valid IPv4 address.") from exc


def _require_ip(value: str | None, flag: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{flag} is required.")
    return text


def _probe_config(user_config: dict) -> dict:
    deploy = user_config.get(C.MOTOR_DEPLOY_CONFIG, {})
    if not isinstance(deploy, dict):
        raise TypeError("motor_deploy_config must be an object")
    discovery = deploy.get("service_discovery_config", {})
    if not isinstance(discovery, dict):
        raise TypeError("service_discovery_config must be an object")
    return discovery


def configured_probe_ips(user_config: dict) -> dict[str, list[str]]:
    """Check deployment address/port inputs without importing Motor runtime dependencies."""
    discovery = _probe_config(user_config)
    allowed = {"probe_ips", "probe_interval_seconds", "probe_timeout_seconds", "max_staleness_seconds"}
    if set(discovery) - allowed:
        raise ValueError("Unknown service_discovery_config fields: " + ", ".join(sorted(set(discovery) - allowed)))
    for name in allowed - {"probe_ips"}:
        if name in discovery:
            value = discovery[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(name + " must be a finite positive number")
    candidates = discovery.get("probe_ips", {})
    if not isinstance(candidates, dict):
        raise TypeError("service_discovery_config.probe_ips must be an object")
    normalized = {}
    for service, values in candidates.items():
        if service not in ("controller", "coordinator"):
            raise ValueError("Unknown probe target: " + str(service))
        if not isinstance(values, list) or not values:
            raise ValueError(f"probe_ips.{service} must be a nonempty IP list")
        addresses = []
        for value in values:
            if not isinstance(value, str):
                raise TypeError(f"probe_ips.{service} entries must be IP strings")
            address = ipaddress.ip_address(value)
            if address.is_unspecified or address.is_multicast:
                raise ValueError(f"probe_ips.{service} requires unicast addresses")
            addresses.append(str(address))
        if len(set(addresses)) != len(addresses):
            raise ValueError(f"probe_ips.{service} contains duplicate IP addresses")
        component = user_config.get("motor_" + service + "_config", {})
        api = component.get("api_config", {}) if isinstance(component, dict) else {}
        port_name = "controller_api_port" if service == "controller" else "coordinator_api_mgmt_port"
        ports = [port_name]
        if isinstance(api, dict) and service == "coordinator" and "coordinator_obs_port" in api:
            ports.append("coordinator_obs_port")
        for name in ports:
            port = api.get(name) if isinstance(api, dict) else None
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError(f"Probe target {service} requires an explicit valid api_config.{name}")
        if service == "coordinator":
            allocator = component.get("port_allocator_config", {})
            if not isinstance(allocator, dict) or allocator.get("enable") is not False:
                raise ValueError("Coordinator probe targets require port_allocator_config.enable=false")
        normalized[service] = addresses
    return normalized


def resolve_probe_inputs(
    user_config: dict,
    *,
    controller_ip: str | None = None,
    coordinator_ip: str | None = None,
    controller_probe_ips: str | None = None,
    coordinator_probe_ips: str | None = None,
) -> tuple[dict, dict[str, list[str]]]:
    """Merge explicit CLI candidates into a copy, rejecting duplicate address sources."""
    discovery = _probe_config(user_config)
    candidates = discovery.get("probe_ips", {})
    if not isinstance(candidates, dict):
        raise TypeError("service_discovery_config.probe_ips must be an object")
    additions = {}
    for service, direct_ip, cli_ips in (
        ("controller", controller_ip, controller_probe_ips),
        ("coordinator", coordinator_ip, coordinator_probe_ips),
    ):
        if direct_ip is not None and (cli_ips is not None or service in candidates):
            raise ValueError(f"--{service}-ip cannot be combined with probe IPs for {service}")
        if cli_ips is not None:
            if service in candidates:
                raise ValueError(f"--{service}-probe-ips conflicts with JSON probe_ips.{service}")
            values = [value.strip() for value in cli_ips.split(",")]
            if not all(values):
                raise ValueError(f"--{service}-probe-ips must be a nonempty comma-separated IP list")
            additions[service] = values
    resolved = copy.deepcopy(user_config)
    if additions:
        merged = resolved.setdefault(C.MOTOR_DEPLOY_CONFIG, {}).setdefault("service_discovery_config", {})
        merged.setdefault("probe_ips", {}).update(additions)
    return resolved, configured_probe_ips(resolved)


def require_pod_ip_and_nic(pod_ip: str | None, nic_name: str | None) -> tuple[str, str]:
    missing = []
    ip = (pod_ip or "").strip()
    nic = (nic_name or "").strip()
    if not ip:
        missing.append("--pod-ip")
    if not nic:
        missing.append("--nic-name")
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        raise ValueError(f"{' and '.join(missing)} {verb} required.")
    if any(ch in nic for ch in "/ \\"):
        raise ValueError(f"Invalid --nic-name {nic!r}.")
    ip = _canon_ipv4(ip, "--pod-ip")
    if ip.startswith("127."):
        raise ValueError(f"--pod-ip {ip!r} is loopback.")
    nic_ip = ip_from_nic(nic)
    if nic_ip != ip:
        raise ValueError(f"--pod-ip {ip!r} is not the IPv4 of --nic-name {nic!r} ({nic_ip}).")
    return ip, nic


def resolve_runtime_identity(
    probe_ips: dict[str, list[str]],
    *,
    role: str | None,
    job_name: str | None,
    pod_ip: str | None,
    coordinator_ip: str | None,
    controller_ip: str | None,
    kv_store_ip: str | None,
    kv_store_enabled: bool,
    nic_name: str | None = None,
    kv_conductor_ip: str | None = None,
    kv_conductor_enabled: bool = False,
    infer_sidecar_ips: bool = True,
    user_config: dict | None = None,
) -> DockerRuntimeIdentity | None:
    if role is not None:
        role = normalize_docker_role(role)
    if role == ROLE_RENDER:
        if (job_name or "").strip():
            raise ValueError("--instance-name is not used for --role render.")
        return DockerRuntimeIdentity(
            role=ROLE_RENDER,
            job_name="",
            pod_ip=(pod_ip or "").strip(),
            coordinator_ip="",
            controller_ip="",
            kv_store_ip="",
            host_network=True,
            attach_npu=False,
            nic_name=(nic_name or "").strip(),
        )

    if role == ROLE_CCAE_REPORTER:
        # Independent service: no NPU and no HCCL, it only dials Controller and
        # Coordinator, which may live on another server.
        if not ccae_reporter_enabled(user_config):
            raise ValueError(
                f"--role {role} requires north_config.name == {C.CCAE_REPORTER_NORTH_NAME!r} "
                "in user_config.json; the CCAE Reporter container is not deployed by default."
            )
        if (job_name or "").strip():
            raise ValueError(f"--instance-name is not used for --role {role}.")
        if (kv_store_ip or "").strip():
            raise ValueError(f"--kv-store-ip is not used for --role {role}.")
        pod_ip_text = (pod_ip or "").strip()
        if pod_ip_text:
            _canon_ipv4(pod_ip_text, "--pod-ip")
            if pod_ip_text.startswith("127."):
                raise ValueError(f"--pod-ip {pod_ip_text!r} is loopback.")
        resolved_coord = (coordinator_ip or "").strip()
        resolved_ctrl = (controller_ip or "").strip()
        if "coordinator" not in probe_ips:
            resolved_coord = _require_ip(resolved_coord, "--coordinator-ip")
        if "controller" not in probe_ips:
            resolved_ctrl = _require_ip(resolved_ctrl, "--controller-ip")
        return DockerRuntimeIdentity(
            role=role,
            job_name="",
            pod_ip=pod_ip_text,
            coordinator_ip=resolved_coord,
            controller_ip=resolved_ctrl,
            kv_store_ip="",
            host_network=True,
            attach_npu=False,
            nic_name=(nic_name or "").strip(),
        )

    resolved_pod_ip, resolved_nic = require_pod_ip_and_nic(pod_ip, nic_name)
    if not role:
        extra = [
            ("--instance-name", job_name),
            ("--coordinator-ip", coordinator_ip),
            ("--controller-ip", controller_ip),
            ("--kv-store-ip", kv_store_ip),
            ("--kv-conductor-ip", kv_conductor_ip),
        ]
        unexpected = [flag for flag, value in extra if value]
        if unexpected:
            raise ValueError(f"{', '.join(unexpected)} is only valid together with --role.")
        return None

    if not is_supported_docker_role(role):
        raise ValueError(f"Unknown --role '{role}'. Valid: {', '.join(DOCKER_MULTI_ROLES)}.")
    resolved_job = (job_name or "").strip()
    resolved_coord = (coordinator_ip or "").strip()
    resolved_ctrl = (controller_ip or "").strip()
    resolved_kvs = (kv_store_ip or "").strip()
    resolved_kvc = (kv_conductor_ip or "").strip()
    control, engine = split_docker_role(role)
    has_engine = engine in ENGINE_ROLES

    if has_engine:
        if not resolved_job:
            raise ValueError(f"--instance-name is required for --role {role}.")
    elif resolved_job:
        raise ValueError(f"--instance-name is not used for --role {role}.")

    if control == "coordinator":
        resolved_coord = resolved_coord or ("" if "coordinator" in probe_ips else resolved_pod_ip)
        targets = {"controller": resolved_ctrl}
    elif control == "controller":
        resolved_ctrl = resolved_ctrl or ("" if "controller" in probe_ips else resolved_pod_ip)
        targets = {"coordinator": resolved_coord}
    elif control == ROLE_COORDINATOR_CONTROLLER:
        resolved_coord = resolved_coord or ("" if "coordinator" in probe_ips else resolved_pod_ip)
        resolved_ctrl = resolved_ctrl or ("" if "controller" in probe_ips else resolved_pod_ip)
        targets = {"controller": resolved_ctrl, "coordinator": resolved_coord}
    else:
        targets = {"controller": resolved_ctrl, "coordinator": resolved_coord}
    for service, address in targets.items():
        if service not in probe_ips:
            _require_ip(address, f"--{service}-ip")

    if kv_store_enabled:
        if engine == "kv_store":
            resolved_kvs = resolved_kvs or resolved_pod_ip
        else:
            resolved_kvs = _require_ip(resolved_kvs, "--kv-store-ip")
    elif resolved_kvs:
        raise ValueError("--kv-store-ip was set but KV Cache Store is disabled in user_config.")

    if kv_conductor_enabled:
        if engine == ROLE_KV_CONDUCTOR:
            resolved_kvc = resolved_kvc or resolved_pod_ip
        elif not resolved_kvc and infer_sidecar_ips and control in ("coordinator", ROLE_COORDINATOR_CONTROLLER):
            resolved_kvc = resolved_pod_ip
        elif not resolved_kvc and infer_sidecar_ips:
            resolved_kvc = resolved_coord
            if not resolved_kvc:
                raise ValueError("--kv-conductor-ip is required when it cannot be inferred from --coordinator-ip.")
        elif not resolved_kvc:
            raise ValueError(
                "--kv-conductor-ip is required when KV Conductor is enabled. "
                "Container deploy does not assume where the user created motor-kvc."
            )
    elif resolved_kvc:
        raise ValueError("--kv-conductor-ip was set but kv_conductor_config.http_server_port is missing.")

    return DockerRuntimeIdentity(
        role=role,
        job_name=resolved_job,
        pod_ip=resolved_pod_ip,
        coordinator_ip=resolved_coord,
        controller_ip=resolved_ctrl,
        kv_store_ip=resolved_kvs,
        host_network=True,
        attach_npu=has_engine,
        kv_conductor_ip=resolved_kvc,
        nic_name=resolved_nic,
    )


def engine_port_overrides_from_args(args) -> EnginePortOverrides:
    return EnginePortOverrides(
        node_manager_port=getattr(args, "node_manager_port", None),
        data_parallel_rpc_port=getattr(args, "data_parallel_rpc_port", None),
        kv_port=getattr(args, "kv_port", None),
        base_port=getattr(args, "base_port", None),
    )


# 如果传入了端口避让，那必须是运行推理引擎，否则报错
def validate_engine_port_overrides(identity: DockerRuntimeIdentity | None, overrides: EnginePortOverrides) -> None:
    flags = overrides.specified()
    if not flags:
        return
    if identity is None or engine_role_of(identity.role) not in ENGINE_ROLES:
        raise ValueError(f"{', '.join(flags)} is only valid with --role prefill, decode, or union.")


def _tcp_port(value: int, flag: str, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if value < minimum or value > 65535:
        lo = "0" if allow_zero else "1"
        raise ValueError(f"{flag} must be in range {lo}-65535 (got {value}).")
    return value


def _set_preserving_type(mapping: dict, key: str, port: int) -> None:
    existing = mapping.get(key)
    mapping[key] = str(port) if isinstance(existing, str) else port


def _ensure_dict(parent: dict, key: str) -> dict:
    current = parent.get(key)
    if not isinstance(current, dict):
        current = {}
        parent[key] = current
    return current


def _apply_kv_port(engine_config: dict, port: int) -> None:
    kv = engine_config.get(C.KV_TRANSFER_CONFIG)
    if not isinstance(kv, dict):
        raise ValueError("--kv-port requires engine_config.kv_transfer_config in user_config.json.")
    extra = kv.get("kv_connector_extra_config")
    connectors = extra.get("connectors") if isinstance(extra, dict) else None
    connector0 = (
        connectors[0] if isinstance(connectors, list) and connectors and isinstance(connectors[0], dict) else None
    )
    existing = kv.get("kv_port")
    if existing is None and connector0 is not None:
        existing = connector0.get("kv_port")
    kv["kv_port"] = str(port) if isinstance(existing, str) else port
    if connector0 is not None:
        _set_preserving_type(connector0, "kv_port", port)


def apply_engine_port_overrides(user_config: dict, role: str, overrides: EnginePortOverrides) -> None:
    if not overrides.specified():
        return
    section_key = _ENGINE_SECTION.get(engine_role_of(role) or role)
    if not section_key:
        raise ValueError(f"--role {role} has no engine section for port overrides.")
    section = user_config.get(section_key)
    if not isinstance(section, dict):
        raise ValueError(f"{section_key} is missing; cannot apply engine port overrides.")

    if overrides.node_manager_port is not None:
        port = _tcp_port(overrides.node_manager_port, "--node-manager-port")
        nm = _ensure_dict(section, C.MOTOR_NODEMANAGER_CONFIG)
        api = _ensure_dict(nm, "api_config")
        api["node_manager_port"] = port

    if overrides.base_port is not None:
        port = _tcp_port(overrides.base_port, "--base-port", allow_zero=True)
        nm = _ensure_dict(section, C.MOTOR_NODEMANAGER_CONFIG)
        endpoint = _ensure_dict(nm, "endpoint_config")
        endpoint["base_port"] = port

    if overrides.data_parallel_rpc_port is not None:
        port = _tcp_port(overrides.data_parallel_rpc_port, "--data-parallel-rpc-port")
        engine_config = _ensure_dict(section, C.ENGINE_CONFIG)
        engine_config["data_parallel_rpc_port"] = port
        if "data-parallel-rpc-port" in engine_config:
            engine_config["data-parallel-rpc-port"] = port

    if overrides.kv_port is not None:
        port = _tcp_port(overrides.kv_port, "--kv-port")
        engine_config = _ensure_dict(section, C.ENGINE_CONFIG)
        _apply_kv_port(engine_config, port)


_DEFAULT_NODE_MANAGER_PORT = 1026
_DEFAULT_BASE_PORT = 10000
_DEFAULT_DP_RPC_PORT = 9000


def _host_listen_port(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    if port < 1 or port > 65535:
        return None
    return port


def _read_kv_port(engine_config: dict) -> int | None:
    kv = engine_config.get(C.KV_TRANSFER_CONFIG)
    if not isinstance(kv, dict):
        return None
    extra = kv.get("kv_connector_extra_config")
    connectors = extra.get("connectors") if isinstance(extra, dict) else None
    connector0 = (
        connectors[0] if isinstance(connectors, list) and connectors and isinstance(connectors[0], dict) else None
    )
    value = kv.get("kv_port")
    if value is None and connector0 is not None:
        value = connector0.get("kv_port")
    return _host_listen_port(value)


def _enable_multi_endpoints(section: dict) -> bool:
    if "enable_multi_endpoints" in section:
        return bool(section["enable_multi_endpoints"])
    cfg = section.get(C.ENGINE_CONFIG)
    if isinstance(cfg, dict) and "enable_multi_endpoints" in cfg:
        return bool(cfg["enable_multi_endpoints"])
    return True


_ENGINE_POD_NUM_KEY = {
    "prefill": C.SINGER_P_INSTANCES_NUM,
    "decode": C.SINGER_D_INSTANCES_NUM,
    "union": C.SINGLE_HYBRID_INSTANCE_POD_NUM,
}
_ENGINE_POD_NPU_KEY = {
    "prefill": C.P_POD_NPU_NUM,
    "decode": C.D_POD_NPU_NUM,
    "union": C.HYBRID_POD_NPU_NUM,
}


def _require_positive_int(value, field_name: str) -> int:
    if value in (None, ""):
        raise ValueError(f"{field_name} is required.")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a positive integer.") from exc
    if number <= 0:
        raise ValueError(f"{field_name} must be a positive integer.")
    return number


def _first_present_value(cfg: dict, *keys):
    for key in keys:
        if key in cfg and cfg[key] not in (None, ""):
            return cfg[key]
    return None


def _engine_section(user_config: dict, role: str | None) -> dict | None:
    engine_role = engine_role_of(role) or role
    section_key = _ENGINE_SECTION.get(engine_role) if engine_role else None
    section = user_config.get(section_key) if section_key else None
    return section if isinstance(section, dict) else None


def _engine_parallel_sizes(section: dict) -> tuple[int, int, int]:
    cfg = _engine_config_normalized(section)
    dp_raw = _first_present_value(cfg, "data_parallel_size", "dp_size")
    tp_raw = _first_present_value(cfg, "tensor_parallel_size", "tp_size")
    if dp_raw is None:
        raise ValueError("engine_config.data_parallel_size is required.")
    if tp_raw is None:
        raise ValueError("engine_config.tensor_parallel_size is required.")
    dp = _require_positive_int(dp_raw, "engine_config.data_parallel_size")
    tp = _require_positive_int(tp_raw, "engine_config.tensor_parallel_size")
    pp_raw = _first_present_value(cfg, "pipeline_parallel_size", "pp_size")
    pp = 1 if pp_raw is None else _require_positive_int(pp_raw, "engine_config.pipeline_parallel_size")
    return dp, tp, pp


def _require_instance_pod_num(user_config: dict, engine_role: str) -> int:
    key = _ENGINE_POD_NUM_KEY.get(engine_role)
    if not key:
        raise ValueError(f"unknown engine role {engine_role}")
    deploy = user_config.get(C.MOTOR_DEPLOY_CONFIG) or {}
    if key not in deploy:
        raise ValueError(f"motor_deploy_config.{key} is required.")
    return _require_positive_int(deploy.get(key), f"motor_deploy_config.{key}")


def _require_pod_npu_num(user_config: dict, engine_role: str) -> int:
    key = _ENGINE_POD_NPU_KEY.get(engine_role)
    if not key:
        raise ValueError(f"unknown engine role {engine_role}")
    deploy = user_config.get(C.MOTOR_DEPLOY_CONFIG) or {}
    if key not in deploy:
        raise ValueError(f"motor_deploy_config.{key} is required.")
    return _require_positive_int(deploy.get(key), f"motor_deploy_config.{key}")


def validate_role_pod_layout(user_config: dict, engine_role: str) -> int:
    """Allow pod_num × pod_npu >= dp × tp × pp. Return NPUs for this container."""
    section = _engine_section(user_config, engine_role)
    if section is None:
        raise ValueError(f"{engine_role} has no engine section to derive NPU count.")
    pod_num = _require_instance_pod_num(user_config, engine_role)
    pod_npu = _require_pod_npu_num(user_config, engine_role)
    dp, tp, pp = _engine_parallel_sizes(section)
    left = pod_num * pod_npu
    right = dp * tp * pp
    if left < right:
        raise ValueError(
            f"{engine_role}: {pod_num} containers × {pod_npu} NPUs = {left}, "
            f"which is less than data_parallel_size×tensor_parallel_size×pipeline_parallel_size "
            f"= {dp}×{tp}×{pp} = {right}."
        )
    return pod_npu


def validate_pod_layouts(user_config: dict) -> None:
    deploy = user_config.get(C.MOTOR_DEPLOY_CONFIG) or {}
    if not isinstance(deploy, dict):
        return
    if C.HYBRID_INSTANCES_NUM in deploy:
        validate_role_pod_layout(user_config, "union")
        return
    if C.MOTOR_ENGINE_PREFILL_CONFIG in user_config:
        validate_role_pod_layout(user_config, "prefill")
    if C.MOTOR_ENGINE_DECODE_CONFIG in user_config:
        validate_role_pod_layout(user_config, "decode")


def container_npu_count(user_config: dict, role: str | None) -> int:
    """NPUs this container must attach after pod-layout validation."""
    if not (role and engine_role_of(role)):
        return required_visible_device_count(user_config)
    return validate_role_pod_layout(user_config, engine_role_of(role))


def _instance_endpoint_num(user_config: dict, section: dict, engine_role: str) -> int:
    """Match NodeManager._generate_endpoint_ports for this instance."""
    nm = section.get(C.MOTOR_NODEMANAGER_CONFIG)
    endpoint = nm.get("endpoint_config") if isinstance(nm, dict) else None
    if isinstance(endpoint, dict) and endpoint.get("endpoint_num") not in (None, ""):
        try:
            n = int(endpoint["endpoint_num"])
            if n > 0:
                return n
        except (TypeError, ValueError):
            pass
    if not _enable_multi_endpoints(section):
        return 1
    try:
        cfg = _engine_config_normalized(section)
        dp = max(1, int(cfg.get("data_parallel_size") or cfg.get("dp_size") or 1))
        tp = max(1, int(cfg.get("tensor_parallel_size") or cfg.get("tp_size") or 1))
        pp = max(1, int(cfg.get("pipeline_parallel_size") or cfg.get("pp_size") or 1))
        pcp = max(1, int(cfg.get("prefill_context_parallel_size") or 1))
        devices_per_dp = tp * pp * pcp
        device_num = _require_pod_npu_num(user_config, engine_role)
    except (TypeError, ValueError):
        return 1
    if devices_per_dp < 1 or device_num < devices_per_dp:
        return 1
    return max(1, min(dp, device_num // devices_per_dp))


def collect_engine_listen_ports(user_config: dict, role: str) -> list[tuple[str, int]]:
    """Ports this engine instance binds on host network after CLI overrides.

    Aligns with NodeManager defaults/service_ports and vLLM-Ascend Mooncake
    handshake ports: kv_port .. kv_port+pod_npu-1.
    """
    engine_role = engine_role_of(role) or role
    section = _engine_section(user_config, role)
    if not isinstance(section, dict):
        return []

    ports: list[tuple[str, int]] = []
    seen: set[int] = set()

    def add(label: str, port: int | None) -> None:
        if port is None or port in seen:
            return
        seen.add(port)
        ports.append((label, port))

    nm = section.get(C.MOTOR_NODEMANAGER_CONFIG)
    api = nm.get("api_config") if isinstance(nm, dict) else None
    endpoint = nm.get("endpoint_config") if isinstance(nm, dict) else None
    engine_config = section.get(C.ENGINE_CONFIG)
    if not isinstance(engine_config, dict):
        engine_config = {}

    nm_port = _host_listen_port((api or {}).get("node_manager_port"))
    add("node-manager", nm_port if nm_port is not None else _DEFAULT_NODE_MANAGER_PORT)

    dp_rpc = engine_config.get("data_parallel_rpc_port")
    if dp_rpc is None:
        dp_rpc = engine_config.get("data-parallel-rpc-port")
    parsed_rpc = _host_listen_port(dp_rpc)
    add("data-parallel-rpc", parsed_rpc if parsed_rpc is not None else _DEFAULT_DP_RPC_PORT)

    base = _host_listen_port((endpoint or {}).get("base_port"))
    if base is None and (not isinstance(endpoint, dict) or "base_port" not in endpoint):
        base = _DEFAULT_BASE_PORT
    if base is not None:
        for i in range(_instance_endpoint_num(user_config, section, engine_role)):
            add(f"engine-service[{i}]", _host_listen_port(base + i * 2))
            add(f"engine-mgmt[{i}]", _host_listen_port(base + i * 2 + 1))

    kv_port = _read_kv_port(engine_config)
    if kv_port is not None:
        try:
            n_cards = max(1, _require_pod_npu_num(user_config, engine_role))
        except ValueError:
            n_cards = 1
        for i in range(n_cards):
            add(f"kv[{i}]", _host_listen_port(kv_port + i))

    return ports


def attached_npu_count(devices_arg: str | None, hardware_type: str, *, template_fallback: bool) -> int | None:
    raw = (devices_arg or "").strip() or (os.environ.get("ASCEND_VISIBLE_DEVICES") or "").strip()
    if raw:
        return len(parse_visible_device_ids(raw))
    if template_fallback:
        return npu_docker_card_count(hardware_type)
    return None


def validate_attached_npu_count(
    user_config: dict,
    role: str | None,
    *,
    devices_arg: str | None,
    hardware_type: str,
    template_fallback: bool,
) -> None:
    """Require attached NPUs to match this container's *_pod_npu_num."""
    if role and engine_role_of(role) is None:
        return
    expected = container_npu_count(user_config, role)
    got = attached_npu_count(devices_arg, hardware_type, template_fallback=template_fallback)
    # Allow attaching more NPUs than *_pod_npu_num (e.g. same-host UBG/ub_rtp needs
    # all cards mounted while ASCEND_RT_VISIBLE_DEVICES limits compute to pod size).
    if got is None or got == expected or (isinstance(got, int) and got >= expected):
        return
    if (devices_arg or "").strip():
        source = "--devices"
    elif (os.environ.get("ASCEND_VISIBLE_DEVICES") or "").strip():
        source = "ASCEND_VISIBLE_DEVICES"
    else:
        source = "docker-run NPU template"
    raise ValueError(
        f"{source} attaches {got} NPU(s), but this container needs at least {expected} "
        f"(*_pod_npu_num). Pass --devices with >= {expected} card(s)."
    )


def _explicit_config_port(api: dict, key: str) -> int | None:
    if key not in api:
        return None
    value = api[key]
    if value is None or value == "":
        return None
    return int(value)


def docker_controller_ports(user_config: dict) -> tuple[int, int]:
    """Controller ports this Docker deploy will use.

    An explicit ``user_config.json`` value wins. Missing ports become 2026/2027
    on every container, so the engine dials the same address the Controller binds.
    """
    section = user_config.get(C.MOTOR_CONTROLLER_CONFIG) or {}
    api = section.get("api_config") if isinstance(section, dict) else None
    if not isinstance(api, dict):
        api = {}
    ctrl = _explicit_config_port(api, "controller_api_port")
    obs = _explicit_config_port(api, "observability_api_port")
    return (
        DOCKER_CONTROLLER_API_PORT if ctrl is None else ctrl,
        DOCKER_CONTROLLER_OBS_PORT if obs is None else obs,
    )


def apply_render_endpoint_host(user_config: dict, host: str) -> None:
    """Point Coordinator at the Render address the user supplied with --render-ip."""
    coordinator = user_config.get(C.MOTOR_COORDINATOR_CONFIG)
    if not isinstance(coordinator, dict):
        coordinator = {}
        user_config[C.MOTOR_COORDINATOR_CONFIG] = coordinator
    render = coordinator.get(C.RENDER_CONFIG)
    if not isinstance(render, dict):
        render = {}
        coordinator[C.RENDER_CONFIG] = render
    endpoint = render.get("endpoint")
    if not isinstance(endpoint, dict):
        endpoint = {}
        render["endpoint"] = endpoint
    endpoint["host"] = host


def apply_docker_controller_port_defaults(user_config: dict) -> bool:
    """Write 2026/2027 into a config copy when the user left those keys unset."""
    section = user_config.get(C.MOTOR_CONTROLLER_CONFIG)
    if not isinstance(section, dict):
        section = {}
        user_config[C.MOTOR_CONTROLLER_CONFIG] = section
    api = section.get("api_config")
    if not isinstance(api, dict):
        api = {}
        section["api_config"] = api
    filled = []
    if _explicit_config_port(api, "controller_api_port") is None:
        api["controller_api_port"] = DOCKER_CONTROLLER_API_PORT
        filled.append("controller_api_port=%s" % DOCKER_CONTROLLER_API_PORT)
    if _explicit_config_port(api, "observability_api_port") is None:
        api["observability_api_port"] = DOCKER_CONTROLLER_OBS_PORT
        filled.append("observability_api_port=%s" % DOCKER_CONTROLLER_OBS_PORT)
    if not filled:
        return False
    logger.info("Docker controller ports left unset; using %s.", ", ".join(filled))
    return True


def prepare_configmap(
    deployer_dir: str,
    configmap_path: str,
    user_config_path: str,
    env_config_path: str,
    *,
    role: str | None = None,
    engine_ports: EnginePortOverrides | None = None,
    render_host: str | None = None,
    container_name: str = "",
    discovery_config: dict | None = None,
) -> None:
    def apply_docker_overrides(dest_user_config) -> None:
        # Path initialization consumes this prefix only for engine roles.
        log_subpath = container_name or socket.gethostname()
        env_path = dest_user_config.parent / "env.json"
        environment = read_json(str(env_path))
        environment.setdefault(C.MOTOR_COMMON_ENV, {})["COMPUTE_UNIT_LOG_SUBPATH"] = log_subpath
        with env_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(environment, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        with dest_user_config.open(encoding="utf-8") as handle:
            copied = json.load(handle)
        if not isinstance(copied, dict):
            return
        changed = apply_docker_controller_port_defaults(copied)
        if render_host:
            apply_render_endpoint_host(copied, render_host)
            changed = True
        if discovery_config is not None:
            copied.setdefault(C.MOTOR_DEPLOY_CONFIG, {})["service_discovery_config"] = copy.deepcopy(discovery_config)
            changed = True
        if role and engine_ports and engine_ports.specified():
            apply_engine_port_overrides(copied, role, engine_ports)
            changed = True
        if not changed:
            return
        with dest_user_config.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(copied, handle, indent=2, ensure_ascii=False)
            handle.write("\n")

    prepare_rendered_local_configmap(
        deployer_dir,
        configmap_path,
        user_config_path,
        env_config_path,
        before_render=apply_docker_overrides,
    )
    logger.info("ConfigMap prepared at %s", configmap_path)


def ensure_docker_render_sidecar(main_container_name: str, user_config: dict, role: str | None) -> str | None:
    """Create a host-network Render sibling container when Docker-only needs it.

    Mirrors K8s ``configure_render_sidecar``: a second container named
    ``{main}-vllm-render``, sharing host network so Coordinator still uses
    ``127.0.0.1:<port>``. Returns the Render container name, or ``None``.
    """
    from lib.generator.render import (
        build_docker_render_run_argv,
        docker_render_container_name,
        resolve_render_image,
        role_needs_docker_render,
    )

    if not role_needs_docker_render(role) or not is_render_enabled(user_config):
        return None
    if not docker_available():
        raise ValueError("docker is not available on this host; cannot create Render sidecar container.")

    name = docker_render_container_name(main_container_name)
    if container_exists(name):
        logger.info(
            "Render container %s already exists; leaving it as-is. "
            "If Render is not running, docker exec -it %s bash and "
            "python3 docker_deploy.py --start --role render --config_dir <dir>.",
            name,
            name,
        )
        return name

    image, _use_cpu = resolve_render_image(user_config)
    if not image_exists(image):
        raise ValueError(f"Render image not found locally: {image} (docker image inspect failed).")

    argv = build_docker_render_run_argv(name, user_config)
    if not argv:
        return None

    logger.info("Creating Docker Render sidecar container %s (image=%s)", name, image)
    result = subprocess.run(argv, capture_output=True, text=True, check=False)  # nosec B603
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ValueError(f"Failed to create Render container '{name}': {detail}")
    cid = (result.stdout or "").strip()
    logger.info("Render sidecar created: %s (%s)", name, cid[:12] if cid else "ok")
    return name


def start_devices_marker(devices: str | None) -> str:
    """Canonical MOTOR_START_DEVICES value, same string as start_motor.sh export.

    Empty when ``devices`` is omitted. Used both in the generated script and in
    the docker_deploy parent so --start cleanup can tell this instance from a
    sibling in the same container.
    """
    raw = (devices or "").strip()
    if not raw:
        return ""
    return ",".join(str(device_id) for device_id in parse_visible_device_ids(raw))


def isolate_start_devices(role: str | None, devices: str | None) -> str:
    """Marker for in-container engine --start --devices; empty for control roles."""
    if engine_role_of(role) is None:
        return ""
    return start_devices_marker(devices)


def _device_env_lines(devices: str | None) -> list[str]:
    visible = start_devices_marker(devices)
    if not visible:
        return []
    attached = os.environ.get(C.A5_DOCKER_PHYSICAL_IDS_ENV)
    runtime_visible = visible
    if attached:
        physical_ids = attached.split(",")
        try:
            runtime_ids = sorted(physical_ids.index(card) for card in visible.split(","))
            runtime_visible = ",".join(map(str, runtime_ids))
        except ValueError as exc:
            raise ValueError(f"--devices {visible} must be a subset of the attached A5 cards ({attached}).") from exc
    return [
        f'export ASCEND_VISIBLE_DEVICES="{visible}"',
        f'export ASCEND_RT_VISIBLE_DEVICES="{runtime_visible}"',
        # Only --start --devices sets this. Host one-click inner --start does not
        # forward --devices, so NodeManager keeps slicing logical 0,1.
        f'export MOTOR_START_DEVICES="{visible}"',
    ]


def render_start_motor_sh(
    params: DockerDeployParams,
    configmap_path: str,
    identity: DockerRuntimeIdentity | None = None,
    nic_name: str | None = None,
    pod_ip: str | None = None,
    deployer_dir: str | None = None,
    container_name: str | None = None,
    devices: str | None = None,
) -> str:
    role = identity.role if identity else C.ROLE_SINGLE_CONTAINER
    kv_env = dict(params.kv_store_env)
    if identity is not None and params.kv_store_enabled:
        kv_env[C.ENV_KVS_MASTER_SERVICE] = identity.kv_store_ip
    if identity is not None and params.kv_conductor_enabled:
        kv_env[C.ENV_KV_CONDUCTOR_SERVICE] = identity.kv_conductor_ip
        if identity.role == ROLE_KV_CONDUCTOR:
            kv_env["KV_CONDUCTOR_PORT"] = str(params.kv_conductor_port)
    isolate = engine_role_of(role) is not None and bool((devices or "").strip())
    config_path = in_place_config_path(
        container_name,
        identity.job_name if identity is not None else None,
        isolate=isolate,
    )
    lines = [
        "#!/bin/bash",
        "set -e",
        "",
        f'export CONFIGMAP_PATH="{configmap_path}"',
        f'export CONFIG_PATH="{config_path}"',
        f"export ROLE={role}",
    ]
    if role == ROLE_RENDER:
        if deployer_dir:
            lines.append(f'export MOTOR_DEPLOYER_DIR="{os.path.abspath(deployer_dir)}"')
        lines.extend(
            [
                "",
                'mkdir -p "$CONFIG_PATH"',
                'source "$CONFIGMAP_PATH/boot.sh"',
                "",
            ]
        )
        return "\n".join(lines)

    if role == ROLE_CCAE_REPORTER:
        # Reporter is a pure client: no HCCL / NIC / NPU setup, only the
        # Controller and Coordinator endpoints from the runtime contract.
        if identity is not None:
            # Probe mode leaves the host unset so the Reporter process can follow
            # service_discovery_config.probe_ips, matching the other Docker roles.
            if "controller" not in params.probe_ips:
                lines.append(f'export {C.ENV_CONTROLLER_SERVICE_HOST}="{identity.controller_ip}"')
            lines.extend(
                [
                    f'export {C.ENV_CONTROLLER_API_PORT}="{params.controller_api_port}"',
                    f'export {C.ENV_CONTROLLER_OBS_PORT}="{params.controller_obs_port}"',
                ]
            )
            if "coordinator" not in params.probe_ips:
                lines.append(f'export {C.ENV_COORDINATOR_SERVICE_HOST}="{identity.coordinator_ip}"')
            lines.extend(
                [
                    f'export {C.ENV_COORDINATOR_MGMT_PORT}="{params.coordinator_mgmt_port}"',
                    f'export {C.ENV_COORDINATOR_OBS_PORT}="{params.obs_container_port}"',
                    f'export {C.ENV_CCAE_REPORTER_LOG_UPLOAD}="{C.CCAE_REPORTER_LOG_UPLOAD_DISABLED}"',
                ]
            )
            if identity.pod_ip:
                lines.extend(
                    [
                        f'export POD_IP="{identity.pod_ip}"',
                        f'export HOST_IP="{identity.pod_ip}"',
                    ]
                )
        lines.extend(
            [
                "",
                'mkdir -p "$CONFIG_PATH"',
                'source "$CONFIGMAP_PATH/boot.sh"',
                "",
            ]
        )
        return "\n".join(lines)

    ip, nic = require_pod_ip_and_nic(
        identity.pod_ip if identity is not None else pod_ip,
        nic_name or (identity.nic_name if identity is not None else None),
    )
    if identity is None and params.kv_store_enabled and str(kv_env.get(C.ENV_KV_STORE_EXTERNAL, "0")) != "1":
        # Coordinator is already running when the role script used to rewrite this.
        # Pool registration resolves tcp://*:port with KVS_MASTER_SERVICE, so the
        # start script has to publish the pod IP. Leave an external master alone.
        if kv_env.get(C.ENV_KVS_MASTER_SERVICE, "") in ("", _DEFAULT_KVS_MASTER_SERVICE):
            kv_env[C.ENV_KVS_MASTER_SERVICE] = ip
    if identity is None and params.kv_conductor_enabled:
        # Single container runs the conductor as a local process, so it is reachable on
        # the pod IP instead of a k8s Service name. KV_CONDUCTOR_PORT doubles as the
        # switch that makes the single-container script start it.
        kv_env[C.ENV_KV_CONDUCTOR_SERVICE] = ip
        kv_env["KV_CONDUCTOR_PORT"] = str(params.kv_conductor_port)
    # RENDER_PORT is the switch the single-container script uses to start vLLM
    # Render in this process. K8s leaves it unset and keeps the sidecar container.
    render_env: list[str] = []
    if identity is None and params.render_enabled:
        render_env.append(f'export RENDER_PORT="{params.render_port}"')
        if deployer_dir:
            render_env.append(f'export MOTOR_DEPLOYER_DIR="{os.path.abspath(deployer_dir)}"')
    lines = [
        "#!/bin/bash",
        "set -e",
        "",
        f'export CONFIGMAP_PATH="{configmap_path}"',
        f'export CONFIG_PATH="{config_path}"',
        f"export ROLE={role}",
    ]
    if identity is not None:
        lines.extend(
            [
                f'export JOB_NAME="{identity.job_name}"',
                f'export POD_IP="{ip}"',
                f'export COORDINATOR_SERVICE="{identity.coordinator_ip}"',
                f'export CONTROLLER_SERVICE="{identity.controller_ip}"',
            ]
        )
    else:
        lines.append(f'export POD_IP="{ip}"')
    lines.extend(
        [
            f'export HCCL_IF_IP="{ip}"',
            f'export GLOO_SOCKET_IFNAME="{nic}"',
            f'export TP_SOCKET_IFNAME="{nic}"',
            f'export HCCL_SOCKET_IFNAME="{nic}"',
        ]
    )
    lines.extend(
        [
            "",
        ]
    )
    for key, value in kv_env.items():
        lines.append(f'export {key}="{value}"')
    lines.extend(render_env)
    lines.extend(_device_env_lines(devices if isolate else None))
    lines.extend(
        [
            "",
            'mkdir -p "$CONFIG_PATH"',
            'source "$CONFIGMAP_PATH/boot.sh"',
            "",
        ]
    )
    return "\n".join(lines)


def infer_endpoint(params: DockerDeployParams, identity: DockerRuntimeIdentity | None = None) -> str | None:
    """Return the direct-mode fixed URL; probe discovery does not provide an ingress."""
    if "coordinator" in params.probe_ips:
        return None
    if identity is not None:
        return f"http://{identity.coordinator_ip}:{params.infer_container_port}/v1/chat/completions"
    return f"http://<host-ip>:{params.infer_host_port}/v1/chat/completions"


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", port))
            return False
        except OSError:
            return True


def describe_port_holder(port: int) -> str:
    for cmd in (["ss", "-ltnp"], ["netstat", "-ltnp"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, check=False).stdout
        except FileNotFoundError:
            continue
        for line in out.splitlines():
            if f":{port} " in line or f":{port}\t" in line:
                return line.strip()
    return ""


def _docker(*args: str, check: bool = False, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(  # nosec B607
        ["docker", *args], capture_output=capture, text=True, check=check
    )


def docker_available() -> bool:
    try:
        return _docker("version", "--format", "{{.Server.Version}}").returncode == 0
    except FileNotFoundError:
        return False


def image_exists(image: str) -> bool:
    return _docker("image", "inspect", image).returncode == 0


def container_exists(name: str) -> bool:
    try:
        return _docker("inspect", name).returncode == 0
    except FileNotFoundError:
        if not os.path.exists(DOCKER_SOCK):
            return False
        status, _body = _docker_http("GET", f"{_DOCKER_API}/containers/{quote(name)}/json")
        return status == 200


def remove_container(name: str) -> None:
    """Force-remove a container (``docker rm -f``)."""
    result = _docker("rm", "-f", name)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ValueError(f"Failed to remove container '{name}': {detail}")
    logger.info("Removed container %s", name)


DOCKER_SOCK = "/var/run/docker.sock"
_DOCKER_API = "/v1.41"
_RENDER_STOP_TIMEOUT_SEC = 5


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_path: str, timeout: float = 60.0):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = unix_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.unix_path)
        self.sock = sock


def _docker_http(method: str, path: str, timeout: float = 60.0) -> tuple[int, bytes]:
    conn = _UnixHTTPConnection(DOCKER_SOCK, timeout=timeout)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _render_container_present(name: str) -> bool:
    if docker_available():
        return container_exists(name)
    if not os.path.exists(DOCKER_SOCK):
        return False
    status, _body = _docker_http("GET", f"{_DOCKER_API}/containers/{quote(name)}/json")
    return status == 200


def _render_container_op(name: str, op: str) -> None:
    timeout = _RENDER_STOP_TIMEOUT_SEC
    if docker_available():
        result = _docker(op, "-t", str(timeout), name)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise ValueError(f"docker {op} {name} failed: {detail}")
        return
    if not os.path.exists(DOCKER_SOCK):
        raise ValueError("docker is not available; cannot control Render sidecar")
    status, body = _docker_http(
        "POST",
        f"{_DOCKER_API}/containers/{quote(name)}/{op}?t={timeout}",
        timeout=float(timeout) + 15,
    )
    if status in (204, 304):
        return
    raise ValueError(f"docker {op} {name} failed: HTTP {status} {body[:200]!r}")


def take_docker_log_frames(data: bytes) -> tuple[bytes, bytes]:
    """Split a non-TTY Docker logs buffer into payload and an incomplete tail."""
    out = bytearray()
    index = 0
    while index + 8 <= len(data):
        size = int.from_bytes(data[index + 4 : index + 8], "big")
        if size > 16 * 1024 * 1024:
            raise ValueError("docker logs frame too large")
        if index + 8 + size > len(data):
            break
        out += data[index + 8 : index + 8 + size]
        index += 8 + size
    return bytes(out), data[index:]


def decode_docker_log_frames(data: bytes) -> bytes:
    """Strip the 8-byte multiplex headers from a complete non-TTY Docker logs body."""
    payload, _leftover = take_docker_log_frames(data)
    return payload


class RenderLogFollow:
    """Copy one Render container's stdout/stderr into a file for this --start.

    ``since`` is a UNIX timestamp taken before ``docker restart``, so the file
    gets this run and not the container's older history. ``docker logs -f``
    keeps running after the container stops, so ``stop`` closes it.
    """

    def __init__(self, container_name: str, log_path: str, since: str):
        self.container_name = container_name
        self.log_path = log_path
        self.since = since
        self._fh = None
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._conn: http.client.HTTPConnection | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._stopped = False

    def start(self) -> None:
        self._fh = open(self.log_path, "ab")  # noqa: SIM115  # pylint: disable=consider-using-with
        if docker_available():
            self._proc = subprocess.Popen(  # nosec B607  # pylint: disable=consider-using-with
                ["docker", "logs", "-f", "--since", self.since, self.container_name],
                stdout=self._fh,
                stderr=subprocess.STDOUT,
            )
            return
        if not os.path.exists(DOCKER_SOCK):
            self._write(b"docker is not available; Render logs were not captured\n")
            return
        self._thread = threading.Thread(target=self._stream_unix, name="render-log-follow", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop.set()
        conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
        with self._lock:
            handle = self._fh
            self._fh = None
        if handle is not None:
            try:
                handle.flush()
                handle.close()
            except OSError:
                pass

    def _write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            handle = self._fh
            if handle is None:
                return
            handle.write(data)
            handle.flush()

    def _stream_unix(self) -> None:
        conn = _UnixHTTPConnection(DOCKER_SOCK, timeout=None)
        self._conn = conn
        try:
            name = quote(self.container_name, safe="")
            path = f"{_DOCKER_API}/containers/{name}/logs?follow=1&stdout=1&stderr=1&since={quote(self.since, safe='')}"
            conn.request("GET", path)
            resp = conn.getresponse()
            if resp.status != 200:
                err = resp.read(512)
                self._write(f"docker logs failed: HTTP {resp.status} {err!r}\n".encode())
                return
            buf = b""
            while not self._stop.is_set():
                try:
                    chunk = resp.read(4096)
                except (OSError, http.client.HTTPException):
                    break
                if not chunk:
                    break
                buf += chunk
                try:
                    payload, buf = take_docker_log_frames(buf)
                except ValueError as exc:
                    self._write(f"{exc}\n".encode())
                    return
                self._write(payload)
        except (OSError, http.client.HTTPException) as exc:
            self._write(f"docker logs failed: {exc}\n".encode())
        finally:
            try:
                conn.close()
            except OSError:
                pass


def restart_docker_kv_conductor_sidecar() -> str:
    """Restart motor-kvc with Coordinator --start."""
    name = docker_kv_conductor_container_name()
    if not _render_container_present(name):
        raise ValueError(f"KV Conductor container '{name}' not found; create the management container first.")
    _render_container_op(name, "restart")
    logger.info("Restarted KV Conductor sidecar %s with Coordinator", name)
    return name


def stop_docker_kv_conductor_sidecar() -> None:
    """Stop motor-kvc when Coordinator exits."""
    name = docker_kv_conductor_container_name()
    if not _render_container_present(name):
        return
    try:
        _render_container_op(name, "stop")
    except ValueError as exc:
        logger.warning("Failed to stop KV Conductor sidecar %s: %s", name, exc)
        return
    logger.info("Stopped KV Conductor sidecar %s with Coordinator", name)


def remove_docker_kv_conductor_sidecar() -> None:
    """Remove motor-kvc when management-container create fails."""
    name = docker_kv_conductor_container_name()
    if not _render_container_present(name):
        return
    try:
        if docker_available():
            result = _docker("rm", "-f", name)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise ValueError(detail)
        elif os.path.exists(DOCKER_SOCK):
            status, body = _docker_http(
                "DELETE",
                f"{_DOCKER_API}/containers/{quote(name)}?force=true",
            )
            if status not in (204, 304, 404):
                raise ValueError(f"HTTP {status} {body[:200]!r}")
        else:
            return
    except ValueError as exc:
        logger.warning("Failed to remove KV Conductor sidecar %s: %s", name, exc)
        return
    logger.info("Removed KV Conductor sidecar %s", name)


def restart_docker_render_sidecar(main_container_name: str) -> str:
    """Restart the Docker Render sibling with Coordinator --start."""
    from lib.generator.render import docker_render_container_name

    name = docker_render_container_name(main_container_name)
    if not _render_container_present(name):
        raise ValueError(f"Render container '{name}' not found; create it before starting Coordinator.")
    _render_container_op(name, "restart")
    logger.info("Restarted Render sidecar %s with Coordinator", name)
    return name


def stop_docker_render_sidecar(main_container_name: str) -> None:
    """Stop the Docker Render sibling when Coordinator exits."""
    from lib.generator.render import docker_render_container_name

    name = docker_render_container_name(main_container_name)
    if not _render_container_present(name):
        return
    try:
        _render_container_op(name, "stop")
    except ValueError as exc:
        logger.warning("Failed to stop Render sidecar %s: %s", name, exc)
        return
    logger.info("Stopped Render sidecar %s with Coordinator", name)


def remove_docker_render_sidecar(main_container_name: str) -> None:
    """Remove the Docker Render sibling when main-container create fails."""
    from lib.generator.render import docker_render_container_name

    name = docker_render_container_name(main_container_name)
    if not _render_container_present(name):
        return
    try:
        if docker_available():
            result = _docker("rm", "-f", name)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise ValueError(detail)
        elif os.path.exists(DOCKER_SOCK):
            status, body = _docker_http(
                "DELETE",
                f"{_DOCKER_API}/containers/{quote(name)}?force=true",
            )
            if status not in (204, 404):
                raise ValueError(f"HTTP {status} {body[:200]!r}")
        else:
            raise ValueError("docker is not available; cannot remove Render sidecar")
    except ValueError as exc:
        logger.warning("Failed to remove Render sidecar %s: %s", name, exc)
        return
    logger.info("Removed Render sidecar %s after main container create failed", name)
