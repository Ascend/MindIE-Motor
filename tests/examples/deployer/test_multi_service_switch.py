# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json

import pytest

import lib.constant as C
import lib.service_identity as service_identity

INFER = C.DEPLOY_MODE_INFER_SERVICE_SET


def _config(namespace="ns-a", **deploy):
    deploy_config = {C.CONFIG_JOB_ID: namespace}
    deploy_config.update(deploy)
    return {C.MOTOR_DEPLOY_CONFIG: deploy_config}


def test_switch_off_keeps_the_historical_name():
    assert service_identity.set_identity(_config(), deploy_mode=INFER) == ""


def test_switch_on_numbers_from_the_live_sets(monkeypatch):
    assert service_identity.set_identity(_config(enable_multi_service=True), deploy_mode=INFER) == "service1"
    monkeypatch.setattr(service_identity, "_used_numbers", lambda _ns: {1})
    monkeypatch.setattr(service_identity, "_plain_service_present", lambda _ns: False)
    assert service_identity.set_identity(_config(enable_multi_service=True), deploy_mode=INFER) == "service2"


def test_switch_must_match_the_live_service(monkeypatch):
    monkeypatch.setattr(service_identity, "_used_numbers", lambda _ns: {1})
    monkeypatch.setattr(service_identity, "_plain_service_present", lambda _ns: False)
    with pytest.raises(ValueError, match="enable_multi_service is off"):
        service_identity.set_identity(_config(), deploy_mode=INFER)
    monkeypatch.setattr(service_identity, "_used_numbers", lambda _ns: set())
    monkeypatch.setattr(service_identity, "_plain_service_present", lambda _ns: True)
    with pytest.raises(ValueError, match="enable_multi_service off"):
        service_identity.set_identity(_config(enable_multi_service=True), deploy_mode=INFER)


def test_update_reuses_the_existing_service(monkeypatch):
    monkeypatch.setattr(service_identity, "_used_numbers", lambda _ns: {1})
    monkeypatch.setattr(service_identity, "_plain_service_present", lambda _ns: True)
    assert (
        service_identity.set_identity(_config(enable_multi_service=True), deploy_mode=INFER, reuse_existing=True)
        == "service1"
    )


def test_switch_off_still_rejects_an_incomplete_node_port_set():
    config = _config(**{C.COORDINATOR_INFER_NODE_PORT: 31015})
    with pytest.raises(ValueError, match="must all be set together"):
        service_identity.validate(config, deploy_mode=INFER)


def test_a_terminating_infer_service_set_does_not_count(monkeypatch):
    monkeypatch.setattr(
        service_identity,
        "_kubectl_text",
        lambda *_a, **_k: "service1-vllm service1 2026-11-30T09:00:00Z\nvllm <none> <none>",
    )
    assert service_identity._used_numbers("ns") == set()
    assert service_identity._plain_service_present("ns") is True


def test_single_container_stops_before_writing_an_occupied_namespace(monkeypatch):
    import deploy

    monkeypatch.setattr(service_identity, "_kubectl_text", lambda *_a, **_k: "service1-vllm service1 <none>")
    monkeypatch.setattr(deploy, "ensure_namespace", lambda _: pytest.fail("must stop before writing"))
    with pytest.raises(ValueError, match="Cannot deploy single_container in namespace ns-a"):
        deploy.deploy_services(_config(deploy_mode=C.DEPLOY_MODE_SINGLE_CONTAINER), env_config_path=None)


def _deployment(name):
    return {
        "metadata": {"name": name},
        "spec": {"template": {"spec": {"volumes": [{"configMap": {"name": C.MOTOR_CONFIG_CONFIGMAP_NAME}}]}}},
    }


def test_same_mode_can_be_deployed_again(monkeypatch):
    def kubectl(_verb, resource, *_args):
        if resource == "deployments.apps":
            return json.dumps({"items": [_deployment("ns-a-single-container")]})
        if resource == C.RBG_RESOURCE:
            raise RuntimeError("error: the server doesn't have a resource type")
        return ""

    monkeypatch.setattr(service_identity, "_kubectl_text", kubectl)
    service_identity.validate_namespace_for_deploy("ns-a", C.DEPLOY_MODE_SINGLE_CONTAINER)

    def kubectl_multi(_verb, resource, *_args):
        if resource == "deployments.apps":
            return json.dumps({"items": [_deployment("mindie-motor-coordinator")]})
        if resource == C.RBG_RESOURCE:
            raise RuntimeError("error: the server doesn't have a resource type")
        return ""

    monkeypatch.setattr(service_identity, "_kubectl_text", kubectl_multi)
    with pytest.raises(ValueError, match="Deployment/mindie-motor-coordinator already exists"):
        service_identity.validate_namespace_for_deploy("ns-a", C.DEPLOY_MODE_SINGLE_CONTAINER)
