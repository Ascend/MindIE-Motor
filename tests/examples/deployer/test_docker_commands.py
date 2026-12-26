# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.

"""docker_deploy.py --show-commands 对 KV 亲和的契约。"""

from pathlib import Path
import sys

import pytest

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
sys.path.insert(0, str(DEPLOYER_ROOT))

from lib.docker_commands import ConfigError, render  # noqa: E402


def _pd_config(*, conductor=False, affinity=False, store=False, hybrid=False, single=False):
    deploy = {
        "image_name": "img",
        "hardware_type": "800I_A3",
    }
    if single:
        deploy["deploy_mode"] = "single_container"
        deploy.update(
            {
                "p_instances_num": 1,
                "d_instances_num": 1,
                "single_p_instance_pod_num": 1,
                "single_d_instance_pod_num": 1,
            }
        )
    elif hybrid:
        deploy.update({"hybrid_instances_num": 2, "single_hybrid_instance_pod_num": 1})
    else:
        deploy.update(
            {
                "p_instances_num": 1,
                "d_instances_num": 1,
                "single_p_instance_pod_num": 1,
                "single_d_instance_pod_num": 1,
            }
        )
    cfg = {
        "motor_deploy_config": deploy,
        "motor_coordinator_config": {},
        "motor_engine_prefill_config": {"engine_config": {}},
        "motor_engine_union_config": {"engine_config": {}},
    }
    if affinity:
        cfg["motor_coordinator_config"]["scheduler_config"] = {"prefill_scheduler_type": "kv_cache_affinity"}
    if conductor:
        cfg["kv_conductor_config"] = {"http_server_port": 13333}
    if store:
        cfg["kv_cache_store_config"] = {"port": 50088}
    return cfg


def _text(cfg, *, in_container=False):
    return render(cfg, "/home/examples/config", "/home/examples/deployer/docker_deploy.py", in_container=in_container)


def test_show_commands_omits_kvc_when_disabled():
    text = _text(_pd_config())
    assert "motor-kvc" not in text
    assert "--kv-conductor-ip" not in text
    assert "--role kv_conductor" not in text
    assert "KV Conductor" not in text
    assert "kv_store" not in text
    assert "Render" not in text
    assert "--role management" in text
    assert "--role coordinator,controller" not in text
    assert "预计使用 2 台服务器。" in text
    assert "服务器 1：管理面\n" in text
    assert "服务器 1：Prefill" in text
    assert "服务器 2：Decode" in text
    assert "服务器 3：Decode" not in text


_MGMT_PD = "管理面（同一容器部署Coordinator、Controller、Render、KV Conductor等组件）"
_MGMT_STORE = "管理面（同一容器部署Coordinator、Controller、Render、KV Conductor、kv_store等组件）"
_MGMT_CREATE = "创建管理面容器 motor-ctrl（同一容器部署Coordinator、Controller、Render、KV Conductor、kv_store等组件）"
_MGMT_ITEM = "- motor-ctrl：管理面容器（同一容器部署Coordinator、Controller、Render、KV Conductor、kv_store等组件）。"


@pytest.mark.parametrize(("store", "hybrid"), [(False, False), (True, False), (True, True)])
def test_show_commands_management_is_one_container(store, hybrid):
    text = _text(_pd_config(conductor=True, affinity=True, store=store, hybrid=hybrid))
    assert (_MGMT_STORE if store else _MGMT_PD) in text
    if store:
        assert "kv_store" in text
    else:
        assert "kv_store" not in text
    assert "服务器 1：kv_store" not in text
    assert "会同时拉起" not in text
    assert "--container-name motor-ctrl" in text
    assert ("--role union" in text) is hybrid
    for absent in (
        "--role kv_conductor",
        "--role kv_store",
        "--kv-conductor-ip",
        "--kv-store-ip",
        "motor-kvc",
        "motor-kvs",
        "vllm-render",
    ):
        assert absent not in text


@pytest.mark.parametrize("hybrid", [False, True])
def test_show_commands_management_in_container(hybrid):
    text = _text(_pd_config(conductor=True, affinity=True, store=True, hybrid=hybrid), in_container=True)
    assert _MGMT_CREATE in text
    assert _MGMT_ITEM in text
    assert "--start" in text
    assert ("--role union" in text) is hybrid
    if not hybrid:
        assert "--role prefill" in text
    for absent in (
        "创建KV Conductor容器",
        "创建kv_store容器",
        "创建Render容器",
        "--render-ip",
        "--kv-store-ip",
        "--kv-conductor-ip",
        "motor-kvc",
        "motor-kvs",
        "vllm-render",
        "会同时拉起",
    ):
        assert absent not in text


def test_show_commands_fail_closed_affinity_without_port():
    with pytest.raises(ConfigError, match="http_server_port"):
        _text(_pd_config(affinity=True))


@pytest.mark.parametrize("in_container", [False, True])
@pytest.mark.parametrize("affinity", [False, True])
def test_show_commands_single_container_starts_render_itself(in_container, affinity):
    config = _pd_config(conductor=affinity, affinity=affinity, single=True)
    if not affinity:
        config["motor_coordinator_config"]["render_config"] = {"enable": True}
    text = _text(config, in_container=in_container)
    assert "单容器" in text
    assert text.count("--container-name") == 1
    assert "--container-name motor-single" in text
    assert "--role render" not in text
    assert "--render-ip" not in text
    assert "vllm-render" not in text


@pytest.mark.parametrize("in_container", [False, True])
def test_single_container_store_uses_local_pod_ip(in_container):
    text = _text(_pd_config(single=True, store=True), in_container=in_container)
    assert "--container-name motor-single" in text
    assert "--pod-ip" in text
    assert "--kv-store-ip" not in text
    assert "--role kv_store" not in text
