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

import lib.constant as C
from lib.utils import (
    apply_node_selector_override,
    generate_unique_id,
    get_pd_heterogeneous_chip_name,
    load_yaml,
    write_yaml,
    logger,
    modify_log_mount,
    obtain_engine_instance_total,
    obtain_engine_e_instance_total,
    apply_volcano_queue_annotations,
    get_config_key,
    apply_template_spec,
    resolve_workload_image,
    read_json,
)
from lib.container_ipc import apply_k8s_host_ipc, host_ipc_enabled
from lib.runtime_env import needs_memcache_provider_lock
from lib.generator import k8s_utils
from lib.generator.k8s_utils import set_engine_base_name, modify_sp_block_num, apply_additional_labels_annotations
from lib.generator.storage import apply_storage_volumes, apply_dshm_size
from lib.a5_host_nic import (
    env_file_requests_a5_host_nic_overlay,
    env_file_requests_a5_ubg_host_network,
)


def _pop_ring_controller_atlas_from_labels(labels):
    if isinstance(labels, dict):
        labels.pop(C.RING_CONTROLLER_ATLAS_LABEL, None)


def _apply_a5_schedule_policy_annotation(template_metadata, hardware_type):
    template_metadata.setdefault(C.ANNOTATIONS, {})[C.HUAWEI_SCHEDULE_POLICY_ANNOTATION] = C.A5_SCHEDULE_POLICY
    logger.info(
        "Applied A5 annotation %s=%s for hardware_type=%s",
        C.HUAWEI_SCHEDULE_POLICY_ANNOTATION,
        C.A5_SCHEDULE_POLICY,
        hardware_type,
    )


def _append_a5_host_path_volumes(pod_spec, container, *, host_nic_overlay, auto_gen_hccl_root_info, provider_lock):
    """Mount the host paths required by this A5 engine."""
    existing_volume_names = {volume[C.NAME] for volume in pod_spec.get(C.VOLUMES, []) if C.NAME in volume}
    existing_mount_names = {mount[C.NAME] for mount in container.get(C.VOLUME_MOUNTS, []) if C.NAME in mount}
    volume_defs = list(C.A5_HOST_PATH_VOLUMES)
    if provider_lock:
        volume_defs.append(
            {C.NAME: "memcache-provider", C.PATH: C.A5_MEMCACHE_PROVIDER_DIR, "type": "DirectoryOrCreate"}
        )
    # Opt-in only: UBOE/UBG (AGRC protocol_desc). roce:device does not opt in.
    # UBOE/UB must not mount hixlep; that path builds endpoints for the wrong cards.
    if host_nic_overlay:
        volume_defs = [item for item in volume_defs if item.get(C.NAME) != "hixlep"]
        volume_defs.extend(C.A5_HOST_PATH_VOLUMES_HOST_NIC)
    for volume_def in volume_defs:
        volume_name = volume_def[C.NAME]
        if auto_gen_hccl_root_info and volume_name == "hccl-rootinfo":
            continue
        if volume_name not in existing_volume_names:
            host_path_source = {C.PATH: volume_def[C.PATH]}
            host_path_type = volume_def.get("type")
            if host_path_type:
                host_path_source["type"] = host_path_type
            pod_spec[C.VOLUMES].append({C.NAME: volume_name, C.HOST_PATH: host_path_source})
            existing_volume_names.add(volume_name)
        if volume_name not in existing_mount_names:
            container[C.VOLUME_MOUNTS].append(
                {C.NAME: volume_name, C.MOUNT_PATH: volume_def.get("mountPath", volume_def[C.PATH])}
            )
            existing_mount_names.add(volume_name)


def update_host_ipc_from_env(env_config_path: str | None) -> None:
    """Refresh engine mount and IPC settings for each deployment or scaling operation."""
    k8s_utils.g_host_ipc_enabled = False
    env_config = read_json(env_config_path) if env_config_path else {}
    k8s_utils.g_engine_env_config = env_config
    k8s_utils.g_host_ipc_enabled = host_ipc_enabled(env_config)


def update_a5_host_nic_overlay_from_env(env_config_path):
    """Read env.json and set overlay / UBG hostNetwork flags for YAML generation."""
    enabled = env_file_requests_a5_host_nic_overlay(env_config_path)
    ubg = env_file_requests_a5_ubg_host_network(env_config_path)
    k8s_utils.g_a5_host_nic_overlay = enabled
    # UBG needs hostNetwork (Docker --net=host). UBOE stays on CNI (!1050).
    k8s_utils.g_a5_ubg_host_network = bool(enabled and ubg)
    logger.info(
        "A5 host-nic overlay (AGRC protocol_desc uboe/ub_ctp/ub_rtp:device): %s, UBG hostNetwork (ub_rtp:device): %s",
        enabled,
        k8s_utils.g_a5_ubg_host_network,
    )
    return enabled


def apply_a5_dns_config(pod_spec, deploy_config):
    """Lower ndots so cluster FQDNs resolve directly without corporate search suffixes."""
    hardware_type = deploy_config.get(C.HARDWARE_TYPE) if deploy_config else None
    if hardware_type not in C.HARDWARE_TYPE_A5 and hardware_type not in C.HARDWARE_TYPE_A3:
        return
    pod_spec[C.DNS_CONFIG] = {C.DNS_OPTIONS: [{C.NAME: C.A5_DNS_NDOTS_OPTION, C.VALUE: C.A5_DNS_NDOTS_VALUE}]}
    logger.info(
        "Applied dnsConfig %s=%s for hardware_type=%s",
        C.A5_DNS_NDOTS_OPTION,
        C.A5_DNS_NDOTS_VALUE,
        hardware_type,
    )


def apply_a5_engine_pod_config(
    pod_spec,
    container,
    deploy_config,
    *,
    host_nic_overlay=None,
    ubg_host_network=None,
    user_config=None,
    role=None,
    env_config=None,
):
    """Apply A5-specific pod network and hostPath settings to engine pods.

    Main path (default): base hostPath + dns ndots only — same as before.
    Opt-in overlay when env.json AGRC protocol_desc is uboe/ub_ctp/ub_rtp:device:
    extra mounts and privileged.
    UBOE keeps the CNI address (!1050 / #682). Same-host UBG (ub_rtp:device)
    additionally sets hostNetwork, matching verified Docker --net=host.
    """
    hardware_type = deploy_config.get(C.HARDWARE_TYPE) if deploy_config else None
    if hardware_type not in C.HARDWARE_TYPE_A5 and hardware_type not in C.HARDWARE_TYPE_A3:
        return
    if hardware_type in C.HARDWARE_TYPE_A5:
        if host_nic_overlay is None:
            host_nic_overlay = k8s_utils.g_a5_host_nic_overlay
        if ubg_host_network is None:
            ubg_host_network = k8s_utils.g_a5_ubg_host_network
        auto_gen_hccl_root_info = deploy_config.get("auto_gen_hccl_root_info", False)
        if not isinstance(auto_gen_hccl_root_info, bool):
            raise ValueError("motor_deploy_config.auto_gen_hccl_root_info must be a boolean")
        _append_a5_host_path_volumes(
            pod_spec,
            container,
            host_nic_overlay=host_nic_overlay,
            auto_gen_hccl_root_info=auto_gen_hccl_root_info,
            provider_lock=needs_memcache_provider_lock(
                user_config or {},
                k8s_utils.g_engine_env_config if env_config is None else env_config,
                role,
                container_env=container.get(C.ENV, ()),
            ),
        )
        if host_nic_overlay:
            # Required for Ascend950 TsdOpen/set_device (same as verified Docker --privileged).
            sec = container.setdefault(C.SECURITY_CONTEXT, {})
            sec[C.PRIVILEGED] = True
            sec["allowPrivilegeEscalation"] = True
            if ubg_host_network:
                # ub_rtp:device looks up physical cards in the host netns.
                pod_spec[C.HOST_NETWORK] = True
                pod_spec[C.DNS_POLICY] = C.DNS_POLICY_CLUSTER_FIRST_WITH_HOST_NET
                _ensure_a5_ubg_host_nic_env(container)
                logger.info("Applied A5 UBG hostNetwork (ub_rtp:device)")
            logger.info("Applied A5 host-nic overlay (AGRC protocol_desc)")
    apply_a5_dns_config(pod_spec, deploy_config)
    logger.info("Applied engine pod config for hardware_type=%s", hardware_type)


def _ensure_a5_ubg_host_nic_env(container):
    """Inject HCCL_IF_IP from hostIP for UBG hostNetwork. Keep IFNAME from env.json."""
    env_list = container.setdefault(C.ENV, [])
    by_name = {item.get(C.NAME): item for item in env_list if isinstance(item, dict)}

    def upsert(name, field_path):
        item = {C.NAME: name, "valueFrom": {"fieldRef": {"fieldPath": field_path}}}
        if name in by_name:
            idx = env_list.index(by_name[name])
            env_list[idx] = item
        else:
            env_list.append(item)
        by_name[name] = item

    upsert("HCCL_IF_IP", field_path="status.hostIP")


def apply_a5_workload(workload, deploy_config):
    hardware_type = deploy_config.get(C.HARDWARE_TYPE) if deploy_config else None
    if hardware_type not in C.HARDWARE_TYPE_A5:
        return
    template_section = workload.get(C.SPEC, {}).get(C.TEMPLATE)
    if template_section is not None:
        _pop_ring_controller_atlas_from_labels(workload.get(C.METADATA, {}).get(C.LABELS))
        template_meta = template_section[C.METADATA]
    else:
        template_meta = workload.setdefault(C.METADATA, {})
    _pop_ring_controller_atlas_from_labels(template_meta.get(C.LABELS))
    _apply_a5_schedule_policy_annotation(template_meta, hardware_type)


def update_engine_base_name(user_config):
    engine_section = user_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG) or user_config.get(C.MOTOR_ENGINE_UNION_CONFIG, {})
    engine_type = engine_section.get(C.ENGINE_TYPE, C.ENGINE_TYPE_MINDIE_LLM)
    if engine_type in C.SERVER_BASE_NAME_MAP:
        set_engine_base_name(C.SERVER_BASE_NAME_MAP[engine_type])
    else:
        set_engine_base_name(C.ENGINE_TYPE_MINDIE_SERVER)


def is_hybrid_deploy(deploy_config):
    return C.HYBRID_INSTANCES_NUM in deploy_config


def _node_type_to_role(node_type):
    return {
        C.NODE_TYPE_E: C.ROLE_ENCODE,
        C.NODE_TYPE_P: C.ROLE_PREFILL,
        C.NODE_TYPE_D: C.ROLE_DECODE,
        C.NODE_TYPE_U: C.ROLE_UNION,
    }.get(node_type)


def _is_controller_dp_scale_down_enabled(user_config):
    controller_config = user_config.get(C.MOTOR_CONTROLLER_CONFIG) or {}
    ft_config = controller_config.get(C.FAULT_TOLERANCE_CONFIG) or {}
    if not isinstance(ft_config, dict):
        return False
    return ft_config.get(C.ENABLE_FAULT_TOLERANCE, True) in (True, 1) and ft_config.get(
        C.ENABLE_DP_SCALE_DOWN, False
    ) in (True, 1)


def _is_engine_ft_enabled(user_config, role):
    engine_key = {
        C.ROLE_ENCODE: C.MOTOR_ENGINE_ENCODE_CONFIG,
        C.ROLE_PREFILL: C.MOTOR_ENGINE_PREFILL_CONFIG,
        C.ROLE_DECODE: C.MOTOR_ENGINE_DECODE_CONFIG,
        C.ROLE_UNION: C.MOTOR_ENGINE_UNION_CONFIG,
    }.get(role)
    if not engine_key:
        return False
    engine_section = user_config.get(engine_key) or {}
    native_engine_config = engine_section.get(C.ENGINE_CONFIG)
    if not isinstance(native_engine_config, dict):
        return False
    return any(
        native_engine_config.get(key) in (True, 1) for key in (C.ENABLE_FAULT_TOLERANCE, C.ENABLE_FAULT_TOLERANCE_KEBAB)
    )


def _apply_engine_scheduling_labels(workload, scheduling_labels):
    """Write labels to the workload and its Pod template, like additional_labels does.

    The role metadata reaches the PodGroup through InstanceSet, the Pod template reaches the Pods.
    Volcano merges both, but the PodGroup label is what operators should verify.
    """
    for metadata in (
        workload.setdefault(C.METADATA, {}),
        workload.setdefault(C.SPEC, {}).setdefault(C.TEMPLATE, {}).setdefault(C.METADATA, {}),
    ):
        metadata.setdefault(C.LABELS, {}).update(scheduling_labels)


def apply_engine_ft_labels(workload, user_config, role):
    """Let MindCluster reschedule a failed FT engine Pod instead of failing the whole instance."""
    if not _is_engine_ft_enabled(user_config, role):
        return
    if _is_controller_dp_scale_down_enabled(user_config):
        _apply_engine_scheduling_labels(
            workload,
            {
                C.FAULT_SCHEDULING_LABEL: C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED,
                C.POD_RESCHEDULING_LABEL: C.POD_RESCHEDULING_ON,
            },
        )
        return
    ft_config = (user_config.get(C.MOTOR_CONTROLLER_CONFIG) or {}).get(C.FAULT_TOLERANCE_CONFIG) or {}
    if ft_config.get(C.ENABLE_FAULT_TOLERANCE, True) and ft_config.get("enable_fast_recovery", False):
        # external-force-pod-failed only reacts to business PodFailed faults; the Volcano plugin skips
        # hardware faults such as HBM UCE, so Motor's FT controller owns engine recovery end to end.
        # There is deliberately no delayed-then-evict fallback.
        _apply_engine_scheduling_labels(
            workload, {C.FAULT_SCHEDULING_LABEL: C.FAULT_SCHEDULING_EXTERNAL_FORCE_POD_FAILED}
        )


def build_engine_env_items(role, deploy_config, job_name, include_kv_store=False):
    env_items = [
        {C.NAME: C.ENV_ROLE, C.VALUE: role},
        {C.NAME: C.ENV_JOB_NAME, C.VALUE: job_name},
        {C.NAME: C.ENV_CONTROLLER_SERVICE, C.VALUE: k8s_utils.g_controller_service},
        {C.NAME: C.ENV_COORDINATOR_SERVICE, C.VALUE: k8s_utils.g_coordinator_service},
        {C.NAME: C.ENV_COORDINATOR_INFER_SERVICE, C.VALUE: k8s_utils.g_coordinator_infer_service},
        {C.NAME: C.ENV_COORDINATOR_OBS_SERVICE, C.VALUE: k8s_utils.g_coordinator_obs_service},
    ]
    if include_kv_store and k8s_utils.g_kv_store_enabled:
        env_items.extend(k8s_utils.build_kv_store_env_items())
    if k8s_utils.g_mf_store_enabled:
        ascend_mf_store_url = f"tcp://{k8s_utils.g_mf_store_service}:{C.DEFAULT_MF_STORE_PORT}"
        hardware_type = deploy_config.get(C.HARDWARE_TYPE, C.HARDWARE_TYPE_800I_A2)
        ascend_mf_transfer_protocol = "device_rdma" if hardware_type in C.HARDWARE_TYPE_A2 else "sdma"
        env_items.extend(
            [
                {C.NAME: C.ENV_ASCEND_MF_STORE_URL, C.VALUE: ascend_mf_store_url},
                {C.NAME: C.ENV_ASCEND_MF_TRANSFER_PROTOCOL, C.VALUE: ascend_mf_transfer_protocol},
            ]
        )
    if k8s_utils.g_engine_type == C.ENGINE_TYPE_SGLANG:
        env_items.append({C.NAME: C.ENV_SGLANG_HOST_IP, "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}})
    return env_items


def set_engine_metadata(deployment_data, deploy_config, index, node_type, job_name):
    deployment_data[C.METADATA][C.NAMESPACE] = deploy_config[C.CONFIG_JOB_ID]
    unique_name = f"{k8s_utils.g_engine_base_name}-{node_type}{index}"
    deployment_data[C.METADATA][C.NAME] = unique_name
    deployment_data[C.METADATA][C.LABELS][C.APP] = unique_name
    deployment_data[C.SPEC][C.SELECTOR][C.MATCHLABELS][C.APP] = unique_name
    deployment_data[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS][C.APP] = unique_name
    deployment_data[C.METADATA][C.LABELS][C.JOB_NAME] = job_name
    apply_volcano_queue_annotations(deployment_data[C.SPEC][C.TEMPLATE][C.METADATA], deploy_config)


def set_engine_env(container, deploy_config, node_type, job_name):
    if node_type == C.NODE_TYPE_U:
        role = C.ROLE_UNION
    else:
        role_map = {C.NODE_TYPE_E: C.ROLE_ENCODE, C.NODE_TYPE_P: C.ROLE_PREFILL, C.NODE_TYPE_D: C.ROLE_DECODE}
        role = role_map.get(node_type)
    if C.ENV not in container:
        container[C.ENV] = []
    container[C.ENV].extend(build_engine_env_items(role, deploy_config, job_name, include_kv_store=True))


def set_engine_replicas(deployment_data, deploy_config, node_type):
    if node_type == C.NODE_TYPE_U:
        instance_pod_num_key = C.SINGLE_HYBRID_INSTANCE_POD_NUM
    elif node_type == C.NODE_TYPE_E:
        instance_pod_num_key = C.SINGER_E_INSTANCES_NUM
    else:
        instance_pod_num_key = C.SINGER_P_INSTANCES_NUM if node_type == C.NODE_TYPE_P else C.SINGER_D_INSTANCES_NUM
    if instance_pod_num_key in deploy_config:
        deployment_data[C.SPEC][C.REPLICAS] = int(deploy_config[instance_pod_num_key])


def set_container_npu(container, npu_num, deploy_config=None):
    if C.RESOURCES not in container:
        return
    requests = container[C.RESOURCES].setdefault(C.REQUESTS, {})
    limits = container[C.RESOURCES].setdefault(C.LIMITS, {})
    hardware_type = deploy_config.get(C.HARDWARE_TYPE) if deploy_config else None
    if hardware_type in C.HARDWARE_TYPE_A5:
        requests.pop(C.ASCEND_910_NPU_NUM, None)
        limits.pop(C.ASCEND_910_NPU_NUM, None)
        requests[C.ASCEND_950_NPU_NUM] = npu_num
        limits[C.ASCEND_950_NPU_NUM] = npu_num
    else:
        requests[C.ASCEND_910_NPU_NUM] = npu_num
        limits[C.ASCEND_910_NPU_NUM] = npu_num


def set_engine_npu(container, deploy_config, node_type):
    if node_type == C.NODE_TYPE_U and C.HYBRID_POD_NPU_NUM in deploy_config:
        npu_num = int(deploy_config[C.HYBRID_POD_NPU_NUM])
    elif node_type == C.NODE_TYPE_E and C.E_POD_NPU_NUM in deploy_config:
        npu_num = int(deploy_config[C.E_POD_NPU_NUM])
    elif node_type == C.NODE_TYPE_P and C.P_POD_NPU_NUM in deploy_config:
        npu_num = int(deploy_config[C.P_POD_NPU_NUM])
    elif node_type == C.NODE_TYPE_D and C.D_POD_NPU_NUM in deploy_config:
        npu_num = int(deploy_config[C.D_POD_NPU_NUM])
    else:
        return
    set_container_npu(container, npu_num, deploy_config)


def apply_node_selector_by_hardware(pod_spec, hardware_type):
    node_selector = pod_spec.setdefault(C.NODE_SELECTOR, {})
    if hardware_type in C.HARDWARE_TYPE_A2 or hardware_type in C.HARDWARE_TYPE_A3:
        # A2 and A3 share the same "accelerator" label, so accelerator-type is
        # required to tell them apart and prevent cross-product P/D scheduling.
        node_selector[C.ACCELERATOR] = C.ACCELERATOR_910
        node_selector[C.ACCELERATOR_TYPE] = k8s_utils.get_accelerator_type_from_cluster(hardware_type)
        return
    # A5 uses accelerator=huawei-npu, which no A2/A3 node carries, so it needs
    # no accelerator-type.
    node_selector.pop(C.ACCELERATOR_TYPE, None)
    if hardware_type in C.HARDWARE_TYPE_A5:
        node_selector[C.ACCELERATOR] = C.ACCELERATOR_A5


_ENGINE_NODE_SELECTOR_KEYS = {
    C.NODE_TYPE_E: C.ENCODE_NODE_SELECTOR,
    C.NODE_TYPE_P: C.PREFILL_NODE_SELECTOR,
    C.NODE_TYPE_D: C.DECODE_NODE_SELECTOR,
    C.NODE_TYPE_U: C.HYBRID_NODE_SELECTOR,
    C.HYBRID_ENGINE_PREFIX: C.HYBRID_NODE_SELECTOR,
}


def apply_pd_heterogeneous_node_selector(pod_spec, user_config, node_type):
    chip_name = get_pd_heterogeneous_chip_name(user_config, node_type)
    if not chip_name:
        return
    selector_key = _ENGINE_NODE_SELECTOR_KEYS[node_type]
    overrides = user_config[C.MOTOR_DEPLOY_CONFIG].get(selector_key)
    if isinstance(overrides, dict) and overrides.get(C.NPU_CHIP_NAME_LABEL, chip_name) != chip_name:
        raise ValueError(f"{selector_key}.{C.NPU_CHIP_NAME_LABEL} conflicts with engine chip {chip_name!r}")
    pod_spec.setdefault(C.NODE_SELECTOR, {})[C.NPU_CHIP_NAME_LABEL] = chip_name
    logger.info(
        "Applied engine chip node selector: node_type=%s, %s=%s",
        node_type,
        C.NPU_CHIP_NAME_LABEL,
        chip_name,
    )


# In certain cloud-based multi-tenant environments, machines in the same cluster
# are often labeled with tenant-specific tags to support tenant-isolated
# deployment of inference services.
# Therefore, in addition to hardware node selectors such as
# "accelerator-type": "module-910b-8", user-defined custom node selectors are
# also required.
# These two selector sets are then merged to determine the final scheduling of
# the inference service.
def apply_engine_node_selector_overrides(pod_spec, deploy_config, node_type):
    # Callers pass either a node_type ("e"/"p"/"d"/"u", from engine generation) or an
    # engine prefix ("p"/"d"/"e"/"hybrid", from infer_service_set and RBG rendering),
    # so both spellings of the PD hybrid key must be accepted.
    selector_key = _ENGINE_NODE_SELECTOR_KEYS.get(node_type)
    if not selector_key:
        return
    apply_node_selector_override(pod_spec, deploy_config, selector_key)


def build_engine_node_selector(user_config, node_type, template_selector=None):
    """Apply the configured constraints on top of an optional template selector."""
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    pod_spec = {C.NODE_SELECTOR: dict(template_selector or {})}
    hardware_type = deploy_config.get(C.HARDWARE_TYPE, C.HARDWARE_TYPE_800I_A2)
    apply_node_selector_by_hardware(pod_spec, hardware_type)
    apply_pd_heterogeneous_node_selector(pod_spec, user_config, node_type)
    apply_engine_node_selector_overrides(pod_spec, deploy_config, node_type)
    return pod_spec[C.NODE_SELECTOR]


def set_engine_node_selector(deployment_data, user_config, node_type):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    modify_sp_block_num(deployment_data, node_type, deploy_config)
    pod_spec = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC]
    pod_spec[C.NODE_SELECTOR] = build_engine_node_selector(user_config, node_type, pod_spec.get(C.NODE_SELECTOR))


def set_weight_mount(pod_spec, container, weight_mount_path, read_only=False):
    volume_found = False
    for volume in pod_spec.get(C.VOLUMES, []):
        if volume[C.NAME] == C.WEIGHT_MOUNT:
            volume[C.HOST_PATH][C.PATH] = weight_mount_path
            volume_found = True
            break
    if not volume_found:
        pod_spec.setdefault(C.VOLUMES, []).append({C.NAME: C.WEIGHT_MOUNT, C.HOST_PATH: {C.PATH: weight_mount_path}})
    volume_mount_found = False
    for volume_mount in container.get(C.VOLUME_MOUNTS, []):
        if volume_mount[C.NAME] == C.WEIGHT_MOUNT:
            volume_mount[C.MOUNT_PATH] = weight_mount_path
            if read_only:
                volume_mount[C.K8S_READ_ONLY] = True
            volume_mount_found = True
            break
    if not volume_mount_found:
        mount = {C.NAME: C.WEIGHT_MOUNT, C.MOUNT_PATH: weight_mount_path}
        if read_only:
            mount[C.K8S_READ_ONLY] = True
        container.setdefault(C.VOLUME_MOUNTS, []).append(mount)


def set_engine_weight_mount(deployment_data, container, deploy_config):
    weight_mount_path = deploy_config.get(C.WEIGHT_MOUNT_PATH, C.DEFAULT_WEIGHT_MOUNT_PATH)
    pod_spec = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC]
    set_weight_mount(pod_spec, container, weight_mount_path)


def modify_engine_yaml(deployment_data, user_config, index, node_type):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    apply_template_spec(deployment_data, user_config.get(get_config_key(node_type), {}))
    container = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]

    if k8s_utils.g_engine_type == C.ENGINE_TYPE_SGLANG:
        container[C.SECURITY_CONTEXT] = {}
        container[C.SECURITY_CONTEXT][C.PRIVILEGED] = True

    container[C.IMAGE] = resolve_workload_image(user_config, user_config.get(get_config_key(node_type), {}))
    job_name = f"{deploy_config[C.CONFIG_JOB_ID]}-{node_type}{index}-{generate_unique_id()}"
    set_engine_metadata(deployment_data, deploy_config, index, node_type, job_name)
    role = _node_type_to_role(node_type)
    apply_engine_ft_labels(deployment_data, user_config, role)
    container[C.NAME] = k8s_utils.g_engine_base_name
    if C.ENV not in container:
        container[C.ENV] = []
    set_engine_env(container, deploy_config, node_type, job_name)
    set_engine_replicas(deployment_data, deploy_config, node_type)
    set_engine_npu(container, deploy_config, node_type)
    set_engine_node_selector(deployment_data, user_config, node_type)
    set_engine_weight_mount(deployment_data, container, deploy_config)
    engine_pod_spec = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC]
    k8s_utils.apply_scale_in_drain_grace(engine_pod_spec, user_config)
    apply_storage_volumes(engine_pod_spec, container, user_config)
    apply_dshm_size(engine_pod_spec, user_config)
    apply_k8s_host_ipc(engine_pod_spec, k8s_utils.g_host_ipc_enabled)
    apply_a5_engine_pod_config(engine_pod_spec, container, deploy_config, user_config=user_config, role=role)
    apply_a5_workload(deployment_data, deploy_config)
    modify_log_mount(deployment_data, user_config, deployment_data[C.METADATA][C.NAME])
    apply_additional_labels_annotations(deployment_data, user_config.get(get_config_key(node_type), {}))
    k8s_utils.configure_pod_log_identity(engine_pod_spec)


def validate_instance_nums(user_config):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    if is_hybrid_deploy(deploy_config):
        hybrid_total, _ = obtain_engine_instance_total(deploy_config)
        if hybrid_total <= C.INSTANCE_NUM_ZERO:
            raise ValueError(f"{C.HYBRID_INSTANCES_NUM} must be greater than {C.INSTANCE_NUM_ZERO}")
        if hybrid_total > C.INSTANCE_NUM_MAX:
            raise ValueError(f"{C.HYBRID_INSTANCES_NUM} must not exceed {C.INSTANCE_NUM_MAX}")
        return

    p_total, d_total = obtain_engine_instance_total(deploy_config)
    if p_total <= C.INSTANCE_NUM_ZERO:
        raise ValueError(f"{C.P_INSTANCES_NUM} must be greater than {C.INSTANCE_NUM_ZERO}")
    if p_total > C.INSTANCE_NUM_MAX:
        raise ValueError(f"{C.P_INSTANCES_NUM} must not exceed {C.INSTANCE_NUM_MAX}")
    if d_total < C.INSTANCE_NUM_ZERO:
        raise ValueError(f"{C.D_INSTANCES_NUM} must be greater than or equal to {C.INSTANCE_NUM_ZERO}")
    if d_total > C.INSTANCE_NUM_MAX:
        raise ValueError(f"{C.D_INSTANCES_NUM} must not exceed {C.INSTANCE_NUM_MAX}")


def generate_yaml_engine(input_yaml, output_file, user_config):
    logger.info("Generating YAML from %s to %s", input_yaml, output_file)
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    # generate yaml engine E
    e_total = obtain_engine_e_instance_total(deploy_config)
    for e_index in range(e_total):
        data = load_yaml(input_yaml, True)
        modify_engine_yaml(data, user_config, e_index, C.NODE_TYPE_E)
        output_file_e = output_file + f"_{C.NODE_TYPE_E}{e_index}.yaml"
        write_yaml(data, output_file_e, True)
        k8s_utils.g_generate_yaml_list.append(output_file_e)

    # generate yaml engine P/D
    p_total, d_total = obtain_engine_instance_total(deploy_config)
    if is_hybrid_deploy(deploy_config):
        for u_index in range(p_total):
            data = load_yaml(input_yaml, True)
            modify_engine_yaml(data, user_config, u_index, C.NODE_TYPE_U)
            output_file_u = output_file + f"_{C.NODE_TYPE_U}{u_index}.yaml"
            write_yaml(data, output_file_u, True)
            k8s_utils.g_generate_yaml_list.append(output_file_u)
        return

    for p_index in range(p_total):
        data = load_yaml(input_yaml, True)
        modify_engine_yaml(data, user_config, p_index, C.NODE_TYPE_P)
        output_file_p = output_file + f"_{C.NODE_TYPE_P}{p_index}.yaml"
        write_yaml(data, output_file_p, True)
        k8s_utils.g_generate_yaml_list.append(output_file_p)
    for d_index in range(d_total):
        data = load_yaml(input_yaml, True)
        modify_engine_yaml(data, user_config, d_index, C.NODE_TYPE_D)
        output_file_d = output_file + f"_{C.NODE_TYPE_D}{d_index}.yaml"
        write_yaml(data, output_file_d, True)
        k8s_utils.g_generate_yaml_list.append(output_file_d)
