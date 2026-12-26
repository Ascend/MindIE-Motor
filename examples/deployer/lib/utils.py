# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

# pylint: disable=cyclic-import
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
import uuid

import lib.constant as C
from lib.runtime_env import model_engine_section, resolve_model_name
from lib.ccae import ccae_reporter_enabled as ccae_reporter_enabled  # pylint: disable=useless-import-alias

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def read_json(file_path):
    """Read JSON file"""
    with open(file_path, 'r', encoding='utf-8') as f:
        return json.load(f)


def write_json(file_path, data):
    """Write data to JSON file"""
    with open(file_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def write_yaml(data, output_file, single_doc=True):
    """Write to YAML file"""
    import yaml as ym

    logger.info(f"Writing YAML to {output_file}")
    os.makedirs(os.path.dirname(output_file), exist_ok=True)

    with open(output_file, 'w', encoding='utf-8') as f:
        if single_doc:
            ym.dump(data, f, allow_unicode=True, default_flow_style=False, sort_keys=False, width=float("inf"))
        else:
            ym.dump_all(data, f, allow_unicode=True, default_flow_style=False, sort_keys=False, width=float("inf"))


def load_yaml(input_yaml, single_doc):
    """Load YAML file"""
    import yaml as ym

    with open(input_yaml, 'r', encoding="utf-8") as f:
        if single_doc:
            data = ym.safe_load(f)
        else:
            data = list(ym.safe_load_all(f))
    return data


def exec_cmd(cmd):
    """Execute command with a list of arguments (no shell)."""
    logger.info(f"Executing command: {' '.join(cmd)}")
    subprocess.run(cmd, capture_output=True, check=False)


def safe_exec_cmd(cmd):
    """Safely execute command"""
    try:
        exec_cmd(cmd)
    except Exception as e:
        logger.warning(f"Command execution failed: {e}")
        raise


_KUBECTL = shutil.which("kubectl") or "kubectl"


def pipe_kubectl(kubectl_create_cmd):
    """Run a kubectl create command and pipe its output to kubectl apply.

    Raises RuntimeError if either the dry-run or apply step fails.
    """
    result = subprocess.run(
        kubectl_create_cmd + ["--dry-run=client", "-o", "yaml"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl create (dry-run) failed (rc={result.returncode}): {result.stderr.strip()}")
    apply_result = subprocess.run(
        [_KUBECTL, "apply", "-f", "-"], input=result.stdout, capture_output=True, text=True, check=False
    )
    if apply_result.returncode != 0:
        raise RuntimeError(
            f"kubectl apply configmap failed (rc={apply_result.returncode}): {apply_result.stderr.strip()}"
        )


def shell_escape(value):
    if not isinstance(value, str):
        return str(value)

    value = value.replace('\\', '\\\\')
    value = value.replace('"', '\\"')
    value = value.replace('`', '\\`')
    value = value.replace('\n', '\\n')
    value = value.replace('\r', '\\r')
    value = value.replace('\t', '\\t')

    return value


def update_shell_safely(script_path, env_config, component_key="", function_name="set_common_env"):
    all_env_vars = {}
    all_env_vars.update(env_config[C.MOTOR_COMMON_ENV])
    if component_key and component_key in env_config:
        all_env_vars.update(env_config[component_key])

    with open(script_path, 'r', encoding='utf-8') as f:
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
            f'    export {key}="{shell_escape(value)}"\n' if isinstance(value, str) else f'    export {key}={value}\n'
            for key, value in all_env_vars.items()
        ],
        "}\n",
    ]

    if start_idx != -1 and end_idx != -1:
        new_lines = lines[:start_idx] + new_function_lines + lines[end_idx + 1 :]
    else:
        new_lines = new_function_lines + lines

    with open(script_path, 'w', encoding='utf-8') as f:
        f.writelines(new_lines)


def generate_unique_id():
    timestamp = str(int(time.time() * 1000))
    random_part = str(uuid.uuid4()).split('-', maxsplit=1)[0]
    return f"{timestamp}{random_part}"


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


def obtain_engine_instance_total(deploy_config, *, default_pd_instances: int | None = None):
    if C.HYBRID_INSTANCES_NUM in deploy_config:
        try:
            hybrid_instances = int(deploy_config[C.HYBRID_INSTANCES_NUM])
        except (TypeError, ValueError) as e:
            raise ValueError(f"{C.HYBRID_INSTANCES_NUM} must be an integer") from e
        return hybrid_instances, 0

    if default_pd_instances is None and C.P_INSTANCES_NUM not in deploy_config:
        raise KeyError(f"{C.P_INSTANCES_NUM} is required in motor_deploy_config")
    if default_pd_instances is None and C.D_INSTANCES_NUM not in deploy_config:
        raise KeyError(f"{C.D_INSTANCES_NUM} is required in motor_deploy_config")
    try:
        p_instances = int(deploy_config.get(C.P_INSTANCES_NUM, default_pd_instances))
        d_instances = int(deploy_config.get(C.D_INSTANCES_NUM, default_pd_instances))
    except (TypeError, ValueError) as e:
        raise ValueError(f"{C.P_INSTANCES_NUM} and {C.D_INSTANCES_NUM} must be integers") from e
    return p_instances, d_instances


def obtain_engine_e_instance_total(deploy_config):
    if C.E_INSTANCES_NUM not in deploy_config:
        return 0
    try:
        e_instances = int(deploy_config[C.E_INSTANCES_NUM])
    except (TypeError, ValueError) as e:
        raise ValueError(f"{C.E_INSTANCES_NUM} must be integers") from e
    return e_instances


def modify_log_mount(deployment_data, user_config, app_type):
    host_log_dir = "/root/ascend/log"
    temp_app_config = None

    if app_type == "mindie-motor-controller":
        temp_app_config = get_json_by_path(user_config, C.MOTOR_CONTROLLER_CONFIG)
    elif app_type == "mindie-motor-coordinator":
        temp_app_config = get_json_by_path(user_config, C.MOTOR_COORDINATOR_CONFIG)
    else:
        temp_app_config = get_json_by_path(user_config, C.MOTOR_NODEMANAGER_CONFIG)

    if temp_app_config:
        host_log_dir = get_json_by_path(temp_app_config, "logging_config.host_log_dir", host_log_dir)

    for volume in deployment_data[C.SPEC][C.TEMPLATE][C.SPEC]["volumes"]:
        if volume["name"] == C.LOG_PATH:
            volume["hostPath"]["path"] = host_log_dir


def get_scheduling_queue(deploy_config):
    queue_name = deploy_config.get(C.SCHEDULING_QUEUE)
    if isinstance(queue_name, str):
        queue_name = queue_name.strip()
    return queue_name or None


def apply_volcano_queue_annotations(metadata, deploy_config):
    queue_name = get_scheduling_queue(deploy_config)
    if not queue_name:
        return
    annotations = metadata.setdefault(C.ANNOTATIONS, {})
    annotations[C.VOLCANO_QUEUE_ANNOTATION] = queue_name


def get_coordinator_service_name(deploy_config):
    service_name = deploy_config.get(C.COORDINATOR_SERVICE_NAME)
    if isinstance(service_name, str):
        service_name = service_name.strip()
    return service_name or "mindie-motor-coordinator-infer"


def is_observability_service_name(service_name: str) -> bool:
    """Match observability / obs Service names without false hits like 'robust'."""
    name = (service_name or "").lower()
    if "observability" in name:
        return True
    return re.search(r"(^|[-_])obs($|[-_])", name) is not None


def get_deploy_node_port(deploy_config, config_key, default=None):
    """Read a NodePort from motor_deploy_config; '-' clears nodePort from the Service."""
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


def get_coordinator_infer_node_port(deploy_config, default=None):
    return get_deploy_node_port(deploy_config, C.COORDINATOR_INFER_NODE_PORT, default=default)


def apply_service_node_port(service_data, deploy_config, config_key):
    ports = service_data.get(C.SPEC, {}).get(C.PORTS, [])
    if not ports:
        raise ValueError(f"Service ports not found when applying {config_key}")
    node_port = get_deploy_node_port(deploy_config, config_key, default=ports[0].get(C.NODE_PORT))
    if node_port is None:
        ports[0].pop(C.NODE_PORT, None)
    else:
        ports[0][C.NODE_PORT] = node_port


def apply_coordinator_infer_node_port(service_data, deploy_config):
    apply_service_node_port(service_data, deploy_config, C.COORDINATOR_INFER_NODE_PORT)


def apply_coordinator_obs_node_port(service_data, deploy_config):
    apply_service_node_port(service_data, deploy_config, C.COORDINATOR_OBS_NODE_PORT)


def apply_controller_observability_node_port(service_data, deploy_config):
    apply_service_node_port(service_data, deploy_config, C.CONTROLLER_OBSERVABILITY_NODE_PORT)


def _validated_service_port(port):
    if isinstance(port, bool) or not isinstance(port, (int, str)):
        raise ValueError(f"Service port must be an integer between 1 and 65535, got {port!r}")
    if isinstance(port, str):
        value = port.strip()
        if not value.isdigit():
            raise ValueError(f"Service port must be an integer between 1 and 65535, got {port!r}")
        port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError(f"Service port must be an integer between 1 and 65535, got {port!r}")
    return port


def apply_service_port(service_data, port):
    """Keep Service port/targetPort in sync with the component's api_config."""
    if port is None:
        return
    if not isinstance(service_data, dict):
        return
    resolved_port = _validated_service_port(port)
    spec = service_data.get(C.SPEC)
    if not isinstance(spec, dict):
        return
    ports = spec.get(C.PORTS)
    if not isinstance(ports, list) or not ports or not isinstance(ports[0], dict):
        return
    ports[0][C.PORT] = resolved_port
    ports[0][C.TARGET_PORT] = resolved_port


def resolve_workload_image(user_config, component_config=None):
    """Use component image_name when set, otherwise motor_deploy_config.image_name."""
    if isinstance(component_config, dict):
        override = str(component_config.get(C.IMAGE_NAME) or "").strip()
        if override:
            return override
    return user_config[C.MOTOR_DEPLOY_CONFIG][C.IMAGE_NAME]


def _all_dict_items(items):
    return isinstance(items, list) and bool(items) and all(isinstance(item, dict) for item in items)


def _merge_dict_list_by_index(target_list, override_list):
    """Merge dict-element lists element-wise by index, e.g. ``containers``.

    Keeps template fields of the element at the same index that the override
    fragment does not mention; extra override elements are appended.
    """
    for index, item in enumerate(override_list):
        if index < len(target_list):
            deep_merge_template_spec(target_list[index], item)
        else:
            target_list.append(copy.deepcopy(item))


def deep_merge_template_spec(target, overrides):
    """Recursively merge ``overrides`` into ``target``.

    Dicts merge recursively. Lists whose elements are all dicts (e.g.
    ``containers``) merge element-wise by index so a partial element override
    keeps untouched template fields; any other value type (including lists
    of scalars or mixed lists) replaces the value in ``target`` wholesale.

    Override values are deep-copied before landing in ``target``: the merged
    document must not share mutable objects with the user-config
    ``template_spec`` fragment, otherwise later in-place modifications
    (env appends, volume mounts, ...) would pollute the user config and leak
    across engine instances that reuse the same ``user_config``.
    """
    for key, value in overrides.items():
        target_value = target.get(key)
        if isinstance(value, dict) and isinstance(target_value, dict):
            deep_merge_template_spec(target_value, value)
        elif _all_dict_items(value) and _all_dict_items(target_value):
            _merge_dict_list_by_index(target_value, value)
        else:
            target[key] = copy.deepcopy(value)
    return target


def get_template_spec(role_config):
    """Return the role-level template-spec override fragment.

    Both snake_case ``template_spec`` (preferred, consistent with user_config
    naming convention) and camelCase ``templateSpec`` (compatible alias) are
    accepted.
    """
    if not isinstance(role_config, dict):
        return None
    template_spec = role_config.get(C.TEMPLATE_SPEC_SNAKE)
    if template_spec is None:
        template_spec = role_config.get(C.TEMPLATE_SPEC)
    if template_spec is None:
        return None
    if not isinstance(template_spec, dict):
        raise ValueError(
            f"{C.TEMPLATE_SPEC_SNAKE}/{C.TEMPLATE_SPEC} must be a JSON object, got {type(template_spec).__name__}"
        )
    return template_spec


def apply_template_spec(workload_data, role_config):
    """Apply the role-level template-spec overrides onto the workload document.

    Priority from low to high: default yaml template < role template-spec <
    scattered user-config fields, which are applied afterwards by the
    per-role modify functions and therefore win over template-spec.
    """
    if not workload_data:
        return
    template_spec = get_template_spec(role_config)
    if template_spec is None:
        return
    deep_merge_template_spec(workload_data, template_spec)


def get_pd_heterogeneous_chip_name(user_config, node_type):
    """Read the role chip constraint (legacy helper name retained for callers)."""
    field_map = {
        C.NODE_TYPE_E: (C.MOTOR_ENGINE_ENCODE_CONFIG, C.NPU_CHIP_NAME_KEY),
        C.NODE_TYPE_P: (C.MOTOR_ENGINE_PREFILL_CONFIG, C.NPU_CHIP_NAME_KEY),
        C.NODE_TYPE_D: (C.MOTOR_ENGINE_DECODE_CONFIG, C.NPU_CHIP_NAME_KEY),
    }
    if node_type not in field_map:
        return None
    section_key, field = field_map[node_type]
    section = user_config.get(section_key) or {}
    if not isinstance(section, dict):
        return None
    value = section.get(field)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def apply_node_selector_override(pod_spec, deploy_config, selector_key):
    selector = deploy_config.get(selector_key, {})
    if not selector:
        return
    if not isinstance(selector, dict):
        raise ValueError(f"{C.MOTOR_DEPLOY_CONFIG}.{selector_key} must be a JSON object")
    pod_spec.setdefault(C.NODE_SELECTOR, {}).update(selector)


def set_env_to_shell(user_config, env_config_path, deploy_mode):
    if not env_config_path or not os.path.exists(env_config_path):
        logger.error("env_config_path %s does not exist!", env_config_path)
        return

    env_config = read_json(env_config_path)

    engine_section = model_engine_section(user_config)

    engine_type = get_json_by_path(engine_section, "engine_type", "Unknown")
    model_name = resolve_model_name(engine_section)
    north_platform = get_json_by_path(user_config, "north_config.name")

    if C.MOTOR_COMMON_ENV not in env_config:
        env_config[C.MOTOR_COMMON_ENV] = {}

    env_config[C.MOTOR_COMMON_ENV][C.ENV_ENGINE_TYPE] = engine_type
    logger.info(f"Set {C.ENV_ENGINE_TYPE} environment variable to: {engine_type}")

    env_config[C.MOTOR_COMMON_ENV][C.ENV_MODEL_NAME] = model_name
    logger.info(f"Set {C.ENV_MODEL_NAME} environment variable to: {model_name}")

    env_config[C.MOTOR_COMMON_ENV][C.ENV_NORTH_PLATFORM] = north_platform
    logger.info(f"Set {C.ENV_NORTH_PLATFORM} environment variable to: {north_platform}")

    service_id = (
        f"{get_json_by_path(user_config, 'motor_deploy_config.job_id')}_"
        f"{datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d%H%M%S')}"
    )
    env_config[C.MOTOR_COMMON_ENV][C.ENV_SERVICE_ID] = service_id
    logger.info(f"Set {C.ENV_SERVICE_ID} environment variable to: {service_id}")

    union_env_key = "motor_engine_union_env"
    if union_env_key not in env_config:
        # Backward compatibility: if union env is absent, reuse prefill env as union defaults.
        env_config[union_env_key] = dict(env_config.get("motor_engine_prefill_env", {}))

    update_shell_safely(C.COMMON_SHELL_PATH, env_config, C.MOTOR_COMMON_ENV, "set_common_env")

    if deploy_mode == C.DEPLOY_MODE_SINGLE_CONTAINER:
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_controller_env", "set_controller_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_coordinator_env", "set_coordinator_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_engine_encode_env", "set_encode_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_engine_prefill_env", "set_prefill_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_engine_decode_env", "set_decode_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, union_env_key, "set_union_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_kv_cache_store_env", "set_kv_store_env")
        update_shell_safely(C.MF_STORE_SHELL_PATH, env_config, "motor_mf_store_env", "set_mf_store_env")
        update_shell_safely(C.SINGLE_CONTAINER_SHELL_PATH, env_config, "motor_kv_conductor_env", "set_kv_conductor_env")
    else:
        update_shell_safely(C.CONTROLLER_SHELL_PATH, env_config, "motor_controller_env", "set_controller_env")
        update_shell_safely(C.COORDINATOR_SHELL_PATH, env_config, "motor_coordinator_env", "set_coordinator_env")
        update_shell_safely(C.ENGINE_SHELL_PATH, env_config, "motor_engine_encode_env", "set_encode_env")
        update_shell_safely(C.ENGINE_SHELL_PATH, env_config, "motor_engine_prefill_env", "set_prefill_env")
        update_shell_safely(C.ENGINE_SHELL_PATH, env_config, "motor_engine_decode_env", "set_decode_env")
        update_shell_safely(C.ENGINE_SHELL_PATH, env_config, union_env_key, "set_union_env")
        update_shell_safely(C.KV_CACHE_STORE_SHELL_PATH, env_config, "motor_kv_cache_store_env", "set_kv_store_env")
        update_shell_safely(C.MF_STORE_SHELL_PATH, env_config, "motor_mf_store_env", "set_mf_store_env")
        update_shell_safely(C.KV_CONDUCTOR_SHELL_PATH, env_config, "motor_kv_conductor_env", "set_kv_conductor_env")


def get_deploy_paths():
    from lib.generator import k8s_utils  # pylint: disable=cyclic-import
    from lib.service_identity import output_root  # pylint: disable=cyclic-import

    # A named service writes below output_yamls/<namespace>/<service>, so that uninstall acts
    # on one service's manifests only. Unnamed keeps the legacy root.
    out_root = output_root()
    return {
        "controller_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'controller_template.yaml'),
        "controller_output_yaml": os.path.join(out_root, 'mindie_motor_controller.yaml'),
        "coordinator_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'coordinator_template.yaml'),
        "coordinator_output_yaml": os.path.join(out_root, 'mindie_motor_coordinator.yaml'),
        "engine_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'engine_template.yaml'),
        "engine_output_yaml": os.path.join(out_root, k8s_utils.g_engine_base_name),
        "kv_store_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'kv_cache_store_template.yaml'),
        "kv_store_output_yaml": os.path.join(out_root, 'mindie_motor_kv_store.yaml'),
        "kv_conductor_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'kv_conductor_template.yaml'),
        "kv_conductor_output_yaml": os.path.join(out_root, 'mindie_motor_kv_conductor.yaml'),
        "infer_service_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'infer_service_template.yaml'),
        "infer_service_output_yaml": os.path.join(out_root, 'infer_service.yaml'),
        "single_container_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'single_container_template.yaml'),
        "single_container_output_yaml": os.path.join(out_root, 'mindie_motor_single_container.yaml'),
        "mf_store_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'mf_store_template.yaml'),
        "mf_store_output_yaml": os.path.join(out_root, 'mindie_motor_mf_store.yaml'),
        "storage_pvc_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'storage_pvc_template.yaml'),
        "storage_pvc_output_yaml": os.path.join(out_root, 'mindie_motor_storage_pvc.yaml'),
        "ccae_reporter_input_yaml": os.path.join(C.DEPLOY_YAML_ROOT_PATH, 'ccae_reporter_template.yaml'),
        "ccae_reporter_output_yaml": os.path.join(out_root, 'mindie_motor_ccae_reporter.yaml'),
    }


def get_config_key(role_or_type):
    dic = {
        C.NODE_TYPE_P: C.MOTOR_ENGINE_PREFILL_CONFIG,
        C.NODE_TYPE_D: C.MOTOR_ENGINE_DECODE_CONFIG,
        C.NODE_TYPE_E: C.MOTOR_ENGINE_ENCODE_CONFIG,
        C.NODE_TYPE_U: C.MOTOR_ENGINE_UNION_CONFIG,
        C.ROLE_PREFILL: C.MOTOR_ENGINE_PREFILL_CONFIG,
        C.ROLE_DECODE: C.MOTOR_ENGINE_DECODE_CONFIG,
        C.ROLE_ENCODE: C.MOTOR_ENGINE_ENCODE_CONFIG,
        C.ROLE_UNION: C.MOTOR_ENGINE_UNION_CONFIG,
        C.ROLE_KV_STORE: C.KV_CACHE_STORE_CONFIG,
        C.ROLE_KV_CONDUCTOR: C.KV_CONDUCTOR_CONFIG,
    }
    return dic[role_or_type]
