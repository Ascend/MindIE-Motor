# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Generated Services must follow api_config ports, not template defaults."""

import sys
from pathlib import Path

import pytest
import yaml

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
sys.path.insert(0, str(DEPLOYER_ROOT))

import lib.constant as C  # noqa: E402
from lib.generator import k8s_utils  # noqa: E402
from lib.generator.controller import generate_yaml_controller  # noqa: E402
from lib.generator.coordinator import generate_yaml_coordinator  # noqa: E402
from lib.generator.infer_service import (  # noqa: E402
    generate_yaml_infer_service_set,
    init_infer_service_domain_name,
)
from lib.generator.single_container import generate_yaml_single_container  # noqa: E402
from lib.utils import apply_service_port  # noqa: E402


def _user_config():
    return {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "ports-ns",
            C.IMAGE_NAME: "mindie:default",
            C.HARDWARE_TYPE: "800I_A3",
            C.P_INSTANCES_NUM: 1,
            C.D_INSTANCES_NUM: 1,
            C.SINGER_P_INSTANCES_NUM: 1,
            C.SINGER_D_INSTANCES_NUM: 1,
            C.P_POD_NPU_NUM: 4,
            C.D_POD_NPU_NUM: 4,
        },
        C.MOTOR_CONTROLLER_CONFIG: {"api_config": {"controller_api_port": 2126, "observability_api_port": 2127}},
        C.MOTOR_COORDINATOR_CONFIG: {
            "api_config": {
                "coordinator_api_infer_port": 2125,
                "coordinator_api_mgmt_port": 2126,
                # ApiConfig 的真实字段；非默认值 2127 必须传导到 Service port/targetPort
                "coordinator_obs_port": 2127,
            }
        },
        C.MOTOR_ENGINE_PREFILL_CONFIG: {},
        C.MOTOR_ENGINE_DECODE_CONFIG: {},
    }


def _services(path: Path) -> dict[str, list[tuple[int, int]]]:
    result = {}
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if not isinstance(document, dict) or document.get("kind") != "Service":
            continue
        name = (document.get("metadata") or {}).get("name", "")
        result[name] = [(int(port["port"]), int(port["targetPort"])) for port in document["spec"]["ports"]]
    return result


def _patch_generator_state(monkeypatch):
    monkeypatch.setattr(k8s_utils, "g_generate_yaml_list", [])
    monkeypatch.setattr(k8s_utils, "g_kv_store_enabled", False)
    monkeypatch.setattr(k8s_utils, "g_kv_conductor_enabled", False)
    for attr in (
        "g_controller_service",
        "g_coordinator_service",
        "g_coordinator_infer_service",
        "g_coordinator_obs_service",
    ):
        monkeypatch.setattr(k8s_utils, attr, getattr(k8s_utils, attr))


def _infer_service_document(path: Path):
    documents = [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(doc, dict)]
    return next(doc for doc in documents if doc.get("kind") == "InferServiceSet")


def _role_services(document, role_name: str) -> dict[str, list[tuple[int, int]]]:
    roles = {role["name"]: role for role in document["spec"]["template"]["roles"]}
    return {
        service["name"]: [(port["port"], port["targetPort"]) for port in service["spec"]["ports"]]
        for service in roles[role_name]["services"]
    }


@pytest.mark.parametrize("dual_active", [False, True])
def test_multi_deployment_services_follow_api_config_ports(tmp_path, monkeypatch, dual_active):
    _patch_generator_state(monkeypatch)
    user_config = _user_config()
    if dual_active:
        user_config[C.MOTOR_COORDINATOR_CONFIG][C.DUAL_ACTIVE_CONFIG] = {C.ENABLE_DUAL_ACTIVE: True}
    controller_yaml = tmp_path / "controller.yaml"
    coordinator_yaml = tmp_path / "coordinator.yaml"
    generate_yaml_controller(
        str(DEPLOYER_ROOT / "yaml_template" / "controller_template.yaml"),
        str(controller_yaml),
        user_config,
    )
    generate_yaml_coordinator(
        str(DEPLOYER_ROOT / "yaml_template" / "coordinator_template.yaml"),
        str(coordinator_yaml),
        user_config,
    )

    controller_services = _services(controller_yaml)
    coordinator_services = _services(coordinator_yaml)
    assert controller_services["mindie-motor-controller-service"] == [(2126, 2126)]
    assert controller_services["mindie-motor-controller-observability-service"] == [(2127, 2127)]
    assert coordinator_services["mindie-motor-coordinator-infer"] == [(2125, 2125)]
    assert coordinator_services["mindie-motor-coordinator-mgmt"] == [(2126, 2126)]
    assert coordinator_services["mindie-motor-coordinator-obs"] == [(2127, 2127)]


def test_infer_service_set_roles_follow_api_config_ports(tmp_path, monkeypatch):
    user_config = _user_config()
    output = tmp_path / "infer_service.yaml"
    _patch_generator_state(monkeypatch)
    monkeypatch.setattr(k8s_utils, "get_accelerator_type_from_cluster", lambda _hardware_type: "910b")
    generate_yaml_infer_service_set(
        str(DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"),
        str(output),
        user_config,
    )

    document = _infer_service_document(output)
    controller = _role_services(document, "controller")
    coordinator = _role_services(document, "coordinator")
    assert controller["mindie-motor-service"] == [(2126, 2126)]
    assert controller["mindie-motor-observability"] == [(2127, 2127)]
    assert coordinator["mindie-motor-coordinator-infer"] == [(2125, 2125)]
    assert coordinator["mindie-motor-coordinator-mgmt"] == [(2126, 2126)]
    assert coordinator["mindie-motor-coordinator-obs"] == [(2127, 2127)]


def test_infer_service_set_api_config_ports_override_template_spec(tmp_path, monkeypatch):
    user_config = _user_config()
    user_config[C.MOTOR_CONTROLLER_CONFIG]["template_spec"] = {
        "services": [
            {"name": "mindie-motor-service", "spec": {"ports": [{"port": 1026, "targetPort": 1026}]}},
            {"name": "mindie-motor-observability", "spec": {"ports": [{"port": 1027, "targetPort": 1027}]}},
        ]
    }
    user_config[C.MOTOR_COORDINATOR_CONFIG]["template_spec"] = {
        "services": [
            {"name": "mindie-motor-coordinator-infer", "spec": {"ports": [{"port": 1025, "targetPort": 1025}]}},
            {"name": "mindie-motor-coordinator-mgmt", "spec": {"ports": [{"port": 1026, "targetPort": 1026}]}},
            {"name": "mindie-motor-coordinator-obs", "spec": {"ports": [{"port": 1027, "targetPort": 1027}]}},
        ]
    }
    output = tmp_path / "infer_service.yaml"
    _patch_generator_state(monkeypatch)
    monkeypatch.setattr(k8s_utils, "get_accelerator_type_from_cluster", lambda _hardware_type: "910b")
    generate_yaml_infer_service_set(
        str(DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"),
        str(output),
        user_config,
    )

    document = _infer_service_document(output)
    controller = _role_services(document, "controller")
    coordinator = _role_services(document, "coordinator")
    assert controller["mindie-motor-service"] == [(2126, 2126)]
    assert controller["mindie-motor-observability"] == [(2127, 2127)]
    assert coordinator["mindie-motor-coordinator-infer"] == [(2125, 2125)]
    assert coordinator["mindie-motor-coordinator-mgmt"] == [(2126, 2126)]
    assert coordinator["mindie-motor-coordinator-obs"] == [(2127, 2127)]


def test_infer_service_set_custom_services_and_template_ports_do_not_confuse_classification(tmp_path, monkeypatch):
    user_config = _user_config()
    user_config[C.MOTOR_CONTROLLER_CONFIG]["template_spec"] = {
        "services": [
            {"name": "mindie-motor-service", "spec": {"ports": [{"port": 1027, "targetPort": 1027}]}},
            {"name": "mindie-motor-observability", "spec": {"ports": [{"port": 1027, "targetPort": 1027}]}},
            {"name": "custom-sidecar", "spec": {"ports": [{"port": 3456, "targetPort": 3456}]}},
        ]
    }
    user_config[C.MOTOR_COORDINATOR_CONFIG]["template_spec"] = {
        "services": [
            {"name": "mindie-motor-coordinator-infer", "spec": {"ports": [{"port": 1026, "targetPort": 1026}]}},
            {"name": "mindie-motor-coordinator-mgmt", "spec": {"ports": [{"port": 1025, "targetPort": 1025}]}},
            {"name": "mindie-motor-coordinator-obs", "spec": {"ports": [{"port": 1027, "targetPort": 1027}]}},
            {"name": "custom-data", "spec": {"ports": [{"port": 3457, "targetPort": 3457}]}},
        ]
    }
    output = tmp_path / "infer_service.yaml"
    _patch_generator_state(monkeypatch)
    monkeypatch.setattr(k8s_utils, "get_accelerator_type_from_cluster", lambda _hardware_type: "910b")
    generate_yaml_infer_service_set(
        str(DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"),
        str(output),
        user_config,
    )

    document = _infer_service_document(output)
    controller = _role_services(document, "controller")
    coordinator = _role_services(document, "coordinator")
    assert controller["mindie-motor-service"] == [(2126, 2126)]
    assert controller["mindie-motor-observability"] == [(2127, 2127)]
    assert controller["custom-sidecar"] == [(3456, 3456)]
    assert coordinator["mindie-motor-coordinator-infer"] == [(2125, 2125)]
    assert coordinator["mindie-motor-coordinator-mgmt"] == [(2126, 2126)]
    assert coordinator["mindie-motor-coordinator-obs"] == [(2127, 2127)]
    assert coordinator["custom-data"] == [(3457, 3457)]


def test_infer_service_set_domain_names_follow_service_names_with_non_default_ports(tmp_path, monkeypatch):
    template_docs = list(
        yaml.safe_load_all(
            (DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml").read_text(encoding="utf-8")
        )
    )
    document = next(doc for doc in template_docs if isinstance(doc, dict) and doc.get("kind") == "InferServiceSet")
    roles = {role["name"]: role for role in document["spec"]["template"]["roles"]}
    services = roles["coordinator"]["services"]
    for service, port in zip(services, (2125, 2126, 2127)):
        service["spec"]["ports"][0]["port"] = port
        service["spec"]["ports"][0]["targetPort"] = port
    services[:] = [
        services[1],
        services[2],
        services[0],
        {"name": "extra-data", "spec": {"ports": [{"port": 2128, "targetPort": 2128}]}},
    ]
    custom_template = tmp_path / "custom_infer_service_template.yaml"
    custom_template.write_text(yaml.safe_dump_all(template_docs, sort_keys=False), encoding="utf-8")

    user_config = _user_config()
    _patch_generator_state(monkeypatch)
    init_infer_service_domain_name(str(custom_template), user_config[C.MOTOR_DEPLOY_CONFIG], user_config)

    suffix = "vllm-0-coordinator"
    namespace = "ports-ns"
    assert k8s_utils.g_controller_service == f"mindie-motor-service-vllm-0-controller.{namespace}.svc.cluster.local"
    assert k8s_utils.g_coordinator_service == f"mindie-motor-coordinator-mgmt-{suffix}.{namespace}.svc.cluster.local"
    assert (
        k8s_utils.g_coordinator_infer_service
        == f"mindie-motor-coordinator-infer-{suffix}.{namespace}.svc.cluster.local"
    )
    assert k8s_utils.g_coordinator_obs_service == f"mindie-motor-coordinator-obs-{suffix}.{namespace}.svc.cluster.local"


def test_infer_service_set_default_ports_without_api_config(tmp_path, monkeypatch):
    user_config = _user_config()
    user_config[C.MOTOR_CONTROLLER_CONFIG]["api_config"] = {}
    user_config[C.MOTOR_COORDINATOR_CONFIG]["api_config"] = {}
    output = tmp_path / "infer_service.yaml"
    _patch_generator_state(monkeypatch)
    monkeypatch.setattr(k8s_utils, "get_accelerator_type_from_cluster", lambda _hardware_type: "910b")
    generate_yaml_infer_service_set(
        str(DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"),
        str(output),
        user_config,
    )

    document = _infer_service_document(output)
    controller = _role_services(document, "controller")
    coordinator = _role_services(document, "coordinator")
    assert controller["mindie-motor-service"] == [(1026, 1026)]
    assert controller["mindie-motor-observability"] == [(1027, 1027)]
    assert coordinator["mindie-motor-coordinator-infer"] == [(1025, 1025)]
    assert coordinator["mindie-motor-coordinator-mgmt"] == [(1026, 1026)]
    assert coordinator["mindie-motor-coordinator-obs"] == [(1027, 1027)]


def test_single_container_service_follows_api_config_infer_port(tmp_path, monkeypatch):
    user_config = _user_config()
    engine_config = {"model": "/mnt/weight/qwen", "served_model_name": "qwen", "max_model_len": 2048}
    user_config[C.MOTOR_ENGINE_PREFILL_CONFIG] = {
        C.ENGINE_TYPE: C.ENGINE_TYPE_VLLM,
        C.ENGINE_CONFIG: engine_config,
    }
    user_config[C.MOTOR_ENGINE_DECODE_CONFIG] = {
        C.ENGINE_TYPE: C.ENGINE_TYPE_VLLM,
        C.ENGINE_CONFIG: dict(engine_config),
    }
    user_config[C.MOTOR_DEPLOY_CONFIG][C.WEIGHT_MOUNT_PATH] = "/mnt/weight"
    _patch_generator_state(monkeypatch)
    output = tmp_path / "single_container.yaml"
    generate_yaml_single_container(
        str(DEPLOYER_ROOT / "yaml_template" / "single_container_template.yaml"),
        str(output),
        user_config,
    )

    assert _services(output)["mindie-motor-coordinator-infer"] == [(2125, 2125)]


@pytest.mark.parametrize("bad_port", [True, False, 0, -1, 65536, 1.5, 2125.0, "", " ", "abc"])
def test_apply_service_port_rejects_invalid_values(bad_port):
    service = {"spec": {"ports": [{"port": 1025, "targetPort": 1025}]}}
    with pytest.raises(ValueError):
        apply_service_port(service, bad_port)


def test_apply_service_port_handles_none_spec_and_numeric_string():
    apply_service_port({"spec": None}, 2125)
    apply_service_port({"spec": {"ports": None}}, 2125)
    service = {"spec": {"ports": [{"port": 1025, "targetPort": 1025}]}}
    apply_service_port(service, "2126")
    assert service["spec"]["ports"][0]["port"] == 2126
    assert service["spec"]["ports"][0]["targetPort"] == 2126
