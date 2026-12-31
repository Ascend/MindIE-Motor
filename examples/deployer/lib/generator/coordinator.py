# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import lib.constant as C
from lib.service_identity import coordinator_app_label
from lib.utils import (
    apply_coordinator_infer_node_port,
    apply_coordinator_obs_node_port,
    apply_node_selector_override,
    apply_service_port,
    apply_template_spec,
    generate_unique_id,
    get_coordinator_service_name,
    is_observability_service_name,
    load_yaml,
    logger,
    modify_log_mount,
    resolve_workload_image,
    write_yaml,
)
from lib.generator import k8s_utils
from lib.generator.k8s_utils import (
    extract_resources,
    set_rbac_namespace,
    set_services_namespace,
    apply_additional_labels_annotations,
)
from lib.generator.engine import apply_a5_dns_config, set_engine_weight_mount
from lib.generator.render import configure_render_sidecar


def dual_active_enabled(config):
    enabled = config.get(C.DUAL_ACTIVE_CONFIG, {}).get(C.ENABLE_DUAL_ACTIVE, False)
    if not isinstance(enabled, bool):
        raise ValueError("dual_active_config.enable_dual_active must be a bool")
    return enabled and not config.get(C.STANDBY_CONFIG, {}).get(C.ENABLE_MASTER_STANDBY, False)


def uses_two_replicas(config):
    return dual_active_enabled(config) or config.get(C.STANDBY_CONFIG, {}).get(C.ENABLE_MASTER_STANDBY, False)


def configure_peer_ports(service, config):
    ports = service[C.SPEC].get(C.PORTS, [])
    if not ports:
        raise ValueError("Coordinator peer service must define a port")
    settings = config.get(C.DUAL_ACTIVE_CONFIG, {})
    port = int(settings.get(C.COORDINATOR_PEER_PORT_KEY, C.DEFAULT_COORDINATOR_PEER_PORT))
    for item in ports:
        item[C.PORT] = port
        item[C.TARGET_PORT] = port


def peer_service_spec():
    return {
        "clusterIP": "None",
        "publishNotReadyAddresses": True,
        C.PORTS: [{C.NAME: "workload-sync", "protocol": "TCP"}],
        C.SELECTOR: {C.APP: coordinator_app_label()},
        "type": "ClusterIP",
    }


def set_peer_identity(container, peer_dns, infer_service):
    values = [
        {C.NAME: C.ENV_POD_UID, "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}},
        {C.NAME: C.ENV_COORDINATOR_PEER_SERVICE, C.VALUE: peer_dns},
        {C.NAME: C.ENV_INFER_SERVICE_NAME, C.VALUE: infer_service},
    ]
    names = {item[C.NAME] for item in values}
    container[C.ENV] = [item for item in container.get(C.ENV, []) if item.get(C.NAME) not in names]
    container[C.ENV].extend(values)


def configure_dual_drain(pod_spec, container):
    """Allow endpoint removal to propagate before sending TERM. Preserve user hooks and longer grace."""
    field = "terminationGracePeriodSeconds"
    pod_spec[field] = max(pod_spec.get(field, 0), 60)
    container.setdefault("lifecycle", {}).setdefault("preStop", {"exec": {"command": ["sleep", "5"]}})


def dual_active_strategy():
    # Required pod anti-affinity leaves no surge slot on a two-node deployment.
    return {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}}


def modify_coordinator_replicas(data, user_config):
    coordinator_config = user_config.get(C.MOTOR_COORDINATOR_CONFIG, {})
    if uses_two_replicas(coordinator_config):
        data[C.SPEC][C.REPLICAS] = 2
    if dual_active_enabled(coordinator_config):
        data[C.SPEC]["strategy"] = dual_active_strategy()


def modify_coordinator_deployment(deployment_data, user_config):
    if not deployment_data:
        return
    apply_template_spec(deployment_data, user_config.get(C.MOTOR_COORDINATOR_CONFIG, {}))
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    namespace = deploy_config[C.CONFIG_JOB_ID]
    deployment_data[C.METADATA][C.NAMESPACE] = namespace

    container = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    container[C.IMAGE] = resolve_workload_image(user_config, user_config.get(C.MOTOR_COORDINATOR_CONFIG))

    if C.ENV not in container:
        container[C.ENV] = []

    container[C.ENV].append({C.NAME: C.ENV_ROLE, C.VALUE: C.COORDINATOR})

    uuid_spec = generate_unique_id()
    job_name = f"{deploy_config[C.CONFIG_JOB_ID]}-{C.COORDINATOR}-{uuid_spec}"
    deployment_data[C.METADATA][C.LABELS]["job-name"] = job_name
    container[C.ENV].append({C.NAME: C.ENV_JOB_NAME, C.VALUE: job_name})

    container[C.ENV].extend(
        [
            {C.NAME: C.ENV_CONTROLLER_SERVICE, C.VALUE: k8s_utils.g_controller_service},
            {C.NAME: C.ENV_COORDINATOR_SERVICE, C.VALUE: k8s_utils.g_coordinator_service},
            {C.NAME: C.ENV_COORDINATOR_INFER_SERVICE, C.VALUE: k8s_utils.g_coordinator_infer_service},
            {C.NAME: C.ENV_COORDINATOR_OBS_SERVICE, C.VALUE: k8s_utils.g_coordinator_obs_service},
        ]
    )

    if k8s_utils.g_kv_conductor_enabled:
        container[C.ENV].append({C.NAME: C.ENV_KV_CONDUCTOR_SERVICE, C.VALUE: k8s_utils.g_kv_conductor_service})

    container[C.ENV].extend(k8s_utils.build_kv_store_env_items())

    config = user_config.get(C.MOTOR_COORDINATOR_CONFIG, {})
    if dual_active_enabled(config):
        peer_service = f"{C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME}.{namespace}.svc.cluster.local"
        set_peer_identity(container, peer_service, k8s_utils.g_coordinator_infer_service)
        configure_dual_drain(deployment_data[C.SPEC][C.TEMPLATE][C.SPEC], container)

    modify_coordinator_replicas(deployment_data, user_config)
    pod_spec = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC]
    apply_node_selector_override(pod_spec, deploy_config, C.COORDINATOR_NODE_SELECTOR)
    apply_a5_dns_config(deployment_data[C.SPEC][C.TEMPLATE][C.SPEC], deploy_config)
    modify_log_mount(deployment_data, user_config, "mindie-motor-coordinator")
    apply_additional_labels_annotations(deployment_data, user_config.get(C.MOTOR_COORDINATOR_CONFIG, {}))


def modify_coordinator_yaml(data, user_config):
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    namespace = deploy_config[C.CONFIG_JOB_ID]
    deployment_data, service_list, rbac_resources = extract_resources(data)
    config = user_config.get(C.MOTOR_COORDINATOR_CONFIG, {})
    dual_active = dual_active_enabled(config)
    if dual_active:
        peer_service = next(
            (
                service
                for service in service_list
                if service[C.METADATA][C.NAME] == C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME
            ),
            None,
        )
        if peer_service is None:
            peer_service = {
                "apiVersion": "v1",
                C.KIND: C.SERVICE,
                C.METADATA: {
                    C.NAME: C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME,
                    C.LABELS: {C.APP: coordinator_app_label()},
                },
                C.SPEC: peer_service_spec(),
            }
            data.append(peer_service)
            service_list.append(peer_service)
        configure_peer_ports(peer_service, config)
        peer_service[C.SPEC]["publishNotReadyAddresses"] = True
    set_rbac_namespace(rbac_resources, namespace)
    modify_coordinator_deployment(deployment_data, user_config)
    # In some cloud-based multi-tenant environments, inference services from different
    # tenants are deployed within the same cluster.
    # Consequently, the externally facing service must differentiate between tenants
    # and support customized naming.
    # For example, the inference service entrypoint for Tenant A might be
    # mindie-ms-coordinator-infer-tenant-A, while Tenant B uses
    # mindie-ms-coordinator-infer-tenant-B.
    # An upper-layer gateway then routes requests based on these tenant-specific
    # service endpoints.
    coordinator_service_name = get_coordinator_service_name(deploy_config)
    api_config = (user_config.get(C.MOTOR_COORDINATOR_CONFIG) or {}).get("api_config") or {}
    for service_data in service_list:
        svc_name = service_data[C.METADATA][C.NAME]
        if svc_name == "mindie-motor-coordinator-infer":
            service_data[C.METADATA][C.NAME] = coordinator_service_name
            apply_service_port(service_data, api_config.get("coordinator_api_infer_port"))
            apply_coordinator_infer_node_port(service_data, deploy_config)
        elif is_observability_service_name(svc_name):
            apply_service_port(service_data, api_config.get("coordinator_obs_port"))
            apply_coordinator_obs_node_port(service_data, deploy_config)
        elif "mgmt" in svc_name.lower():
            apply_service_port(service_data, api_config.get("coordinator_api_mgmt_port"))
            if dual_active and svc_name == C.COORDINATOR_MGMT_SERVICE_TEMPLATE_NAME:
                service_data[C.SPEC]["publishNotReadyAddresses"] = True
    set_services_namespace(service_list, namespace)
    container = deployment_data[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    set_engine_weight_mount(deployment_data, container, deploy_config)
    configure_render_sidecar(deployment_data[C.SPEC][C.TEMPLATE][C.SPEC], user_config)


def generate_yaml_coordinator(input_yaml, output_file, user_config):
    logger.info(f"Generating YAML from {input_yaml} to {output_file}")
    data = load_yaml(input_yaml, False)
    modify_coordinator_yaml(data, user_config)
    write_yaml(data, output_file, False)
    k8s_utils.g_generate_yaml_list.append(output_file)
