# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Kubernetes workload for the standalone CCAE Reporter.

The Reporter is only created when ``user_config.json`` selects it with
``north_config.name == "ccae_reporter"``. It always runs in its own Pod: it is
never merged into the Controller / Coordinator Pod, so the existing templates
are left untouched.

The Reporter runtime contract has one host per component but needs both the
Controller API port (1026) and observability port (1027). The stock Controller
Services are split across two objects, so this module ships two reporter-owned
ClusterIP Services (``mindie-motor-ccae-reporter-controller`` and
``...-coordinator``) that aggregate the ports behind one DNS name each.

Multi-deployment and InferServiceSet modes write a separate
``mindie_motor_ccae_reporter.yaml``. Single-container mode applies exactly one
file, so that mode embeds the same Services + Deployment into its own YAML.
"""

from __future__ import annotations

import os

import lib.constant as C
from lib.ccae import ccae_reporter_enabled
from lib.generator import k8s_utils
from lib.utils import (
    load_yaml,
    logger,
    resolve_workload_image,
    write_yaml,
)

# Per-role Pod labels used by multi-deployment and InferServiceSet workloads.
_CONTROLLER_APP_LABEL = "mindie-motor-controller"
_COORDINATOR_APP_LABEL = "mindie-motor-coordinator"
# Single-container Controller shares the Pod IP with Coordinator, so unset
# listen ports default to 2026/2027. Keep these aligned with
# motor.common.utils.single_container_ports.
_SINGLE_CONTAINER_CONTROLLER_API_PORT = 2026
_SINGLE_CONTAINER_CONTROLLER_OBS_PORT = 2027


def _int_port(value, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        port = int(value)
    except (TypeError, ValueError):
        return default
    return port if 0 < port <= 65535 else default


def _api_port(user_config, section_key: str, key: str, default: int) -> int:
    section = user_config.get(section_key)
    api_config = section.get("api_config") if isinstance(section, dict) else None
    if not isinstance(api_config, dict):
        return default
    return _int_port(api_config.get(key), default)


def _fqdn(service_name: str, namespace: str) -> str:
    return f"{service_name}.{namespace}.svc.cluster.local"


def _address_env_items(*, controller_host: str, coordinator_host: str) -> list[dict]:
    """Environment contract shared with the Reporter runtime."""
    return [
        {C.NAME: C.ENV_CONTROLLER_SERVICE_HOST, C.VALUE: controller_host},
        {C.NAME: C.ENV_CONTROLLER_API_PORT, C.VALUE: str(C.DEFAULT_CONTROLLER_API_PORT)},
        {C.NAME: C.ENV_CONTROLLER_OBS_PORT, C.VALUE: str(C.DEFAULT_CONTROLLER_OBS_PORT)},
        {C.NAME: C.ENV_COORDINATOR_SERVICE_HOST, C.VALUE: coordinator_host},
        {C.NAME: C.ENV_COORDINATOR_MGMT_PORT, C.VALUE: str(C.DEFAULT_COORDINATOR_MGMT_PORT)},
        {C.NAME: C.ENV_COORDINATOR_OBS_PORT, C.VALUE: str(C.DEFAULT_COORDINATOR_OBS_PORT)},
        {C.NAME: C.ENV_CCAE_REPORTER_LOG_UPLOAD, C.VALUE: C.CCAE_REPORTER_LOG_UPLOAD_DISABLED},
    ]


def _load_reporter_template(template_yaml: str) -> dict:
    docs = load_yaml(template_yaml, False)
    if not docs or not isinstance(docs[0], dict):
        raise ValueError(f"CCAE Reporter template is empty: {template_yaml}")
    return docs[0]


def _is_single_container(user_config: dict, app_name: str | None = None) -> bool:
    if app_name:
        return True
    deploy_config = user_config.get(C.MOTOR_DEPLOY_CONFIG)
    if not isinstance(deploy_config, dict):
        return False
    return deploy_config.get(C.DEPLOY_MODE_CONFIG_KEY) == C.DEPLOY_MODE_SINGLE_CONTAINER


def _service_ports(user_config: dict, single_container: bool = False) -> tuple[int, int, int, int]:
    """Controller API / Controller observability / Coordinator management / Coordinator observability ports.

    Service ports stay 1026/1027. ``targetPort`` follows the process listen port:
    separate Controller Pods keep 1026/1027, while single-container Controller
    defaults to 2026/2027 unless user_config sets the ports explicitly.
    """
    controller_api_default = (
        _SINGLE_CONTAINER_CONTROLLER_API_PORT if single_container else C.DEFAULT_CONTROLLER_API_PORT
    )
    controller_obs_default = (
        _SINGLE_CONTAINER_CONTROLLER_OBS_PORT if single_container else C.DEFAULT_CONTROLLER_OBS_PORT
    )
    return (
        _api_port(user_config, C.MOTOR_CONTROLLER_CONFIG, "controller_api_port", controller_api_default),
        _api_port(user_config, C.MOTOR_CONTROLLER_CONFIG, "observability_api_port", controller_obs_default),
        _api_port(
            user_config, C.MOTOR_COORDINATOR_CONFIG, "coordinator_api_mgmt_port", C.DEFAULT_COORDINATOR_MGMT_PORT
        ),
        _api_port(user_config, C.MOTOR_COORDINATOR_CONFIG, "coordinator_obs_port", C.DEFAULT_COORDINATOR_OBS_PORT),
    )


def build_access_services(user_config: dict, app_name: str | None = None) -> list[dict]:
    """ClusterIP Services that expose both control-plane components to the Reporter.

    ``app_name`` is set for single-container mode where Controller and Coordinator
    share one Pod label; otherwise the per-role ``app`` labels of the generated
    Controller / Coordinator workloads are used.
    """
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    namespace = deploy_config[C.CONFIG_JOB_ID]
    controller_api_port, controller_obs_port, coordinator_mgmt_port, coordinator_obs_port = _service_ports(
        user_config, single_container=_is_single_container(user_config, app_name)
    )
    controller_selector = {C.APP: app_name or _CONTROLLER_APP_LABEL}
    coordinator_selector = {C.APP: app_name or _COORDINATOR_APP_LABEL}
    return [
        {
            "apiVersion": "v1",
            "kind": C.SERVICE,
            "metadata": {
                C.NAME: C.CCAE_REPORTER_CONTROLLER_SERVICE,
                C.NAMESPACE: namespace,
            },
            "spec": {
                "type": "ClusterIP",
                "selector": controller_selector,
                "sessionAffinity": None,
                "ports": [
                    {
                        "name": "api",
                        "port": C.DEFAULT_CONTROLLER_API_PORT,
                        "protocol": "TCP",
                        "targetPort": controller_api_port,
                    },
                    {
                        "name": "observability",
                        "port": C.DEFAULT_CONTROLLER_OBS_PORT,
                        "protocol": "TCP",
                        "targetPort": controller_obs_port,
                    },
                ],
            },
        },
        {
            "apiVersion": "v1",
            "kind": C.SERVICE,
            "metadata": {
                C.NAME: C.CCAE_REPORTER_COORDINATOR_SERVICE,
                C.NAMESPACE: namespace,
            },
            "spec": {
                "type": "ClusterIP",
                "selector": coordinator_selector,
                "sessionAffinity": None,
                "ports": [
                    {
                        "name": "management",
                        "port": C.DEFAULT_COORDINATOR_MGMT_PORT,
                        "protocol": "TCP",
                        "targetPort": coordinator_mgmt_port,
                    },
                    {
                        "name": "observability",
                        "port": C.DEFAULT_COORDINATOR_OBS_PORT,
                        "protocol": "TCP",
                        "targetPort": coordinator_obs_port,
                    },
                ],
            },
        },
    ]


def build_ccae_reporter_deployment(template_yaml: str, user_config: dict) -> dict:
    """Return the Reporter Deployment with namespace, image and env applied."""
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    namespace = deploy_config[C.CONFIG_JOB_ID]

    deployment = _load_reporter_template(template_yaml)
    deployment[C.METADATA][C.NAME] = C.CCAE_REPORTER_DEPLOYMENT_NAME
    deployment[C.METADATA][C.NAMESPACE] = namespace
    deployment[C.METADATA][C.LABELS][C.APP] = C.CCAE_REPORTER_APP_LABEL
    deployment[C.SPEC][C.SELECTOR][C.MATCHLABELS][C.APP] = C.CCAE_REPORTER_APP_LABEL
    deployment[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS][C.APP] = C.CCAE_REPORTER_APP_LABEL

    container = deployment[C.SPEC][C.TEMPLATE][C.SPEC][C.CONTAINERS][0]
    container[C.IMAGE] = resolve_workload_image(user_config)
    env = container.setdefault(C.ENV, [])
    env.append({C.NAME: C.ENV_ROLE, C.VALUE: C.ROLE_CCAE_REPORTER})
    env.extend(
        _address_env_items(
            controller_host=_fqdn(C.CCAE_REPORTER_CONTROLLER_SERVICE, namespace),
            coordinator_host=_fqdn(C.CCAE_REPORTER_COORDINATOR_SERVICE, namespace),
        )
    )
    return deployment


def generate_yaml_ccae_reporter(input_yaml: str, output_file: str, user_config: dict) -> bool:
    """Write the Reporter YAML when enabled; leave no file (and no apply entry) otherwise."""
    if not ccae_reporter_enabled(user_config):
        logger.info("north_config.name is not %s; skip CCAE Reporter deployment.", C.CCAE_REPORTER_NORTH_NAME)
        return False

    logger.info("Generating YAML from %s to %s", input_yaml, output_file)
    docs = [*build_access_services(user_config), build_ccae_reporter_deployment(input_yaml, user_config)]
    write_yaml(docs, output_file, False)
    k8s_utils.g_generate_yaml_list.append(output_file)
    return True


def append_single_container_reporter(data: list, single_container_yaml: str, user_config: dict, app_name: str) -> None:
    """Embed Services + Reporter Deployment into the single-container YAML.

    Single-container mode applies exactly one file, so the Reporter has to live
    in that file. The Services select that single Pod.
    """
    if not ccae_reporter_enabled(user_config):
        return
    template_yaml = os.path.join(os.path.dirname(single_container_yaml), "ccae_reporter_template.yaml")
    if not os.path.isfile(template_yaml):
        # Deploy paths are relative to the deployer working directory; fall back
        # to the shipped template root when the caller passed an output path.
        template_yaml = os.path.join(C.DEPLOY_YAML_ROOT_PATH, "ccae_reporter_template.yaml")
    if not os.path.isfile(template_yaml):
        raise FileNotFoundError(f"CCAE Reporter template not found: {template_yaml}")

    data.extend(build_access_services(user_config, app_name))
    data.append(build_ccae_reporter_deployment(template_yaml, user_config))
