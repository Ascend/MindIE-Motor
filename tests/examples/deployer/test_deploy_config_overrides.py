# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from pathlib import Path

import pytest

import lib.constant as C
from lib.generator import k8s_utils
from lib.generator.infer_service import (
    _configure_controller_role,
    _configure_coordinator_role,
    _configure_kv_conductor_role,
    _configure_kv_store_role,
    _find_infer_service_set_doc,
    get_infer_role,
)
from lib.generator.engine import apply_engine_node_selector_overrides
from lib.utils import (
    apply_coordinator_infer_node_port,
    apply_node_selector_override,
    get_coordinator_infer_node_port,
    load_yaml,
    resolve_model_name,
)


DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"


@pytest.mark.parametrize("name", [None, "", []])
def test_vllm_model_name_defaults_to_model(name):
    section = {
        "engine_type": "vllm",
        "engine_config": {"model": "/weights/model", "served_model_name": name},
        "model_config": {"model_name": "legacy"},
    }

    assert resolve_model_name(section) == "/weights/model"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (None, None),
        ("", None),
        ("-", None),
        (" 32015 ", 32015),
        (32016, 32016),
    ],
)
def test_get_coordinator_infer_node_port(configured, expected):
    deploy_config = {}
    if configured is not None:
        deploy_config[C.COORDINATOR_INFER_NODE_PORT] = configured

    assert get_coordinator_infer_node_port(deploy_config) == expected


@pytest.mark.parametrize(
    ("deploy_config", "expected"),
    [
        ({}, 32015),
        ({C.COORDINATOR_INFER_NODE_PORT: None}, 32015),
        ({C.COORDINATOR_INFER_NODE_PORT: ""}, 32015),
        ({C.COORDINATOR_INFER_NODE_PORT: "-"}, None),
        ({C.COORDINATOR_INFER_NODE_PORT: "32016"}, 32016),
    ],
)
def test_get_coordinator_infer_node_port_uses_template_default(deploy_config, expected):
    assert get_coordinator_infer_node_port(deploy_config, default=32015) == expected


def test_apply_coordinator_infer_node_port_removes_fixed_port():
    service = {C.SPEC: {C.PORTS: [{C.PORT: 1025, C.NODE_PORT: 31015}]}}

    apply_coordinator_infer_node_port(service, {C.COORDINATOR_INFER_NODE_PORT: "-"})

    assert C.NODE_PORT not in service[C.SPEC][C.PORTS][0]


@pytest.mark.parametrize(
    "deploy_config", [{}, {C.COORDINATOR_INFER_NODE_PORT: ""}, {C.COORDINATOR_INFER_NODE_PORT: None}]
)
def test_apply_coordinator_infer_node_port_keeps_template_port_when_unset(deploy_config):
    service = {C.SPEC: {C.PORTS: [{C.PORT: 1025, C.NODE_PORT: 32015}]}}

    apply_coordinator_infer_node_port(service, deploy_config)

    assert service[C.SPEC][C.PORTS][0][C.NODE_PORT] == 32015


def test_apply_coordinator_infer_node_port_overrides_template_port_when_configured():
    service = {C.SPEC: {C.PORTS: [{C.PORT: 1025, C.NODE_PORT: 31015}]}}

    apply_coordinator_infer_node_port(service, {C.COORDINATOR_INFER_NODE_PORT: "32015"})

    assert service[C.SPEC][C.PORTS][0][C.NODE_PORT] == 32015


def test_get_coordinator_infer_node_port_rejects_invalid_value():
    with pytest.raises(ValueError, match="coordinator_infer_node_port"):
        get_coordinator_infer_node_port({C.COORDINATOR_INFER_NODE_PORT: "invalid"})


def test_apply_node_selector_override_merges_and_validates():
    pod_spec = {C.NODE_SELECTOR: {C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3}}
    apply_node_selector_override(pod_spec, {C.PREFILL_NODE_SELECTOR: {"label1": "value1"}}, C.PREFILL_NODE_SELECTOR)

    assert pod_spec[C.NODE_SELECTOR] == {
        C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3,
        "label1": "value1",
    }

    with pytest.raises(ValueError, match="prefill_node_selector"):
        apply_node_selector_override({}, {C.PREFILL_NODE_SELECTOR: "label1=value1"}, C.PREFILL_NODE_SELECTOR)


def test_apply_node_selector_override_encode_merges_and_validates():
    """encode_node_selector 应与 prefill_node_selector 行为一致：合并并校验类型。"""
    pod_spec = {C.NODE_SELECTOR: {C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3}}
    apply_node_selector_override(pod_spec, {C.ENCODE_NODE_SELECTOR: {"label1": "value1"}}, C.ENCODE_NODE_SELECTOR)

    assert pod_spec[C.NODE_SELECTOR] == {
        C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3,
        "label1": "value1",
    }

    with pytest.raises(ValueError, match="encode_node_selector"):
        apply_node_selector_override({}, {C.ENCODE_NODE_SELECTOR: "label1=value1"}, C.ENCODE_NODE_SELECTOR)


def test_apply_node_selector_override_hybrid_merges_and_validates():
    """hybrid_node_selector 应与 encode/prefill/decode 行为一致：合并并校验类型。"""
    pod_spec = {C.NODE_SELECTOR: {C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3}}
    apply_node_selector_override(pod_spec, {C.HYBRID_NODE_SELECTOR: {"label1": "value1"}}, C.HYBRID_NODE_SELECTOR)

    assert pod_spec[C.NODE_SELECTOR] == {
        C.ACCELERATOR_TYPE: C.ACCELERATOR_TYPE_A3,
        "label1": "value1",
    }

    with pytest.raises(ValueError, match="hybrid_node_selector"):
        apply_node_selector_override({}, {C.HYBRID_NODE_SELECTOR: "label1=value1"}, C.HYBRID_NODE_SELECTOR)


def test_apply_engine_node_selector_overrides_accepts_node_type_and_prefix():
    """engine 生成传 node_type("u")，infer_service_set/RBG 传 prefix("hybrid")，两者都要命中。"""
    for key in (C.NODE_TYPE_U, C.HYBRID_ENGINE_PREFIX):
        pod_spec = {}
        apply_engine_node_selector_overrides(pod_spec, {C.HYBRID_NODE_SELECTOR: {"label1": "value1"}}, key)
        assert pod_spec[C.NODE_SELECTOR] == {"label1": "value1"}


def test_prune_metadata_annotations_keeps_other_annotations():
    metadata = {C.ANNOTATIONS: {C.SP_BLOCK: "16", C.VOLCANO_QUEUE_ANNOTATION: "queue-a"}}

    k8s_utils.prune_metadata_annotations(metadata, C.SP_BLOCK)

    assert metadata[C.ANNOTATIONS] == {C.VOLCANO_QUEUE_ANNOTATION: "queue-a"}


def test_prune_metadata_annotations_removes_empty_annotations():
    metadata = {C.ANNOTATIONS: {C.SP_BLOCK: "16"}}

    k8s_utils.prune_metadata_annotations(metadata, C.SP_BLOCK)

    assert C.ANNOTATIONS not in metadata


def test_apply_sp_block_annotation_a2_preserves_volcano_queue_annotation():
    metadata = {C.ANNOTATIONS: {C.SP_BLOCK: "16", C.VOLCANO_QUEUE_ANNOTATION: "queue-a"}}

    k8s_utils.apply_sp_block_annotation(metadata, 16, C.HARDWARE_TYPE_800I_A2)

    assert metadata[C.ANNOTATIONS] == {C.VOLCANO_QUEUE_ANNOTATION: "queue-a"}


def test_infer_service_roles_apply_component_selectors_and_node_port(monkeypatch):
    template_path = DEPLOYER_ROOT / "yaml_template" / "infer_service_template.yaml"
    infer_doc = _find_infer_service_set_doc(load_yaml(str(template_path), False))
    selectors = {
        C.CONTROLLER_NODE_SELECTOR: {"label1": "controller"},
        C.COORDINATOR_NODE_SELECTOR: {"label1": "coordinator"},
        C.KV_POOL_NODE_SELECTOR: {"label1": "kv-pool"},
        C.KV_CONDUCTOR_NODE_SELECTOR: {"label1": "kv-conductor"},
    }
    user_config = {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "selector-test",
            C.IMAGE_NAME: "mindie:latest",
            C.COORDINATOR_INFER_NODE_PORT: "-",
            C.WEIGHT_MOUNT_PATH: "/data/weights",
            **selectors,
        },
        C.MOTOR_CONTROLLER_CONFIG: {},
        C.MOTOR_COORDINATOR_CONFIG: {},
    }
    monkeypatch.setattr(k8s_utils, "g_kv_store_enabled", False)
    monkeypatch.setattr(k8s_utils, "g_kv_conductor_enabled", False)

    _configure_controller_role(infer_doc, user_config)
    _configure_coordinator_role(infer_doc, user_config)
    _configure_kv_store_role(infer_doc, user_config)
    _configure_kv_conductor_role(infer_doc, user_config)

    for role_name, selector_key in [
        (C.CONTROLLER, C.CONTROLLER_NODE_SELECTOR),
        (C.COORDINATOR, C.COORDINATOR_NODE_SELECTOR),
        (C.ROLE_KV_STORE, C.KV_POOL_NODE_SELECTOR),
        (C.ROLE_KV_CONDUCTOR, C.KV_CONDUCTOR_NODE_SELECTOR),
    ]:
        role = get_infer_role(infer_doc, role_name)
        pod_spec = role[C.SPEC][C.TEMPLATE][C.SPEC]
        assert pod_spec[C.NODE_SELECTOR]["label1"] == selectors[selector_key]["label1"]

    coordinator = get_infer_role(infer_doc, C.COORDINATOR)
    assert C.NODE_PORT not in coordinator[C.SERVICES][0][C.SPEC][C.PORTS][0]
    coordinator_pod_spec = coordinator[C.SPEC][C.TEMPLATE][C.SPEC]
    coordinator_container = coordinator_pod_spec[C.CONTAINERS][0]
    weight_volume = next(volume for volume in coordinator_pod_spec[C.VOLUMES] if volume[C.NAME] == C.WEIGHT_MOUNT)
    weight_mount = next(mount for mount in coordinator_container[C.VOLUME_MOUNTS] if mount[C.NAME] == C.WEIGHT_MOUNT)
    assert weight_volume[C.HOST_PATH][C.PATH] == "/data/weights"
    assert weight_mount[C.MOUNT_PATH] == "/data/weights"
    assert weight_mount[C.K8S_READ_ONLY] is True


def test_configure_coordinator_role_skips_when_role_missing():
    user_config = {
        C.MOTOR_DEPLOY_CONFIG: {
            C.CONFIG_JOB_ID: "selector-test",
            C.IMAGE_NAME: "mindie:latest",
            C.WEIGHT_MOUNT_PATH: "/data/weights",
        },
        C.MOTOR_COORDINATOR_CONFIG: {},
    }

    _configure_coordinator_role({}, user_config)


@pytest.mark.parametrize("key", ["served_model_name", "served-model-name"])
def test_vllm_uses_primary_alias(key):
    section = {"engine_config": {"model": "/weights/model", key: ["glm", "glm-pro"]}}
    assert resolve_model_name(section) == "glm"


def test_sglang_keeps_legacy_name_without_native_key():
    section = {
        "engine_type": "sglang",
        "engine_config": {"served_model_name": "unused"},
        "model_config": {"model_name": "legacy"},
    }
    assert resolve_model_name(section) == "legacy"
