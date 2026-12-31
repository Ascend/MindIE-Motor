# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.

from pathlib import Path

import pytest

import lib.constant as C
from lib.generator import coordinator, infer_service, k8s_utils
from lib.utils import load_yaml


TEMPLATE = Path(__file__).resolve().parents[3] / "examples/deployer/yaml_template/infer_service_template.yaml"
MGMT = C.COORDINATOR_MGMT_SERVICE_TEMPLATE_NAME
PEER = C.COORDINATOR_PEER_SERVICE_TEMPLATE_NAME
SUFFIX = ".dual-test.svc.cluster.local"
INACTIVE = [("single", 1), ("standby", 2), ("both", 2)]


def _user_config(mode: str) -> dict:
    return {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "dual-test",
            C.IMAGE_NAME: "mindie:test",
            C.WEIGHT_MOUNT_PATH: "/weights",
        },
        C.MOTOR_COORDINATOR_CONFIG: {
            "dual_active_config": {"enable_dual_active": mode in ("dual", "both"), "peer_port": 2048},
            "standby_config": {"enable_master_standby": mode in ("standby", "both")},
        },
    }


def _check_dual_pod(spec: dict, infer_name: str, peer_suffix: str = "") -> None:
    assert spec[C.REPLICAS] == 2
    pod = spec[C.TEMPLATE][C.SPEC]
    container = pod[C.CONTAINERS][0]
    assert pod["terminationGracePeriodSeconds"] >= 60
    names = [item[C.NAME] for item in container[C.ENV]]
    for name in ("POD_UID", "COORDINATOR_PEER_SERVICE", "INFER_SERVICE_NAME"):
        assert names.count(name) == 1
    env = {item[C.NAME]: item for item in container[C.ENV]}
    assert env["POD_UID"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.uid"
    assert env["INFER_SERVICE_NAME"][C.VALUE] == infer_name
    assert env["COORDINATOR_PEER_SERVICE"][C.VALUE] == f"mindie-motor-coordinator-peer{peer_suffix}{SUFFIX}"


def _check_peer_service(spec: dict) -> None:
    assert spec["clusterIP"] == "None"
    assert spec["publishNotReadyAddresses"] is True
    port = spec[C.PORTS][0]
    assert port[C.PORT] == port[C.TARGET_PORT] == 2048


def test_dual_active_deployment_has_two_replicas_and_peer_identity(monkeypatch):
    container = {C.ENV: [{C.NAME: "INFER_SERVICE_NAME", C.VALUE: "stale"}]}
    spec = {C.REPLICAS: 1, C.TEMPLATE: {C.SPEC: {C.CONTAINERS: [container]}}}
    deployment = {C.METADATA: {C.LABELS: {}}, C.SPEC: spec}
    for name in (
        "apply_template_spec",
        "apply_node_selector_override",
        "apply_a5_dns_config",
        "modify_log_mount",
        "apply_additional_labels_annotations",
    ):
        monkeypatch.setattr(coordinator, name, lambda *args: None)
    monkeypatch.setattr(coordinator, "resolve_workload_image", lambda *args: "coordinator:test")
    monkeypatch.setattr(coordinator, "generate_unique_id", lambda: "id")
    monkeypatch.setattr(k8s_utils, "build_kv_store_env_items", list)
    monkeypatch.setattr(k8s_utils, "g_coordinator_service", "service-a-mgmt" + SUFFIX)
    coordinator.modify_coordinator_deployment(deployment, _user_config("dual"))
    _check_dual_pod(deployment[C.SPEC], k8s_utils.g_coordinator_infer_service)
    assert container["lifecycle"]["preStop"]["exec"]["command"] == ["sleep", "5"]
    assert deployment[C.SPEC]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
    }


@pytest.fixture
def coordinator_yaml(monkeypatch):
    for name in (
        "set_rbac_namespace",
        "modify_coordinator_deployment",
        "set_services_namespace",
        "set_engine_weight_mount",
        "configure_render_sidecar",
    ):
        monkeypatch.setattr(coordinator, name, lambda *args: None)
    monkeypatch.setattr(coordinator, "get_coordinator_service_name", lambda *args: "infer")
    monkeypatch.setattr(k8s_utils, "g_coordinator_service", "service-a-mgmt" + SUFFIX)
    deployment = {C.KIND: C.DEPLOYMENT_KIND, C.SPEC: {C.TEMPLATE: {C.SPEC: {C.CONTAINERS: [{}]}}}}
    return deployment, {C.KIND: C.SERVICE, C.METADATA: {C.NAME: MGMT}, C.SPEC: {}}


@pytest.mark.parametrize("mode,replicas", INACTIVE)
def test_inactive_dual_preserves_custom_service_and_strategy(coordinator_yaml, mode, replicas):
    deployment, mgmt = coordinator_yaml
    deployment[C.SPEC].update({C.REPLICAS: 1, "strategy": {"type": "Recreate"}})
    peer = {C.KIND: C.SERVICE, C.METADATA: {C.NAME: PEER}}
    data = [deployment, peer, mgmt]
    config = _user_config(mode)
    coordinator.modify_coordinator_replicas(deployment, config)
    coordinator.modify_coordinator_yaml(data, config)
    assert deployment[C.SPEC][C.REPLICAS] == replicas
    assert deployment[C.SPEC]["strategy"] == {"type": "Recreate"}
    assert data == [deployment, peer, mgmt]
    assert "publishNotReadyAddresses" not in mgmt[C.SPEC]
    assert peer[C.METADATA][C.NAME] == PEER


def test_dual_mode_adds_peer_service(coordinator_yaml):
    deployment, mgmt = coordinator_yaml
    data = [deployment, mgmt]
    coordinator.modify_coordinator_yaml(data, _user_config("dual"))
    assert len(data) == 3
    assert mgmt[C.SPEC]["publishNotReadyAddresses"] is True
    assert data[-1][C.METADATA][C.NAME] == PEER
    _check_peer_service(data[-1][C.SPEC])


def _render_role(mode: str, affinity: dict | None = None) -> dict:
    doc = infer_service._find_infer_service_set_doc(load_yaml(str(TEMPLATE), False))
    doc[C.METADATA][C.NAME] = "service1-vllm"
    role = infer_service.get_infer_role(doc, C.COORDINATOR)
    if affinity is not None:
        role[C.SPEC][C.TEMPLATE][C.SPEC]["affinity"] = affinity
    infer_service._configure_coordinator_role(doc, _user_config(mode))
    published = {s[C.NAME] for s in role[C.SERVICES] if s[C.SPEC].get("publishNotReadyAddresses")}
    assert published == ({MGMT, PEER} if mode == "dual" else {MGMT})
    assert "strategy" not in role[C.SPEC]
    return role


@pytest.mark.parametrize("mode", ["single", "dual"])
def test_infer_service_custom_api_ports_keep_peer_separate(mode):
    doc = infer_service._find_infer_service_set_doc(load_yaml(str(TEMPLATE), False))
    config = _user_config(mode)
    config[C.MOTOR_COORDINATOR_CONFIG]["api_config"] = {
        "coordinator_api_infer_port": 4025,
        "coordinator_api_mgmt_port": 4026,
        "coordinator_obs_port": 4027,
    }
    infer_service._configure_coordinator_role(doc, config)
    services = infer_service.get_infer_role(doc, C.COORDINATOR)[C.SERVICES]
    ports = {s[C.NAME]: s[C.SPEC][C.PORTS][0] for s in services}
    expected = {infer_service.get_coordinator_service_name(config[C.MOTOR_DEPLOY_CONFIG]): 4025, MGMT: 4026}
    expected["mindie-motor-coordinator-obs"] = 4027
    if mode == "dual":
        expected[PEER] = 2048
    assert ports.keys() == expected.keys()
    for name, port in expected.items():
        assert ports[name][C.PORT] == ports[name][C.TARGET_PORT] == port


def test_dual_active_infer_service_has_peer_identity_and_safe_rollout(monkeypatch):
    role_suffix = "-service1-vllm-0-coordinator"
    infer_name = f"mindie-motor-coordinator-infer{role_suffix}{SUFFIX}"
    monkeypatch.setattr(k8s_utils, "g_coordinator_infer_service", infer_name)
    required = "requiredDuringSchedulingIgnoredDuringExecution"
    user_term = {"labelSelector": {"matchLabels": {"app": "custom"}}, "topologyKey": "zone"}
    affinity = {
        "nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": []},
        "podAntiAffinity": {required: [user_term]},
    }
    role = _render_role("dual", affinity)
    assert role[C.REPLICAS] == 1
    _check_dual_pod(role[C.SPEC], infer_name, role_suffix)
    pod = role[C.SPEC][C.TEMPLATE][C.SPEC]
    assert pod["terminationGracePeriodSeconds"] == 600
    pre_stop = pod[C.CONTAINERS][0]["lifecycle"]["preStop"]
    assert pre_stop["exec"]["command"] == ["python3", "-m", "motor.coordinator.process.connection_drain"]
    peers = [s for s in role[C.SERVICES] if s[C.NAME] == PEER]
    assert len(peers) == 1
    _check_peer_service(peers[0][C.SPEC])

    template = role[C.SPEC][C.TEMPLATE]
    key = "motor.mindie.io/coordinator-revision"
    revision = template[C.METADATA][C.LABELS][key]
    assert revision
    actual = template[C.SPEC]["affinity"]
    assert "nodeAffinity" in actual
    assert actual["podAntiAffinity"][required] == [
        user_term,
        {"labelSelector": {"matchLabels": {key: revision}}, "topologyKey": "kubernetes.io/hostname"},
    ]
    # A new revision must be schedulable beside the old one on two nodes.
    assert _render_role("dual")[C.SPEC][C.TEMPLATE][C.METADATA][C.LABELS][key] != revision


def test_infer_service_single_and_standby_keep_original_peer_semantics():
    for mode, replicas in INACTIVE:
        role = _render_role(mode)
        assert role[C.SPEC][C.REPLICAS] == replicas
        assert "affinity" not in role[C.SPEC][C.TEMPLATE][C.SPEC]
        assert all(service[C.NAME] != PEER for service in role[C.SERVICES])
