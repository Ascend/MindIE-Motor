# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess

import lib.constant as C
from lib.prepare_utils import kubectl_from_file_args
from lib.service_identity import (
    configmap_name,
    output_root,
    retarget_service_accounts,
    scope_rbac,
)
from lib.utils import (
    get_coordinator_service_name,
    load_yaml,
    logger,
    pipe_kubectl,
    safe_exec_cmd,
)

g_controller_service = "mindie-motor-controller-service"
g_coordinator_service = "mindie-motor-coordinator-mgmt"
g_coordinator_infer_service = "mindie-motor-coordinator-infer"
g_coordinator_obs_service = "mindie-motor-coordinator-obs"
g_kv_store_service = "mindie-motor-kvs-master"
g_kv_conductor_service = "kv-conductor"
g_kv_store_enabled = False
g_kv_store_deploy_pod = True
# True when kv_cache_store_config.master_server_address points at a master managed outside this
# deployment (same-cluster or external, including etcd:// / redis:// HA forms).
g_kv_store_external = False
g_kv_conductor_enabled = False
g_kv_cache_store_port = C.DEFAULT_KV_CACHE_STORE_PORT
g_kv_store_backend = C.DEFAULT_KV_STORE_BACKEND
g_mmc_config_store_port = C.DEFAULT_MMC_CONFIG_STORE_PORT
g_mmc_metrics_port = C.DEFAULT_MMC_METRICS_PORT
g_mmc_drain_api_url = ""
g_mmc_migration_enabled = False
g_mmc_enable_scale_in_drain = False
g_mmc_local_service_mode = ""  # 空 → 由 common.sh 按硬件默认
g_yuanrong_etcd_address = ""
g_engine_base_name = "mindie-server"
g_generate_yaml_list = []
g_user_config_path = None
g_mf_store_service = "mf_store"
g_mf_store_enabled = False
g_engine_type = "vllm"
# Opt-in: env.json AGRC protocol_desc uboe/ub_ctp/ub_rtp:device. roce:device does not.
g_a5_host_nic_overlay = False
# Same-host UBG only (ub_rtp:device). UBOE overlay stays on CNI (!1050 / #682).
g_a5_ubg_host_network = False
g_host_ipc_enabled = False
g_engine_env_config = {}
_DEPLOYER_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def resolve_nodeports_for_yaml_files(
    deploy_config,
    yaml_files: list[str] | None = None,
    dry_run: bool = False,
) -> None:
    """Detect cluster NodePort conflicts and rewrite generated yaml before apply."""
    from lib.nodeport_allocator import resolve_and_rewrite_nodeports

    files = list(yaml_files) if yaml_files is not None else list(g_generate_yaml_list)
    job_id = deploy_config[C.CONFIG_JOB_ID]
    resolve_and_rewrite_nodeports(
        files,
        job_id,
        dry_run=dry_run,
    )


def set_user_config_path(path):
    global g_user_config_path
    g_user_config_path = path


def configure_pod_log_identity(pod_spec: dict) -> None:
    """Provide a compute-unit prefix; single-container startup appends its local role/index."""
    container_names = set()
    for container in pod_spec.get("containers", []):
        name = container.get("name")
        if not isinstance(name, str) or len(name) > 63 or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", name):
            raise ValueError(f"Invalid container name {name!r}: expected a DNS label of at most 63 characters")
        if name in container_names:
            raise ValueError(f"Duplicate container name {name!r} in Pod")
        container_names.add(name)

    for container in pod_spec.get("containers", []):
        environment = container.setdefault("env", [])
        values = [
            {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
            {"name": "COMPUTE_UNIT_LOG_SUBPATH", "value": f"$(POD_NAME)/{container['name']}"},
        ]
        names = {item["name"] for item in values}
        environment[:] = [item for item in environment if item.get("name") not in names]
        environment.extend(values)


def build_kv_store_env_items():
    """Return KV-store env items that cannot be derived from config."""
    items = []
    if g_kv_store_service:
        # Empty when an explicit HA master address is used: there is no in-cluster service
        # whose name the engine / coordinator could append a port to.
        items.append({C.NAME: C.ENV_KVS_MASTER_SERVICE, C.VALUE: g_kv_store_service})
    items.append({C.NAME: C.ENV_KV_STORE_BACKEND, C.VALUE: g_kv_store_backend})
    if g_kv_store_external:
        # Tells the single-container bootstrap not to start a local master.
        items.append({C.NAME: C.ENV_KV_STORE_EXTERNAL, C.VALUE: "1"})
    if g_kv_store_backend == C.MMC_STORE_BACKEND:
        # memcache C++ layer reads this env var directly at engine startup
        items.append(
            {
                C.NAME: C.ENV_MMC_LOCAL_CONFIG_PATH,
                C.VALUE: C.DEFAULT_MMC_LOCAL_CONFIG_PATH,
            },
        )
        if g_mmc_local_service_mode:
            items.append(
                {C.NAME: C.ENV_MMC_LOCAL_SERVICE_MODE, C.VALUE: g_mmc_local_service_mode},
            )
        if g_mmc_drain_api_url:
            items.append({C.NAME: C.ENV_MMC_DRAIN_API_URL, C.VALUE: g_mmc_drain_api_url})
        if g_mmc_migration_enabled:
            items.append(
                {C.NAME: C.ENV_MMC_ENABLE_KV_DRAIN_ON_SCALE_IN, C.VALUE: str(g_mmc_enable_scale_in_drain).lower()}
            )
            items.append({C.NAME: "POD_UID", "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}})
    elif g_kv_store_backend == C.YUANRONG_STORE_BACKEND:
        if g_yuanrong_etcd_address:
            items.append({C.NAME: C.ENV_ETCD_ADDRESS, C.VALUE: g_yuanrong_etcd_address})
    return items


def apply_scale_in_drain_grace(pod_spec, user_config):
    if not g_kv_store_enabled or not g_mmc_enable_scale_in_drain:
        return
    ft = user_config[C.MOTOR_CONTROLLER_CONFIG][C.FAULT_TOLERANCE_CONFIG]
    timeout = ft.get("kv_migration_timeout_sec", 30)
    if type(timeout) not in (int, float) or not 1 <= timeout <= 600:
        raise ValueError("kv_migration_timeout_sec must be in range [1, 600]")
    # Keep the standard 30s for pause, request draining and shutdown, plus a full KV migration budget.
    field = "terminationGracePeriodSeconds"
    pod_spec[field] = max(pod_spec.get(field, 30), 30 + math.ceil(timeout))


def add_scale_in_reader(manifest, user_config, namespace, controller):
    """Give only the opted-in Controller a namespaced view of surviving engine workloads."""
    ft = (user_config.get(C.MOTOR_CONTROLLER_CONFIG) or {}).get(C.FAULT_TOLERANCE_CONFIG) or {}
    kv = user_config.get(C.KV_CACHE_STORE_CONFIG) or {}
    reconfiguration = ft.get("enable_kv_migration_on_reconfiguration", ft.get("enable_hw_evacuate_migration"))
    if ft.get("enable_kv_migration") is not True or not (
        kv.get(C.MMC_ENABLE_KV_DRAIN_ON_SCALE_IN) is True or reconfiguration is True
    ):
        return
    account = controller[C.SPEC][C.TEMPLATE][C.SPEC]["serviceAccountName"]
    role_name = configmap_name() + "-kv-scale-in"
    api = "rbac.authorization.k8s.io"
    metadata = {"name": role_name, "namespace": namespace}
    rules = [
        {
            "apiGroups": ["apps"],
            "resources": ["deployments", "replicasets", "statefulsets"],
            "verbs": ["list"],
        }
    ]
    if user_config.get("scaling_policy"):
        rules.append(
            {
                "apiGroups": ["mindcluster.huawei.com"],
                "resources": ["instancesets"],
                "verbs": ["get"],
            }
        )
    manifest.extend(
        [
            {
                "apiVersion": api + "/v1",
                "kind": "Role",
                "metadata": metadata.copy(),
                "rules": rules,
            },
            {
                "apiVersion": api + "/v1",
                "kind": "RoleBinding",
                "metadata": metadata.copy(),
                "subjects": [{"kind": "ServiceAccount", "name": account, "namespace": namespace}],
                "roleRef": {"apiGroup": api, "kind": "Role", "name": role_name},
            },
        ]
    )


def set_controller_service(service_name):
    global g_controller_service
    g_controller_service = service_name


def set_coordinator_service(service_name):
    global g_coordinator_service
    g_coordinator_service = service_name


def set_coordinator_infer_service(service_name):
    global g_coordinator_infer_service
    g_coordinator_infer_service = service_name


def set_coordinator_obs_service(service_name):
    global g_coordinator_obs_service
    g_coordinator_obs_service = service_name


def set_kv_store_service(service_name):
    global g_kv_store_service
    g_kv_store_service = service_name


def set_kv_store_external(external: bool):
    global g_kv_store_external
    g_kv_store_external = external


def set_kv_conductor_service(service_name):
    global g_kv_conductor_service
    g_kv_conductor_service = service_name


def set_mf_store_service(service_name):
    global g_mf_store_service
    g_mf_store_service = service_name


def set_engine_base_name(engine_name):
    global g_engine_base_name
    g_engine_base_name = engine_name


def update_kv_store_enabled_flag(user_config):
    global g_kv_store_enabled
    global g_kv_store_deploy_pod
    global g_kv_store_external
    g_kv_store_enabled = False
    g_kv_store_deploy_pod = True
    g_kv_store_external = False

    engine_section = user_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG) or user_config.get(C.MOTOR_ENGINE_UNION_CONFIG, {})
    kv_connector = engine_section.get(C.ENGINE_CONFIG, {}).get(C.KV_TRANSFER_CONFIG, {}).get(C.KV_CONNECTOR, "")
    kv_store_cfg = user_config.get(C.KV_CACHE_STORE_CONFIG)
    if kv_connector == C.MULTI_CONNECTOR or (isinstance(kv_store_cfg, dict) and kv_store_cfg):
        g_kv_store_enabled = True


def kv_store_reusable(namespace, service_name):
    """Return True if kv_store Service and at least one Running Pod exist in namespace."""
    try:
        kubectl = _get_kubectl_path()
        run_cmd_get_output([kubectl, "get", "svc", service_name, "-n", namespace, "-o", "name"])
        pods = run_cmd_get_output(
            [
                kubectl,
                "get",
                "pods",
                "-l",
                f"app={C.KV_STORE_APP_LABEL}",
                "-n",
                namespace,
                "--field-selector",
                "status.phase=Running",
                "-o",
                "name",
            ]
        )
        return bool(pods)
    except FileNotFoundError:
        logger.warning("kubectl executable not found, cannot check kv_store reusability")
        return False
    except RuntimeError as exc:
        logger.warning("kubectl command failed while checking kv_store reusability: %s", exc)
        return False


def update_kv_conductor_enabled_flag(user_config):
    global g_kv_conductor_enabled
    g_kv_conductor_enabled = False

    kv_conductor_config = user_config.get(C.KV_CONDUCTOR_CONFIG, None)
    if kv_conductor_config is None:
        return
    http_server_port = kv_conductor_config.get(C.KV_CONDUCTOR_PORT, 0)
    if http_server_port != 0:
        g_kv_conductor_enabled = True


def update_engine_type_flag(user_config):
    global g_engine_type
    global g_mf_store_enabled
    g_mf_store_enabled = False

    engine_section = user_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG) or user_config.get(C.MOTOR_ENGINE_UNION_CONFIG, {})
    g_engine_type = engine_section.get("engine_type", "")
    if g_engine_type == C.ENGINE_TYPE_SGLANG:
        g_mf_store_enabled = True


def get_deploy_mode_from_config(deploy_config):
    """Read deploy_mode from motor_deploy_config; default infer_service_set; validate value."""
    mode = deploy_config.get(C.DEPLOY_MODE_CONFIG_KEY, C.DEPLOY_MODE_INFER_SERVICE_SET)
    if mode not in C.VALID_DEPLOY_MODES:
        raise ValueError(
            f"motor_deploy_config.{C.DEPLOY_MODE_CONFIG_KEY} must be one of {list(C.VALID_DEPLOY_MODES)}, got: {mode}"
        )
    return mode


def _pick_coordinator_services(docs: list[dict]):
    """Return a dict mapping port->Service for all coordinator Services.

    The coordinator template defines three separate Services:
      - mindie-motor-coordinator-infer (NodePort, port 1025)
      - mindie-motor-coordinator-mgmt  (ClusterIP, port 1026)
      - mindie-motor-coordinator-obs   (NodePort, port 1027)
    Each is identified by its port for robust matching.
    """
    result = {}
    for doc in docs:
        if doc.get(C.KIND) == C.SERVICE:
            for port_entry in doc.get("spec", {}).get("ports", []):
                port = port_entry.get("port")
                if port in (1025, 1026, 1027):
                    result[port] = doc
                    break
    return result


def init_service_domain_name(paths, deploy_config, user_config=None, skip_kv_store=False):
    controller_data = load_yaml(paths["controller_input_yaml"], False)
    coordinator_data = load_yaml(paths["coordinator_input_yaml"], False)
    kv_conductor_data = load_yaml(paths["kv_conductor_input_yaml"], False)
    mf_store_data = load_yaml(paths["mf_store_input_yaml"], False)

    controller_service_data = None
    for doc in controller_data:
        if doc.get(C.KIND) == C.SERVICE:
            controller_service_data = doc
            break

    coord_services = _pick_coordinator_services(coordinator_data)

    kv_conductor_service_data = None
    for doc in kv_conductor_data:
        if doc.get(C.KIND) == C.SERVICE:
            kv_conductor_service_data = doc
            break

    mf_store_service_data = None
    for doc in mf_store_data:
        if doc.get(C.KIND) == C.SERVICE:
            mf_store_service_data = doc
            break

    controller_name = controller_service_data[C.METADATA][C.NAME]
    set_controller_service(f"{controller_name}.{deploy_config[C.CONFIG_JOB_ID]}.svc.cluster.local")

    ns = deploy_config[C.CONFIG_JOB_ID]
    infer_svc = coord_services.get(1025)
    mgmt_svc = coord_services.get(1026)
    obs_svc = coord_services.get(1027)
    if infer_svc:
        infer_service_name = get_coordinator_service_name(deploy_config)
        set_coordinator_infer_service(f"{infer_service_name}.{ns}.svc.cluster.local")
    if mgmt_svc:
        set_coordinator_service(f"{mgmt_svc[C.METADATA][C.NAME]}.{ns}.svc.cluster.local")
    if obs_svc:
        set_coordinator_obs_service(f"{obs_svc[C.METADATA][C.NAME]}.{ns}.svc.cluster.local")

    if not skip_kv_store:
        from lib.generator.kv_cache_store import apply_kv_store_service_domain  # pylint: disable=cyclic-import

        apply_kv_store_service_domain(deploy_config, user_config, paths=paths)
    kv_conductor_name = kv_conductor_service_data[C.METADATA][C.NAME]
    set_kv_conductor_service(f"{kv_conductor_name}.{deploy_config[C.CONFIG_JOB_ID]}.svc.cluster.local")
    mf_store_name = mf_store_service_data[C.METADATA][C.NAME]
    set_mf_store_service(f"{mf_store_name}.{deploy_config[C.CONFIG_JOB_ID]}.svc.cluster.local")


def run_cmd_get_output(args, timeout=60, stdin=None):
    """Run command and return stdout. args: list of command and arguments. Raises on non-zero return code."""
    try:
        options = {"input": stdin} if stdin is not None else {}
        result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=timeout, **options)
    except subprocess.TimeoutExpired as exc:
        cmd = " ".join(args)
        raise RuntimeError(f"Command timed out after {timeout}s: {cmd}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"Command failed (exit {result.returncode}): {result.stderr or result.stdout}")
    return result.stdout.strip()


_g_accelerator_type_cache = {}


def _get_kubectl_path():
    kubectl = shutil.which("kubectl")
    if kubectl is None:
        raise RuntimeError("kubectl not found in PATH")
    return kubectl


def _get_cluster_nodes(label_selector):
    kubectl = _get_kubectl_path()
    out = run_cmd_get_output([kubectl, "get", "nodes", "-l", label_selector, "-o", "json"])
    return json.loads(out).get("items", [])


def _collect_node_accelerator_types(nodes):
    accelerator_types = set()
    for node in nodes:
        labels = node.get("metadata", {}).get("labels", {})
        accelerator_type = labels.get(C.ACCELERATOR_TYPE)
        if accelerator_type:
            accelerator_types.add(accelerator_type)
    return accelerator_types


def _matches_hardware_generation(accelerator_type, hardware_type):
    if hardware_type in C.HARDWARE_TYPE_A2:
        return "910b" in accelerator_type.lower()
    if hardware_type in C.HARDWARE_TYPE_A3:
        return "a3" in accelerator_type.lower()
    return True


def _resolve_accelerator_type_from_nodes(nodes, hardware_type):
    accelerator_types = _collect_node_accelerator_types(nodes)
    if not accelerator_types:
        raise RuntimeError(f"Matched nodes for hardware_type={hardware_type} do not have label {C.ACCELERATOR_TYPE}")

    matched_types = {value for value in accelerator_types if _matches_hardware_generation(value, hardware_type)}
    if not matched_types:
        raise RuntimeError(
            f"No {C.ACCELERATOR_TYPE} on cluster matches hardware_type={hardware_type}. "
            f"Found values: {sorted(accelerator_types)}"
        )
    if len(matched_types) == 1:
        return next(iter(matched_types))

    raise RuntimeError(
        f"Multiple {C.ACCELERATOR_TYPE} values match hardware_type={hardware_type}: {sorted(matched_types)}"
    )


def get_accelerator_type_from_cluster(hardware_type):
    """Resolve accelerator-type node label value from cluster nodes via kubectl.

    Only A2/A3 need this label: both use accelerator=huawei-Ascend910, so
    accelerator-type is the only thing that keeps the two product forms apart.
    A5 nodes are selected by accelerator / huawei.com/npu.chip.name only and
    have no accelerator-type, hence must never reach this function.
    """
    if hardware_type in _g_accelerator_type_cache:
        return _g_accelerator_type_cache[hardware_type]

    if hardware_type in C.HARDWARE_TYPE_A5:
        raise ValueError(
            f"hardware_type '{hardware_type}' does not use {C.ACCELERATOR_TYPE}; it is resolved for A2/A3 only"
        )
    if hardware_type not in C.HARDWARE_TYPE_A2 and hardware_type not in C.HARDWARE_TYPE_A3:
        known = [
            *sorted(C.HARDWARE_TYPE_A2),
            *sorted(C.HARDWARE_TYPE_A3),
            *sorted(C.HARDWARE_TYPE_A5),
        ]
        raise ValueError(f"Unknown hardware_type '{hardware_type}'. Supported values: {known}")

    nodes = _get_cluster_nodes(f"{C.ACCELERATOR}={C.ACCELERATOR_910}")
    if not nodes:
        raise RuntimeError(
            f"No node in cluster with label {C.ACCELERATOR}={C.ACCELERATOR_910} for hardware_type={hardware_type}"
        )
    accelerator_type = _resolve_accelerator_type_from_nodes(nodes, hardware_type)

    logger.info(
        "Resolved %s=%s from cluster for hardware_type=%s",
        C.ACCELERATOR_TYPE,
        accelerator_type,
        hardware_type,
    )
    _g_accelerator_type_cache[hardware_type] = accelerator_type
    return accelerator_type


def get_baseline_config_from_configmap(job_id):
    """Get current deployed user_config from this service's ConfigMap. None if absent."""
    try:
        out = run_cmd_get_output(
            [
                "kubectl",
                "get",
                "configmap",
                configmap_name(),
                "-n",
                job_id,
                "-o",
                "json",
            ]
        )
        data = json.loads(out)
        if C.DATA not in data or "user_config.json" not in data[C.DATA]:
            return None
        return json.loads(data[C.DATA]["user_config.json"])
    except (RuntimeError, json.JSONDecodeError, KeyError):
        return None


def get_rbg_scaling_current(rbg: dict) -> dict:
    """Read and verify the live RBG's Policy/HPA resources (not an atomic snapshot).

    Returns exactly policy (native object or None) and hpas (role -> native HPA).
    Missing resources differ from API/identity errors, which always propagate.
    Callers must refresh and revalidate before writes; this function never writes.
    """

    metadata = rbg["metadata"]
    namespace, name, uid = metadata["namespace"], metadata["name"], metadata["uid"]
    roles = {role["name"] for role in rbg["spec"]["roles"]}

    def validate(obj: dict, kind: str, api: str) -> None:
        meta = obj["metadata"]
        invalid_identity = (
            (obj.get("kind") != kind)
            or (obj.get("apiVersion") != api)
            or (meta.get("namespace") != namespace)
            or (not meta.get("name"))
        )
        if (
            invalid_identity
            or (not meta.get("uid"))
            or (not meta.get("resourceVersion"))
            or (meta.get("deletionTimestamp"))
        ):
            raise ValueError(f"Invalid live {kind} in RBG scaling snapshot")

    validate(rbg, C.RBG_KIND, C.RBG_API_VERSION)
    if metadata.get("labels", {}).get(C.RBG_MANAGED_LABEL) != C.RBG_MANAGED_VALUE or (
        metadata.get("labels", {}).get(C.RBG_GROUP_LABEL) != name
    ):
        raise ValueError("RBG scaling snapshot requires a managed RBG")

    def query(resource: str, object_name: str | None = None) -> dict | list[dict] | None:
        args = ["kubectl", "get", resource]
        if object_name:
            args.extend([object_name, "--ignore-not-found=true"])
        output = run_cmd_get_output([*args, "-n", namespace, "-o", "json"])
        if object_name and not output:
            return None
        value = json.loads(output)
        if object_name:
            if value["metadata"]["name"] != object_name:
                raise ValueError("Scaling snapshot query returned a different object")
            return value
        if not isinstance(value.get("items"), list):
            raise TypeError("Invalid scaling snapshot list response")
        return value["items"]

    def managed_attachment(obj: dict) -> None:
        meta = obj["metadata"]
        labels = meta.get("labels", {})
        owners = meta.get("ownerReferences", [])
        if (
            labels.get(C.RBG_MANAGED_LABEL) != C.RBG_MANAGED_VALUE
            or labels.get(C.RBG_GROUP_LABEL) != name
            or (
                len(owners) != 1
                or any(
                    owners[0].get(key) != expected
                    for key, expected in {
                        "apiVersion": C.RBG_API_VERSION,
                        "kind": C.RBG_KIND,
                        "name": name,
                        "uid": uid,
                    }.items()
                )
            )
        ):
            raise ValueError("Unverified Policy/HPA ownership in scaling snapshot")

    policy = query(C.RBG_POLICY_RESOURCE, name)
    if policy is not None:
        validate(policy, C.RBG_POLICY_KIND, C.RBG_API_VERSION)
        managed_attachment(policy)
    adapters = query(C.RBG_ADAPTER_RESOURCE)
    by_name = {obj["metadata"]["name"]: obj for obj in adapters}
    hpas = {}
    for hpa in query(C.RBG_HPA_RESOURCE):
        target = hpa.get("spec", {}).get("scaleTargetRef", {})
        claims_group = hpa["metadata"].get("labels", {}).get(C.RBG_GROUP_LABEL) == name
        if target.get("kind") != C.RBG_SCALING_ADAPTER_KIND:
            if claims_group:
                raise ValueError("Managed HPA does not target a ScalingAdapter")
            continue
        adapter = by_name.get(target.get("name"))
        if adapter is None:
            raise ValueError("HPA targets a missing ScalingAdapter; ownership is ambiguous")
        reference = adapter.get("spec", {}).get("scaleTargetRef", {})
        if reference.get("name") != name:
            if claims_group:
                raise ValueError("Managed HPA targets a different RBG")
            continue
        validate(adapter, C.RBG_SCALING_ADAPTER_KIND, C.RBG_API_VERSION)
        if not any(
            owner.get("apiVersion") == C.RBG_API_VERSION
            and owner.get("kind") == C.RBG_KIND
            and owner.get("name") == name
            and owner.get("uid") == uid
            for owner in adapter["metadata"].get("ownerReferences", [])
        ):
            raise ValueError("ScalingAdapter does not belong to the current RBG UID")
        validate(hpa, C.RBG_HPA_KIND, C.RBG_HPA_API_VERSION)
        managed_attachment(hpa)
        if target.get("apiVersion") != C.RBG_API_VERSION:
            raise ValueError("HPA target API version mismatch")
        role = reference.get("role")
        if role not in roles or role in hpas:
            raise ValueError("Unknown or duplicate HPA role in scaling snapshot")
        if target.get("name") != f"{name}-{role}":
            raise ValueError("ScalingAdapter name must be <rbg-name>-<role-name>")
        hpas[role] = hpa
    return {"policy": policy, "hpas": hpas}


def apply_configmap(create_cmd):
    """Create or update a configmap by applying the generated manifest."""
    pipe_kubectl(create_cmd)


def extract_resources(data):
    """Extract deployment, services, and RBAC resources from YAML data"""
    deployment_data = None
    service_list = []
    rbac_resources = []

    if isinstance(data, list):
        for item in data:
            if item.get(C.KIND) == C.DEPLOYMENT_KIND:
                deployment_data = item
            elif item.get(C.KIND) == C.SERVICE:
                service_list.append(item)
            else:
                rbac_resources.append(item)
    else:
        deployment_data = data

    return deployment_data, service_list, rbac_resources


def extract_rbac_resources(docs):
    """Extract RBAC resources (ServiceAccount, ClusterRole, ClusterRoleBinding) from YAML docs"""
    return [
        doc for doc in docs if doc and doc.get(C.KIND) in (C.SERVICE_ACCOUNT, "ClusterRole", C.CLUSTER_ROLE_BINDING)
    ]


def set_rbac_namespace(rbac_resources, namespace):
    """Scope RBAC resources to the namespace, and to the service when one is named.

    Returns the ServiceAccount rename map for set_workload_service_accounts; the map is
    empty in the compatible mode.
    """
    return scope_rbac(rbac_resources, namespace)


def set_workload_service_accounts(doc, accounts):
    """Repoint serviceAccountName at the renamed, service-owned ServiceAccount."""
    retarget_service_accounts(doc, accounts)


def set_services_namespace(service_list, namespace):
    """Set namespace for all services"""
    for service_data in service_list:
        service_data[C.METADATA][C.NAMESPACE] = namespace


def prune_metadata_annotations(metadata, key):
    annotations = metadata.get(C.ANNOTATIONS)
    if not isinstance(annotations, dict):
        return
    annotations.pop(key, None)
    if not annotations:
        metadata.pop(C.ANNOTATIONS, None)


def apply_sp_block_annotation(metadata, sp_block_num, hardware_type):
    """Apply sp_block annotation based on hardware type"""
    if hardware_type in C.HARDWARE_TYPE_A2:
        prune_metadata_annotations(metadata, C.SP_BLOCK)
        return
    annotations = metadata.setdefault(C.ANNOTATIONS, {})
    if C.SP_BLOCK in annotations:
        logger.info(
            "Skip setting %s annotation to %s because template already configures it as %s",
            C.SP_BLOCK,
            sp_block_num,
            annotations[C.SP_BLOCK],
        )
        return
    annotations[C.SP_BLOCK] = str(sp_block_num)


def modify_sp_block_num(data, pd_flag, config):
    hardware_type = config.get(C.HARDWARE_TYPE, C.HARDWARE_TYPE_800I_A2)
    if hardware_type in C.HARDWARE_TYPE_A2:
        prune_metadata_annotations(data[C.SPEC][C.TEMPLATE][C.METADATA], C.SP_BLOCK)
        return
    if pd_flag == C.NODE_TYPE_E:
        sp_block_num = int(config[C.SINGER_E_INSTANCES_NUM]) * int(config[C.E_POD_NPU_NUM])
    elif pd_flag == C.NODE_TYPE_D:
        sp_block_num = int(config[C.SINGER_D_INSTANCES_NUM]) * int(config[C.D_POD_NPU_NUM])
    elif pd_flag == C.NODE_TYPE_P:
        sp_block_num = int(config[C.SINGER_P_INSTANCES_NUM]) * int(config[C.P_POD_NPU_NUM])
    elif pd_flag == C.NODE_TYPE_U:
        sp_block_num = int(config[C.SINGLE_HYBRID_INSTANCE_POD_NUM]) * int(config[C.HYBRID_POD_NPU_NUM])
    else:
        return
    apply_sp_block_annotation(data[C.SPEC][C.TEMPLATE][C.METADATA], sp_block_num, hardware_type)


def _user_config_path_for_configmap(user_config=None, effective_deploy_mode=None):
    """Return path to user_config.json for ConfigMap; inject effective deploy_mode when requested."""
    if user_config is None or effective_deploy_mode is None:
        if not g_user_config_path:
            raise ValueError("g_user_config_path is not set")
        if not os.path.exists(g_user_config_path):
            raise FileNotFoundError(f"user_config file not found: {g_user_config_path}")
        return g_user_config_path

    config_copy = json.loads(json.dumps(user_config))
    motor_deploy = config_copy.setdefault(C.MOTOR_DEPLOY_CONFIG, {})
    motor_deploy[C.DEPLOY_MODE_CONFIG_KEY] = effective_deploy_mode
    out_root = output_root()
    os.makedirs(out_root, exist_ok=True)
    effective_path = os.path.join(out_root, ".motor_config_user_config.json")
    with open(effective_path, "w", encoding="utf-8") as f:
        json.dump(config_copy, f, indent=2)
        f.write("\n")
    return effective_path


def create_motor_config_configmap(job_id, user_config=None, effective_deploy_mode=None):
    """Create or update this service's motor-config ConfigMap (scripts + user_config.json)."""
    config_path = _user_config_path_for_configmap(user_config, effective_deploy_mode)
    out_root = output_root()
    os.makedirs(out_root, exist_ok=True)
    coordinator_conflict = os.path.join(out_root, C.NODEPORT_CONFLICT_COORDINATOR_FILE)
    controller_conflict = os.path.join(out_root, C.NODEPORT_CONFLICT_CONTROLLER_FILE)
    for path in (coordinator_conflict, controller_conflict):
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("")
    from_file_args = list(kubectl_from_file_args(_DEPLOYER_DIR))
    apply_configmap(
        [
            "kubectl",
            "create",
            "configmap",
            configmap_name(),
            *from_file_args,
            f"--from-file=user_config.json={config_path}",
            f"--from-file={C.NODEPORT_CONFLICT_COORDINATOR_FILE}={coordinator_conflict}",
            f"--from-file={C.NODEPORT_CONFLICT_CONTROLLER_FILE}={controller_conflict}",
            "-n",
            job_id,
        ]
    )


def exec_all_kubectl_multi(
    deploy_config,
    baseline_config,
    deploy_mode_arg=C.DEPLOY_MODE_INFER_SERVICE_SET,
    user_config=None,
):
    """Execute kubectl commands for multi-deployment or infer-service-set mode."""
    job_id = deploy_config[C.CONFIG_JOB_ID]
    out_deploy_yaml_path = C.OUTPUT_ROOT_PATH

    # Resolve NodePorts before any cluster mutation (configmap / apply).
    # Also cover --update_instance_num: same kubectl entry as deploy.
    resolve_nodeports_for_yaml_files(deploy_config, g_generate_yaml_list)

    create_motor_config_configmap(job_id, user_config=user_config, effective_deploy_mode=deploy_mode_arg)

    if baseline_config is None:
        for yaml_file in g_generate_yaml_list:
            safe_exec_cmd(["kubectl", "apply", "-f", yaml_file, "-n", job_id])
    elif deploy_mode_arg == C.DEPLOY_MODE_INFER_SERVICE_SET:
        for yaml_file in g_generate_yaml_list:
            safe_exec_cmd(["kubectl", "apply", "-f", yaml_file, "-n", job_id])
    else:
        baseline_deploy_config = baseline_config.get(C.MOTOR_DEPLOY_CONFIG, {})
        elastic_distributed_engine_deploy(deploy_config, baseline_deploy_config, out_deploy_yaml_path)


def exec_all_kubectl_singer(deploy_config, yaml_file, user_config=None, effective_deploy_mode=None):
    """Execute kubectl commands for single container deployment."""
    job_id = deploy_config[C.CONFIG_JOB_ID]
    # Resolve NodePorts before any cluster mutation (configmap / apply).
    resolve_nodeports_for_yaml_files(deploy_config, [yaml_file])
    create_motor_config_configmap(
        job_id,
        user_config=user_config,
        effective_deploy_mode=effective_deploy_mode,
    )
    safe_exec_cmd(["kubectl", "apply", "-f", yaml_file, "-n", job_id])


def get_engine_deployment_name(node_type, index):
    return f"{g_engine_base_name}-{node_type}{index}"


def delete_engine_deployment(job_id, node_type, index, yaml_path):
    deployment_name = get_engine_deployment_name(node_type, index)
    safe_exec_cmd(
        [
            "kubectl",
            "delete",
            "deployment",
            deployment_name,
            "-n",
            job_id,
            "--ignore-not-found=true",
        ]
    )
    if os.path.exists(yaml_path):
        os.remove(yaml_path)


def get_pending_engine_instance_indices(job_id, node_type):
    """Return indices whose pods are Pending, or None when the query fails."""
    pod_index_pattern = re.compile(rf"^{re.escape(g_engine_base_name)}-{re.escape(node_type)}(\d+)(?:-|$)")
    try:
        kubectl = _get_kubectl_path()
        stdout = run_cmd_get_output([kubectl, "get", "pods", "-n", job_id, "-o", "json"], timeout=30)
        pods_data = json.loads(stdout)
    except (RuntimeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to get pod status: %s, skip pending priority", exc)
        return None

    pending_indices = set()
    for item in pods_data.get("items", []):
        pod_name = item.get("metadata", {}).get("name", "")
        phase = item.get("status", {}).get("phase", "")
        match = pod_index_pattern.search(pod_name)
        if match and phase == "Pending":
            pending_indices.add(int(match.group(1)))
    return pending_indices


def _scale_in_delete_priority(index, pending_indices):
    """Lower sort key means delete first: Pending before Running, high index before low."""
    tier = 0 if index in pending_indices else 1
    return (tier, -index)


def compute_scale_in_delete_indices(existing_indices, target_total, pending_indices, num_to_delete):
    """Pick indices to remove from the live cluster index set."""
    if num_to_delete <= 0:
        return []

    return sorted(
        existing_indices,
        key=lambda idx: _scale_in_delete_priority(idx, pending_indices),
    )[:num_to_delete]


def compute_scale_out_add_indices(existing_indices, target_total, num_to_add):
    """Pick indices to create within [0, target_total)."""
    if num_to_add <= 0:
        return []

    missing_indices = [idx for idx in range(target_total) if idx not in existing_indices]
    return missing_indices[:num_to_add]


def get_instance_scale_in_delete_order(job_id, node_type, base, total):
    """
    Return engine-instance indices to delete during scale-in.

    Use the live cluster index set as source of truth. Delete priority:
    1. Pending pods, highest index first
    2. remaining instances, highest index first

    Fall back to the legacy config-range order when deployment query fails.
    """
    if base <= total:
        return []

    existing_indices = get_existing_engine_instance_indices(job_id, node_type)
    if existing_indices is None:
        return list(reversed(range(base)))[: base - total]

    num_to_delete = len(existing_indices) - total
    if num_to_delete <= 0:
        return []

    pending_indices = get_pending_engine_instance_indices(job_id, node_type)
    if pending_indices is None:
        pending_indices = set()

    return compute_scale_in_delete_indices(existing_indices, total, pending_indices, num_to_delete)


def get_existing_engine_instance_indices(job_id, node_type):
    """Return indices of existing engine Deployments, or None when the query fails."""
    deployment_pattern = re.compile(rf"^{re.escape(g_engine_base_name)}-{re.escape(node_type)}(\d+)$")
    try:
        kubectl = _get_kubectl_path()
        stdout = run_cmd_get_output([kubectl, "get", "deployments", "-n", job_id, "-o", "json"], timeout=30)
        deployments_data = json.loads(stdout)
    except (RuntimeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to get deployments: %s, use count-based scale-out order", exc)
        return None

    indices = set()
    for item in deployments_data.get("items", []):
        deployment_name = item.get("metadata", {}).get("name", "")
        match = deployment_pattern.fullmatch(deployment_name)
        if match:
            indices.add(int(match.group(1)))
    return indices


def get_instance_scale_out_indices(job_id, node_type, base, total):
    """Return missing engine indices to create until the target count is reached."""
    existing_indices = get_existing_engine_instance_indices(job_id, node_type)
    if existing_indices is None:
        return list(range(base, total))

    num_to_add = max(0, total - len(existing_indices))
    return compute_scale_out_add_indices(existing_indices, total, num_to_add)


def scale_engine_by_type(deploy_config, baseline_deploy_config, out_deploy_yaml_path, node_type):
    """Scale engine instances by type (p, d or u)."""
    from lib.utils import obtain_engine_instance_total

    job_id = deploy_config[C.CONFIG_JOB_ID]
    totals = obtain_engine_instance_total(deploy_config)
    bases = obtain_engine_instance_total(baseline_deploy_config)
    if node_type in (C.NODE_TYPE_P, C.NODE_TYPE_U):
        total = totals[0]
        base = bases[0]
    else:
        total = totals[1]
        base = bases[1]
    if total < base:
        logger.info("Scale-in %s instance, %s -> %s", node_type, base, total)
        if node_type in (C.NODE_TYPE_P, C.NODE_TYPE_D, C.NODE_TYPE_U):
            delete_indices = get_instance_scale_in_delete_order(job_id, node_type, base, total)
        else:
            delete_indices = list(reversed(range(total, base)))
        for index in delete_indices:
            yaml_path = os.path.join(out_deploy_yaml_path, f"{g_engine_base_name}_{node_type}{index}.yaml")
            delete_engine_deployment(job_id, node_type, index, yaml_path)
    if total > base:
        logger.info("Scale-out %s instance, %s -> %s", node_type, base, total)
        if node_type in (C.NODE_TYPE_P, C.NODE_TYPE_D, C.NODE_TYPE_U):
            scale_out_indices = get_instance_scale_out_indices(job_id, node_type, base, total)
        else:
            scale_out_indices = list(range(base, total))
        for index in scale_out_indices:
            yaml_path = os.path.join(out_deploy_yaml_path, f"{g_engine_base_name}_{node_type}{index}.yaml")
            safe_exec_cmd(["kubectl", "apply", "-f", yaml_path, "-n", job_id])


def scale_engine_e_by_type(deploy_config, baseline_deploy_config, out_deploy_yaml_path):
    """Scale engine instances by type (p, d or u)."""
    from lib.utils import obtain_engine_e_instance_total

    job_id = deploy_config[C.CONFIG_JOB_ID]
    total = obtain_engine_e_instance_total(deploy_config)
    base = obtain_engine_e_instance_total(baseline_deploy_config)
    if total < base:
        logger.info("Scale-in %s instance, %s -> %s", C.NODE_TYPE_E, base, total)
        for index in reversed(range(total, base)):
            yaml_path = os.path.join(
                out_deploy_yaml_path,
                f"{g_engine_base_name}_{C.NODE_TYPE_E}{index}.yaml",
            )
            delete_engine_deployment(job_id, C.NODE_TYPE_E, index, yaml_path)
    if total > base:
        logger.info("Scale-out %s instance, %s -> %s", C.NODE_TYPE_E, base, total)
        for index in range(base, total):
            yaml_path = os.path.join(
                out_deploy_yaml_path,
                f"{g_engine_base_name}_{C.NODE_TYPE_E}{index}.yaml",
            )
            safe_exec_cmd(["kubectl", "apply", "-f", yaml_path, "-n", job_id])


def elastic_distributed_engine_deploy(deploy_config, baseline_deploy_config, out_deploy_yaml_path):
    """Elastic distributed engine deployment - scale in/out engine instances."""
    if C.E_INSTANCES_NUM in deploy_config:
        scale_engine_e_by_type(deploy_config, baseline_deploy_config, out_deploy_yaml_path)

    if C.HYBRID_INSTANCES_NUM in deploy_config:
        scale_engine_by_type(deploy_config, baseline_deploy_config, out_deploy_yaml_path, C.NODE_TYPE_U)
        logger.info("Engine scale done.")
        return

    scale_engine_by_type(deploy_config, baseline_deploy_config, out_deploy_yaml_path, C.NODE_TYPE_P)
    scale_engine_by_type(deploy_config, baseline_deploy_config, out_deploy_yaml_path, C.NODE_TYPE_D)
    logger.info("Engine scale done.")


def apply_yaml_files(deploy_config):
    job_id = deploy_config[C.CONFIG_JOB_ID]
    create_motor_config_configmap(job_id)
    for yaml_file in g_generate_yaml_list:
        safe_exec_cmd(["kubectl", "apply", "-f", yaml_file, "-n", job_id])


def apply_single_yaml(deploy_config, yaml_file):
    job_id = deploy_config[C.CONFIG_JOB_ID]
    create_motor_config_configmap(job_id)
    safe_exec_cmd(["kubectl", "apply", "-f", yaml_file, "-n", job_id])


def scale_engine(deploy_config, baseline_deploy_config):
    job_id = deploy_config[C.CONFIG_JOB_ID]
    out_deploy_yaml_path = C.OUTPUT_ROOT_PATH
    create_motor_config_configmap(job_id)
    elastic_distributed_engine_deploy(deploy_config, baseline_deploy_config, out_deploy_yaml_path)


def _merge_kv_into_metadata(metadata, kv_dict, metadata_key):
    if not isinstance(kv_dict, dict) or not kv_dict or not isinstance(metadata, dict):
        return
    target = metadata.setdefault(metadata_key, {})
    if not isinstance(target, dict):
        target = {}
        metadata[metadata_key] = target
    for key, value in kv_dict.items():
        if isinstance(key, str) and key.strip():
            target[key] = value


def _merge_annotations_into_metadata(metadata, annotations_dict):
    _merge_kv_into_metadata(metadata, annotations_dict, C.ANNOTATIONS)


def _merge_labels_into_metadata(metadata, labels_dict):
    _merge_kv_into_metadata(metadata, labels_dict, C.LABELS)


def apply_additional_labels_annotations_to_metadata(metadata, role_config):
    if not isinstance(role_config, dict):
        return
    additional_annotations = role_config.get(C.ADDITIONAL_ANNOTATIONS)
    _merge_annotations_into_metadata(metadata, additional_annotations)
    additional_labels = role_config.get(C.ADDITIONAL_LABELS)
    _merge_labels_into_metadata(metadata, additional_labels)


def apply_additional_labels_annotations(workload, role_config):
    if not isinstance(workload, dict):
        return
    apply_additional_labels_annotations_to_metadata(workload.get(C.METADATA), role_config)
    pod_template = workload.get(C.SPEC, {}).get(C.TEMPLATE, {})
    apply_additional_labels_annotations_to_metadata(pod_template.get(C.METADATA), role_config)
