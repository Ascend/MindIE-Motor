# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
import os

import lib.constant as C
from lib.scaling_policy import build_hpa_spec
from lib.utils import (
    apply_coordinator_infer_node_port,
    apply_coordinator_obs_node_port,
    apply_controller_observability_node_port,
    apply_node_selector_override,
    apply_service_port,
    apply_template_spec,
    generate_unique_id,
    get_coordinator_service_name,
    is_observability_service_name,
    load_yaml,
    logger,
    write_yaml,
    obtain_engine_instance_total,
    obtain_engine_e_instance_total,
    apply_volcano_queue_annotations,
    get_config_key,
    resolve_workload_image,
)
from lib.generator import coordinator, k8s_utils
from lib.generator.k8s_utils import (
    set_controller_service,
    set_coordinator_service,
    set_coordinator_infer_service,
    set_coordinator_obs_service,
    set_kv_conductor_service,
    set_rbac_namespace,
    set_workload_service_accounts,
    extract_rbac_resources,
    apply_sp_block_annotation,
)
from lib.service_identity import apply_to_infer_service, coordinator_app_label, infer_set_name
from lib.generator.engine import (
    build_engine_env_items,
    set_container_npu,
    set_weight_mount,
    is_hybrid_deploy,
    build_engine_node_selector,
    apply_a5_workload,
    apply_a5_engine_pod_config,
    apply_a5_dns_config,
    apply_engine_ft_labels,
)
from lib.generator.kv_cache_store import (
    normalize_kv_cache_store_config,
    gen_kv_store_env,
)
from lib.generator.storage import apply_storage_volumes, apply_dshm_size
from lib.container_ipc import apply_k8s_host_ipc
from lib.generator.kv_conductor import gen_kv_conductor_identity_env, normalize_kv_conductor_config
from lib.generator.render import configure_render_sidecar
from lib.container_snapshot import configure_container_snapshot
from lib.ccae import ccae_reporter_enabled


def get_infer_role(infer_service_set, role_name):
    """Get role by name from InferServiceSet spec.template.roles."""
    roles = infer_service_set.get(C.SPEC, {}).get(C.TEMPLATE, {}).get(C.ROLES, [])
    for role in roles:
        if role.get(C.NAME) == role_name:
            return role
    return None


def set_container_env(container, env_list):
    """Append or update env vars in container."""
    if C.ENV not in container:
        container[C.ENV] = []
    existing_names = {e[C.NAME] for e in container[C.ENV] if isinstance(e, dict) and C.NAME in e}
    for env_item in env_list:
        name = env_item.get(C.NAME)
        if name not in existing_names:
            container[C.ENV].append(env_item)
            existing_names.add(name)


def _coordinator_peer_service_dns(infer_service_doc, namespace):
    infer_service_name = infer_service_doc[C.METADATA][C.NAME]
    peer_service_name = f"{C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME}-{infer_service_name}-0-{C.COORDINATOR}"
    return f"{peer_service_name}.{namespace}.svc.cluster.local"


def _configure_dual_active_anti_affinity(template):
    # The operator does not propagate Deployment strategy. Scope isolation to this
    # render so a new revision can surge beside the old Pods on the same two nodes.
    revision_key = "motor.mindie.io/coordinator-revision"
    labels = template.setdefault(C.METADATA, {}).setdefault(C.LABELS, {})
    revision = generate_unique_id()
    labels[revision_key] = revision
    anti_affinity = template[C.SPEC].setdefault("affinity", {}).setdefault("podAntiAffinity", {})
    terms = anti_affinity.setdefault("requiredDuringSchedulingIgnoredDuringExecution", [])
    terms.append(
        {
            "labelSelector": {"matchLabels": {revision_key: revision}},
            "topologyKey": "kubernetes.io/hostname",
        }
    )


def _find_infer_service_set_doc(all_docs):
    for doc in all_docs:
        if doc and doc.get(C.KIND) == "InferServiceSet":
            return doc
    raise ValueError("InferServiceSet document not found in infer_service_template.yaml")


def _configure_control_role(infer_doc, user_config, role_name, config_key):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    role = get_infer_role(infer_doc, role_name)
    if not role:
        return None
    apply_template_spec(role, user_config.get(config_key, {}))
    role[C.REPLICAS] = 1
    cfg = user_config.get(config_key, {})
    standby_cfg = cfg.get(C.STANDBY_CONFIG, {})
    if role_name == C.COORDINATOR:
        replicas = 2 if coordinator.uses_two_replicas(cfg) else 1
    else:
        replicas = 2 if standby_cfg.get(C.ENABLE_MASTER_STANDBY) else 1
    workload_spec = role.setdefault(C.SPEC, {})
    workload_spec[C.REPLICAS] = replicas
    template = workload_spec.setdefault(C.TEMPLATE, {})
    pod_spec = template.setdefault(C.SPEC, {})
    selector_key = {
        C.CONTROLLER: C.CONTROLLER_NODE_SELECTOR,
        C.COORDINATOR: C.COORDINATOR_NODE_SELECTOR,
    }.get(role_name)
    if selector_key:
        apply_node_selector_override(pod_spec, deploy_config, selector_key)
    containers = pod_spec.get(C.CONTAINERS, [])
    if not containers:
        return None
    container = containers[0]
    container[C.IMAGE] = resolve_workload_image(user_config, cfg)
    job_id = deploy_config[C.CONFIG_JOB_ID]
    uuid_spec = generate_unique_id()
    job_name = f"{job_id}-{role_name}-{uuid_spec}"
    set_container_env(container, build_engine_env_items(role_name, deploy_config, job_name))
    apply_a5_dns_config(pod_spec, deploy_config)
    k8s_utils.apply_additional_labels_annotations(role, cfg)
    return container


def _controller_service_kinds(role):
    kinds = []
    for service in (role or {}).get(C.SERVICES) or []:
        if not isinstance(service, dict):
            kinds.append(None)
            continue
        name = (service.get(C.NAME) or "").lower()
        if name == "mindie-motor-service":
            kinds.append("management")
        elif is_observability_service_name(name):
            kinds.append("observability")
        else:
            kinds.append(None)
    return kinds


def _coordinator_service_kinds(role):
    kinds = []
    for service in (role or {}).get(C.SERVICES) or []:
        if not isinstance(service, dict):
            kinds.append(None)
            continue
        name = (service.get(C.NAME) or "").lower()
        if "infer" in name:
            kinds.append("infer")
        elif is_observability_service_name(name):
            kinds.append("observability")
        elif "mgmt" in name:
            kinds.append("management")
        else:
            kinds.append(None)
    return kinds


def _configure_controller_role(infer_doc, user_config):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    api_config = (user_config.get(C.MOTOR_CONTROLLER_CONFIG) or {}).get("api_config") or {}
    role = get_infer_role(infer_doc, C.CONTROLLER)
    service_kinds = _controller_service_kinds(role)
    container = _configure_control_role(infer_doc, user_config, C.CONTROLLER, C.MOTOR_CONTROLLER_CONFIG)
    if role:
        services = role.get(C.SERVICES) or []
        for index, kind in enumerate(service_kinds):
            if kind is None or index >= len(services):
                continue
            service = services[index]
            if not isinstance(service, dict):
                continue
            if kind == "observability":
                apply_service_port(service, api_config.get("observability_api_port"))
                apply_controller_observability_node_port(service, deploy_config)
            elif kind == "management":
                apply_service_port(service, api_config.get("controller_api_port"))
    if container is not None:
        # Pin Coordinator discovery to this service: a sibling service's Coordinator in the
        # same namespace must never be a candidate target.
        set_container_env(
            container,
            [{C.NAME: C.ENV_COORDINATOR_POD_LABEL, C.VALUE: f"{C.APP}={coordinator_app_label()}"}],
        )


def _configure_coordinator_role(infer_doc, user_config):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    config = user_config.get(C.MOTOR_COORDINATOR_CONFIG) or {}
    api_config = config.get("api_config") or {}
    role = get_infer_role(infer_doc, C.COORDINATOR)
    if not role:
        return
    service_kinds = _coordinator_service_kinds(role)
    container = _configure_control_role(infer_doc, user_config, C.COORDINATOR, C.MOTOR_COORDINATOR_CONFIG)

    dual_active = coordinator.dual_active_enabled(config)
    services = role.setdefault(C.SERVICES, []) if dual_active else role.get(C.SERVICES, [])
    if dual_active:
        peer_service = next(
            (
                service
                for service in services
                if isinstance(service, dict) and service.get(C.NAME) == C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME
            ),
            None,
        )
        if peer_service is None:
            peer_service = {
                C.NAME: C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME,
                C.SPEC: coordinator.peer_service_spec(),
            }
            services.append(peer_service)
        coordinator.configure_peer_ports(peer_service, config)

    for index, kind in enumerate(service_kinds):
        if kind is None or index >= len(services):
            continue
        service = services[index]
        if not isinstance(service, dict):
            continue
        if kind == "infer":
            apply_service_port(service, api_config.get("coordinator_api_infer_port"))
            service[C.NAME] = get_coordinator_service_name(deploy_config)
            apply_coordinator_infer_node_port(service, deploy_config)
        elif kind == "observability":
            apply_service_port(service, api_config.get("coordinator_obs_port"))
            apply_coordinator_obs_node_port(service, deploy_config)
        elif kind == "management":
            apply_service_port(service, api_config.get("coordinator_api_mgmt_port"))
            if dual_active:
                service[C.SPEC]["publishNotReadyAddresses"] = True

    if not container:
        return

    coordinator_pod_spec = role[C.SPEC][C.TEMPLATE][C.SPEC]
    weight_path = deploy_config.get(C.WEIGHT_MOUNT_PATH, C.DEFAULT_WEIGHT_MOUNT_PATH)
    set_weight_mount(coordinator_pod_spec, container, weight_path, read_only=True)

    coordinator_env = list(k8s_utils.build_kv_store_env_items())
    if k8s_utils.g_kv_conductor_enabled:
        coordinator_env.append(
            {
                C.NAME: C.ENV_KV_CONDUCTOR_SERVICE,
                C.VALUE: k8s_utils.g_kv_conductor_service,
            }
        )

    if coordinator_env:
        set_container_env(container, coordinator_env)

    workload_spec = role[C.SPEC]
    pod_spec = workload_spec[C.TEMPLATE][C.SPEC]
    if dual_active:
        peer_dns = _coordinator_peer_service_dns(infer_doc, deploy_config[C.CONFIG_JOB_ID])
        coordinator.set_peer_identity(container, peer_dns, k8s_utils.g_coordinator_infer_service)
        coordinator.configure_dual_drain(pod_spec, container)
        _configure_dual_active_anti_affinity(workload_spec[C.TEMPLATE])
    configure_render_sidecar(pod_spec, user_config)


def _apply_infer_node_selector_and_sp_block(user_config, pod_spec, template, pods_key, npu_key, node_type):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    hardware_type = deploy_config.get(C.HARDWARE_TYPE, C.HARDWARE_TYPE_800I_A2)
    pod_spec[C.NODE_SELECTOR] = build_engine_node_selector(user_config, node_type, pod_spec.get(C.NODE_SELECTOR))

    if hardware_type in C.HARDWARE_TYPE_A3 or hardware_type in C.HARDWARE_TYPE_A5:
        # CRD uses StatefulSet; MindCluster sp-block differs from Deployment (see engine.py multi_deployment)
        sp_block_num = int(deploy_config.get(pods_key, 1)) * int(deploy_config.get(npu_key, 1))
        apply_sp_block_annotation(template.setdefault(C.METADATA, {}), sp_block_num, hardware_type)
    if hardware_type in C.HARDWARE_TYPE_A5:
        apply_a5_workload(template, deploy_config)


def _zero_engine_role_replicas(infer_doc, user_config, role_name):
    role = get_infer_role(infer_doc, role_name)
    if role:
        role[C.REPLICAS] = 0
    if user_config:
        k8s_utils.apply_additional_labels_annotations(role, user_config.get(get_config_key(role_name), {}))


def _build_scaling_policy(role_name, policy_cfg, default_max_replicas, namespace="", instance_name=""):
    """Build the InferServiceSet HPA wrapper, preserving its defaults and selectors."""
    selector = (
        {
            "kubernetes_namespace": namespace,
            "infer_huawei_com_inferservice_name": instance_name,
        }
        if namespace or instance_name
        else None
    )
    return {"type": "HPA", C.SPEC: build_hpa_spec(role_name, policy_cfg, default_max_replicas, selector=selector)}


def _apply_scaling_policy(role, user_config, role_name, infer_name=""):
    """Render optional user_config scaling_policy section into the role's scalingPolicy field.

    When scaling_policy is absent or empty, the role is left untouched so the generated
    yaml stays identical to deployments without this feature.
    """
    scaling_policy = (user_config or {}).get(C.SCALING_POLICY)
    if not scaling_policy:
        return
    if not isinstance(scaling_policy, dict):
        raise ValueError(f"'{C.SCALING_POLICY}' in user config must be a dict")
    policy_cfg = scaling_policy.get(role_name)
    if policy_cfg is None:
        return
    deploy_config = user_config.get(C.MOTOR_DEPLOY_CONFIG, {})
    namespace = deploy_config.get(C.CONFIG_JOB_ID, "")
    instance_name = f"{infer_name}-0" if infer_name else ""
    role[C.SCALING_POLICY_FIELD] = _build_scaling_policy(
        role_name, policy_cfg, role.get(C.REPLICAS, 1), namespace, instance_name
    )


def _configure_engine_role(infer_doc, user_config, infer_name, role_name):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    role = get_infer_role(infer_doc, role_name)
    if not role:
        return
    apply_template_spec(role, user_config.get(get_config_key(role_name), {}))
    prefix = None
    if role_name == C.ROLE_UNION:
        prefix = C.HYBRID_ENGINE_PREFIX
        instances_key = C.HYBRID_INSTANCES_NUM
        pods_key = C.SINGLE_HYBRID_INSTANCE_POD_NUM
        npu_key = C.HYBRID_POD_NPU_NUM
        env_role = C.ROLE_UNION
    else:
        prefix_map = {C.ROLE_PREFILL: "p", C.ROLE_DECODE: "d", C.ROLE_ENCODE: "e"}
        prefix = prefix_map.get(role_name)
        if not prefix:
            return
        instances_key = f"{prefix}_instances_num"
        pods_key = f"single_{prefix}_instance_pod_num"
        npu_key = f"{prefix}_pod_npu_num"
        env_role = role_name

    total_instances = int(deploy_config.get(instances_key, 1))
    single_instance = int(deploy_config.get(pods_key, 1))
    role[C.REPLICAS] = total_instances
    workload_spec = role.setdefault(C.SPEC, {})
    workload_spec[C.REPLICAS] = single_instance
    selector = workload_spec.setdefault(C.SELECTOR, {}).setdefault(C.MATCHLABELS, {})
    selector[C.APP] = infer_name
    template = workload_spec.setdefault(C.TEMPLATE, {})
    template.setdefault(C.METADATA, {}).setdefault(C.LABELS, {})[C.APP] = infer_name
    apply_engine_ft_labels(role, user_config, role_name)
    apply_volcano_queue_annotations(template.setdefault(C.METADATA, {}), deploy_config)
    pod_spec = template.setdefault(C.SPEC, {})
    containers = pod_spec.get(C.CONTAINERS, [])
    if not containers:
        return
    container = containers[0]
    container[C.IMAGE] = resolve_workload_image(user_config, user_config.get(get_config_key(role_name), {}))
    container[C.NAME] = infer_name
    job_id = deploy_config[C.CONFIG_JOB_ID]
    job_name_base = f"{job_id}-{infer_name}"
    set_container_env(
        container,
        build_engine_env_items(env_role, deploy_config, job_name_base, include_kv_store=True),
    )
    k8s_utils.apply_scale_in_drain_grace(pod_spec, user_config)
    npu_num = int(deploy_config.get(npu_key, 1))
    set_container_npu(container, npu_num, deploy_config)
    weight_path = deploy_config.get(C.WEIGHT_MOUNT_PATH, C.DEFAULT_WEIGHT_MOUNT_PATH)
    set_weight_mount(pod_spec, container, weight_path)
    apply_storage_volumes(pod_spec, container, user_config)
    apply_dshm_size(pod_spec, user_config)
    apply_k8s_host_ipc(pod_spec, k8s_utils.g_host_ipc_enabled)
    apply_a5_engine_pod_config(pod_spec, container, deploy_config, user_config=user_config, role=role_name)
    _apply_infer_node_selector_and_sp_block(user_config, pod_spec, template, pods_key, npu_key, prefix)
    k8s_utils.apply_additional_labels_annotations(role, user_config.get(get_config_key(role_name), {}))
    _apply_scaling_policy(role, user_config, role_name, infer_name)


def _set_role_primary_service_port(role, service_port):
    services = role.get(C.SERVICES, [])
    if not services:
        raise ValueError(f"Service definition not found for role '{role.get(C.NAME)}' in infer_service_template.yaml")
    ports = services[0].get(C.SPEC, {}).get(C.PORTS, [])
    if not ports:
        raise ValueError(f"Missing required service ports for role '{role.get(C.NAME)}' in infer_service_template.yaml")
    ports[0][C.PORT] = service_port
    ports[0][C.TARGET_PORT] = service_port


def _configure_kv_store_role(infer_doc, user_config):
    role = get_infer_role(infer_doc, C.ROLE_KV_STORE)
    if not role:
        return
    apply_template_spec(role, user_config.get(C.KV_CACHE_STORE_CONFIG, {}))
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    workload_spec = role.setdefault(C.SPEC, {})
    template = workload_spec.setdefault(C.TEMPLATE, {})
    pod_spec = template.setdefault(C.SPEC, {})
    apply_node_selector_override(pod_spec, deploy_config, C.KV_POOL_NODE_SELECTOR)
    containers = pod_spec.get(C.CONTAINERS, [])
    if containers:
        containers[0][C.IMAGE] = deploy_config[C.IMAGE_NAME]
    if not k8s_utils.g_kv_store_enabled:
        role[C.REPLICAS] = 0
        workload_spec[C.REPLICAS] = 1
        return

    kv_store_config = normalize_kv_cache_store_config(user_config)
    backend = kv_store_config.get(C.KV_STORE_BACKEND, C.DEFAULT_KV_STORE_BACKEND)
    # Yuanrong uses per-P/D Workers and has no central kv_store role.
    if backend == C.YUANRONG_STORE_BACKEND or not k8s_utils.g_kv_store_deploy_pod:
        role[C.REPLICAS] = 0
        workload_spec[C.REPLICAS] = 1
        return

    role[C.REPLICAS] = 1
    workload_spec[C.REPLICAS] = 1
    _set_role_primary_service_port(role, kv_store_config[C.KV_CACHE_STORE_PORT])
    # Sync memcache MetaService ports from config (port indices 1,2 in template)
    if backend == C.MMC_STORE_BACKEND:
        services = role.get(C.SERVICES, [])
        if services:
            ports = services[0].get(C.SPEC, {}).get(C.PORTS, [])
            if len(ports) > 1:
                config_store_port = kv_store_config.get(C.MMC_CONFIG_STORE_PORT_KEY, C.DEFAULT_MMC_CONFIG_STORE_PORT)
                ports[1][C.PORT] = config_store_port
                ports[1][C.TARGET_PORT] = config_store_port
            if len(ports) > 2:
                metrics_port = kv_store_config.get(C.MMC_METRICS_PORT_KEY, C.DEFAULT_MMC_METRICS_PORT)
                ports[2][C.PORT] = metrics_port
                ports[2][C.TARGET_PORT] = metrics_port
    if not containers:
        return
    container = containers[0]
    set_container_env(container, gen_kv_store_env(kv_store_config))
    k8s_utils.apply_additional_labels_annotations(role, kv_store_config)


def _configure_kv_conductor_role(infer_doc, user_config):
    role = get_infer_role(infer_doc, C.ROLE_KV_CONDUCTOR)
    if not role:
        return
    apply_template_spec(role, user_config.get(C.KV_CONDUCTOR_CONFIG, {}))
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    workload_spec = role.setdefault(C.SPEC, {})
    template = workload_spec.setdefault(C.TEMPLATE, {})
    pod_spec = template.setdefault(C.SPEC, {})
    apply_node_selector_override(pod_spec, deploy_config, C.KV_CONDUCTOR_NODE_SELECTOR)
    containers = pod_spec.get(C.CONTAINERS, [])
    if containers:
        containers[0][C.IMAGE] = resolve_workload_image(user_config, user_config.get(C.KV_CONDUCTOR_CONFIG))
    if not k8s_utils.g_kv_conductor_enabled:
        role[C.REPLICAS] = 0
        workload_spec[C.REPLICAS] = 1
        return

    kv_conductor_config = normalize_kv_conductor_config(user_config)
    role[C.REPLICAS] = 1
    workload_spec[C.REPLICAS] = 1
    _set_role_primary_service_port(role, kv_conductor_config[C.KV_CONDUCTOR_PORT])
    if not containers:
        return
    container = containers[0]
    set_container_env(
        container,
        [{C.NAME: C.ENV_KVS_MASTER_SERVICE, C.VALUE: k8s_utils.g_kv_store_service}]
        + gen_kv_conductor_identity_env(kv_conductor_config),
    )
    k8s_utils.apply_additional_labels_annotations(role, kv_conductor_config)


def _ccae_reporter_port(user_config, section_key, key, default):
    section = user_config.get(section_key)
    api = section.get("api_config") if isinstance(section, dict) else None
    if not isinstance(api, dict):
        return default
    value = api.get(key)
    if value is None or value == "" or isinstance(value, bool):
        return default
    try:
        port = int(value)
    except (TypeError, ValueError):
        return default
    return port if 0 < port <= 65535 else default


def _configure_ccae_reporter_role(infer_doc, user_config):
    """Run the Reporter as an InferServiceSet role, following the CR lifecycle."""
    role = get_infer_role(infer_doc, "ccae-reporter")
    if not role:
        return
    if not ccae_reporter_enabled(user_config):
        role[C.REPLICAS] = 0
        return

    role[C.REPLICAS] = 1
    workload_spec = role.setdefault(C.SPEC, {})
    workload_spec[C.REPLICAS] = 1
    containers = workload_spec.get(C.TEMPLATE, {}).get(C.SPEC, {}).get(C.CONTAINERS, [])
    if not containers:
        return
    container = containers[0]

    controller_port = _ccae_reporter_port(
        user_config, C.MOTOR_CONTROLLER_CONFIG, "controller_api_port", C.DEFAULT_CONTROLLER_API_PORT
    )
    controller_obs_port = _ccae_reporter_port(
        user_config, C.MOTOR_CONTROLLER_CONFIG, "observability_api_port", C.DEFAULT_CONTROLLER_OBS_PORT
    )
    coordinator_obs_port = _ccae_reporter_port(
        user_config, C.MOTOR_COORDINATOR_CONFIG, "coordinator_obs_port", C.DEFAULT_COORDINATOR_OBS_PORT
    )

    services = role.get(C.SERVICES) or []

    def _role_app_label(role_name):
        target = get_infer_role(infer_doc, role_name)
        if not target:
            return None
        labels = target.get(C.SPEC, {}).get(C.TEMPLATE, {}).get(C.METADATA, {}).get("labels", {})
        return labels.get(C.APP)

    controller_label = _role_app_label(C.CONTROLLER)
    coordinator_label = _role_app_label(C.COORDINATOR)
    for service in services:
        if not isinstance(service, dict):
            continue
        name = (service.get(C.NAME) or "").lower()
        selector = service.setdefault(C.SPEC, {}).setdefault("selector", {})
        if "controller" in name and controller_label:
            selector[C.APP] = controller_label
        elif "coordinator" in name and coordinator_label:
            selector[C.APP] = coordinator_label
        ports = service.get(C.SPEC, {}).get(C.PORTS, [])
        if not ports:
            continue
        for port_entry in ports:
            if not isinstance(port_entry, dict):
                continue
            port_name = (port_entry.get(C.NAME) or "").lower()
            if "controller" in name and port_name != "observability":
                port_entry[C.TARGET_PORT] = controller_port
            elif "controller" in name:
                port_entry[C.TARGET_PORT] = controller_obs_port
            else:
                port_entry[C.TARGET_PORT] = coordinator_obs_port

    infer_name = infer_doc.get(C.METADATA, {}).get(C.NAME, "mindie-server")
    namespace = infer_doc.get(C.METADATA, {}).get(C.NAMESPACE, "")
    role_name = role.get(C.NAME, "ccae-reporter")
    controller_fqdn = ""
    coordinator_fqdn = ""
    for service in services:
        if not isinstance(service, dict):
            continue
        name = service.get(C.NAME, "")
        fqdn = f"{name}-{infer_name}-0-{role_name}.{namespace}.svc.cluster.local"
        if "controller" in name:
            controller_fqdn = fqdn
        elif "coordinator" in name:
            coordinator_fqdn = fqdn

    set_container_env(
        container,
        [
            {C.NAME: C.ENV_CONTROLLER_SERVICE_HOST, C.VALUE: controller_fqdn},
            {C.NAME: C.ENV_CONTROLLER_API_PORT, C.VALUE: str(C.DEFAULT_CONTROLLER_API_PORT)},
            {C.NAME: C.ENV_CONTROLLER_OBS_PORT, C.VALUE: str(C.DEFAULT_CONTROLLER_OBS_PORT)},
            {C.NAME: C.ENV_COORDINATOR_SERVICE_HOST, C.VALUE: coordinator_fqdn},
            {C.NAME: C.ENV_COORDINATOR_OBS_PORT, C.VALUE: str(C.DEFAULT_COORDINATOR_OBS_PORT)},
            {C.NAME: C.ENV_CCAE_REPORTER_LOG_UPLOAD, C.VALUE: C.CCAE_REPORTER_LOG_UPLOAD_DISABLED},
        ],
    )


def _set_scaling_policy_scope(infer_doc: dict, namespace: str) -> None:
    """Scope opted-in HPA metrics to the generated single InferService instance.

    Infer Operator names the instance expanded from an InferServiceSet as
    ``{InferServiceSet.name}-{index}``. The deployer renders one set replica,
    so the generated instance name is ``{name}-0``. Only labels already
    present in the template are synchronized; missing labels are not injected.
    """
    infer_name = infer_doc.get(C.METADATA, {}).get(C.NAME, "mindie-server")
    instance_name = f"{infer_name}-0"
    for role in infer_doc.get(C.SPEC, {}).get(C.TEMPLATE, {}).get(C.ROLES, []):
        policy = role.get("scalingPolicy") or {}
        if policy.get("type") != "HPA":
            continue
        for metric in policy.get(C.SPEC, {}).get("metrics", []):
            if metric.get("type") != "External":
                continue
            metric_conf = (metric.get("external") or {}).get("metric") or {}
            selector = metric_conf.get(C.SELECTOR) or {}
            labels = selector.get(C.MATCHLABELS) or {}
            if "kubernetes_namespace" in labels:
                labels["kubernetes_namespace"] = namespace
            if "infer_huawei_com_inferservice_name" in labels:
                labels["infer_huawei_com_inferservice_name"] = instance_name


def _append_extra_container_env(infer_doc, deploy_config):
    roles_by_config_key = {
        f"{role[C.NAME].replace('-', '_')}_extra_container_env": role for role in infer_doc[C.SPEC][C.TEMPLATE][C.ROLES]
    }
    for config_key, extra_env in deploy_config.items():
        if not config_key.endswith("_extra_container_env"):
            continue
        if config_key not in roles_by_config_key:
            raise ValueError(f"{config_key}: no matching InferServiceSet role")
        if not isinstance(extra_env, dict):
            raise ValueError(f"{config_key} must be an object")
        if not extra_env:
            continue
        role = roles_by_config_key[config_key]
        container = role[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
        env = container.setdefault(C.ENV, [])
        existing_names = {item[C.NAME] for item in env}
        for name, value in extra_env.items():
            if not name or "=" in name or any(ord(char) < 32 or ord(char) > 126 for char in name):
                raise ValueError(f"{config_key}: invalid environment variable name {name!r}")
            if name in existing_names:
                raise ValueError(f"{config_key}: {name} already exists in container env")
            if isinstance(value, str):
                env.append({C.NAME: name, C.VALUE: value})
            elif (
                isinstance(value, dict)
                and set(value) == {"valueFrom"}
                and isinstance(value["valueFrom"], dict)
                and value["valueFrom"]
            ):
                env.append({C.NAME: name, "valueFrom": value["valueFrom"]})
            else:
                raise ValueError(f"{config_key}.{name} must be a string or an object containing valueFrom")


def _apply_role_scheduling(infer_doc, deploy_config):
    """Apply explicitly configured role priorities and Pod fault-scheduling labels."""
    template = infer_doc[C.SPEC][C.TEMPLATE]
    roles = {role[C.NAME]: role for role in template[C.ROLES]}
    for key in ("priority_scheduling", "fault_scheduling"):
        values = deploy_config.get(key, {})
        if not isinstance(values, dict):
            raise ValueError(f"motor_deploy_config.{key} must map role names to values")
        for name, value in values.items():
            if name not in roles:
                raise ValueError(f"{key}: unknown InferServiceSet role {name!r}")
            role = roles[name]
            if key == "priority_scheduling":
                if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 32:
                    raise ValueError(f"{key}.{name} must be an integer from 1 to 32")
                template.setdefault("schedulingStrategy", {})["type"] = "Priority"
                role["priority"] = value
            else:
                if value not in (
                    "grace",
                    "force",
                    "external-grace",
                    "external-force",
                    C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED,
                    "off",
                ):
                    raise ValueError(f"{key}.{name}: unsupported fault-scheduling value {value!r}")
                labels = role[C.SPEC][C.TEMPLATE].setdefault(C.METADATA, {}).setdefault(C.LABELS, {})
                labels[C.FAULT_SCHEDULING_LABEL] = value


def generate_yaml_infer_service_set(input_yaml, output_file, user_config):
    """Generate InferServiceSet yaml from template and user_config."""
    logger.info("Generating InferServiceSet YAML from %s to %s", input_yaml, output_file)
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    all_docs = load_yaml(input_yaml, False)
    if not isinstance(all_docs, list):
        all_docs = [all_docs]
    namespace = deploy_config[C.CONFIG_JOB_ID]
    infer_doc = _find_infer_service_set_doc(all_docs)
    # Must run before the roles are configured: the InferServiceSet name is what the CRD
    # derives every pod and Service name from, so renaming it here makes them all follow.
    apply_to_infer_service(infer_doc)
    infer_name = infer_doc.get(C.METADATA, {}).get(C.NAME, "mindie-server")
    accounts = set_rbac_namespace(extract_rbac_resources(all_docs), namespace)
    set_workload_service_accounts(infer_doc, accounts)
    infer_doc[C.METADATA][C.NAMESPACE] = namespace
    _set_scaling_policy_scope(infer_doc, namespace)
    # Must call before engine config so g_mmc_local_service_mode is set
    # when build_engine_env_items() reads it. Second call in _configure_kv_store_role is idempotent.
    if k8s_utils.g_kv_store_enabled:
        normalize_kv_cache_store_config(user_config)
    _apply_role_scheduling(infer_doc, deploy_config)
    _configure_controller_role(infer_doc, user_config)
    k8s_utils.add_scale_in_reader(all_docs, user_config, namespace, get_infer_role(infer_doc, C.CONTROLLER))
    _configure_coordinator_role(infer_doc, user_config)
    if C.E_INSTANCES_NUM in deploy_config:
        _configure_engine_role(infer_doc, user_config, infer_name, C.ROLE_ENCODE)
    else:
        _zero_engine_role_replicas(infer_doc, user_config, C.ROLE_ENCODE)
    if is_hybrid_deploy(deploy_config):
        _configure_engine_role(infer_doc, user_config, infer_name, C.ROLE_UNION)
        _zero_engine_role_replicas(infer_doc, user_config, C.ROLE_PREFILL)
        _zero_engine_role_replicas(infer_doc, user_config, C.ROLE_DECODE)
    else:
        _configure_engine_role(infer_doc, user_config, infer_name, C.ROLE_PREFILL)
        _configure_engine_role(infer_doc, user_config, infer_name, C.ROLE_DECODE)
        _zero_engine_role_replicas(infer_doc, user_config, C.ROLE_UNION)
    _configure_kv_store_role(infer_doc, user_config)
    _configure_kv_conductor_role(infer_doc, user_config)
    for role in infer_doc[C.SPEC][C.TEMPLATE][C.ROLES]:
        if role[C.NAME] in (C.ROLE_ENCODE, C.ROLE_PREFILL, C.ROLE_DECODE, C.ROLE_UNION):
            k8s_utils.configure_pod_log_identity(role[C.SPEC][C.TEMPLATE][C.SPEC])
    _configure_ccae_reporter_role(infer_doc, user_config)
    configure_container_snapshot(infer_doc, user_config)
    _append_extra_container_env(infer_doc, deploy_config)
    for name, requested in deploy_config.get("fault_scheduling", {}).items():
        role = get_infer_role(infer_doc, name)
        labels = role[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS]
        effective = labels.get(C.FAULT_SCHEDULING_LABEL)
        if effective != requested:
            raise ValueError(f"fault_scheduling.{name}={requested!r} conflicts with rendered value {effective!r}")
    os.makedirs(os.path.dirname(output_file), exist_ok=True)
    write_yaml(all_docs, output_file, False)
    k8s_utils.g_generate_yaml_list.append(output_file)


def init_infer_service_domain_name(infer_service_template_yaml, deploy_config, user_config=None):
    """
    Set g_controller_service and g_coordinator_*_service for CRD InferServiceSet mode.
    CRD creates services with naming: {service_name}-{infer_service_set_name}-0-{role_name}
    """
    all_docs = load_yaml(infer_service_template_yaml, False)
    if not isinstance(all_docs, list):
        all_docs = [all_docs]
    infer_doc = _find_infer_service_set_doc(all_docs)
    # Reads the template, not the generated yaml, so apply the same rename that
    # generate_yaml_infer_service_set does to the set name.
    infer_name = infer_set_name(infer_doc.get(C.METADATA, {}).get(C.NAME, "mindie-server"))
    namespace = deploy_config[C.CONFIG_JOB_ID]

    def _build_fqdn(service, role_name_val):
        service_name = service.get(C.NAME, "")
        full_service_name = f"{service_name}-{infer_name}-0-{role_name_val}"
        return f"{full_service_name}.{namespace}.svc.cluster.local"

    def get_service_fqdn_for_role(role_name):
        """Return the first service's FQDN for non-coordinator roles."""
        role = get_infer_role(infer_doc, role_name)
        if not role:
            return None
        services = role.get(C.SERVICES, [])
        if not services:
            return None
        service = services[0]
        role_name_val = role.get(C.NAME, role_name)
        return _build_fqdn(service, role_name_val)

    def get_coordinator_fqdns():
        """Return the coordinator role's infer/mgmt/obs FQDNs.

        Match by role/service name, not by the template's 1025/1026/1027 port
        values: users may change api_config ports and the template must not
        silently stop discovering its own services.
        """
        role = get_infer_role(infer_doc, C.COORDINATOR)
        if not role:
            return {}
        services = role.get(C.SERVICES, [])
        role_name_val = role.get(C.NAME, C.COORDINATOR)
        result = {}
        for svc in services:
            name = (svc.get(C.NAME) or "").lower()
            if "infer" in name:
                key = "infer"
                svc = {**svc, C.NAME: get_coordinator_service_name(deploy_config)}
            elif is_observability_service_name(name):
                key = "obs"
            elif "mgmt" in name:
                key = "mgmt"
            else:
                continue
            result.setdefault(key, _build_fqdn(svc, role_name_val))
        if "infer" not in result and services:
            svc = {**services[0], C.NAME: get_coordinator_service_name(deploy_config)}
            result["infer"] = _build_fqdn(svc, role_name_val)
        return result

    controller_service = get_service_fqdn_for_role(C.CONTROLLER)
    coord_fqdns = get_coordinator_fqdns()
    if not controller_service or not coord_fqdns:
        raise ValueError("Controller or coordinator role not found in infer_service_template.yaml")
    set_controller_service(controller_service)
    set_coordinator_service(coord_fqdns.get("mgmt", ""))
    set_coordinator_infer_service(coord_fqdns.get("infer", ""))
    set_coordinator_obs_service(coord_fqdns.get("obs", ""))

    kv_store_role = get_infer_role(infer_doc, C.ROLE_KV_STORE)
    if kv_store_role and kv_store_role.get(C.SERVICES):
        from lib.generator.kv_cache_store import apply_kv_store_service_domain  # pylint: disable=cyclic-import

        apply_kv_store_service_domain(
            deploy_config,
            user_config,
            infer_service_template_yaml=infer_service_template_yaml,
        )

    kv_conductor_service = get_service_fqdn_for_role(C.ROLE_KV_CONDUCTOR)
    if kv_conductor_service:
        set_kv_conductor_service(kv_conductor_service)


def update_infer_service_replicas_only(infer_service_yaml_path, deploy_config, user_config=None):
    """Update engine role.replicas in infer_service.yaml for scaling (union or prefill/decode)."""
    logger.info("Updating InferServiceSet instance replicas in %s", infer_service_yaml_path)
    all_docs = load_yaml(infer_service_yaml_path, False)
    if not isinstance(all_docs, list):
        all_docs = [all_docs]
    infer_doc = _find_infer_service_set_doc(all_docs)
    _set_scaling_policy_scope(infer_doc, deploy_config[C.CONFIG_JOB_ID])

    e_total = obtain_engine_e_instance_total(deploy_config)
    encode_role = get_infer_role(infer_doc, C.ROLE_ENCODE)
    if encode_role:
        encode_role[C.REPLICAS] = e_total

    if is_hybrid_deploy(deploy_config):
        union_role = get_infer_role(infer_doc, C.ROLE_UNION)
        if not union_role:
            raise ValueError(
                "union role not found in infer_service.yaml. "
                "Regenerate infer_service.yaml with PD hybrid CRD deploy first."
            )
        union_role[C.REPLICAS] = int(deploy_config[C.HYBRID_INSTANCES_NUM])
    else:
        p_total, d_total = obtain_engine_instance_total(deploy_config)
        prefill_role = get_infer_role(infer_doc, C.ROLE_PREFILL)
        if prefill_role:
            prefill_role[C.REPLICAS] = p_total
        decode_role = get_infer_role(infer_doc, C.ROLE_DECODE)
        if decode_role:
            decode_role[C.REPLICAS] = d_total
        _zero_engine_role_replicas(infer_doc, user_config, C.ROLE_UNION)

    os.makedirs(os.path.dirname(infer_service_yaml_path), exist_ok=True)
    write_yaml(all_docs, infer_service_yaml_path, False)
    k8s_utils.g_generate_yaml_list.append(infer_service_yaml_path)
