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
from unittest.mock import patch

import pytest

from motor.common.resources import (
    Endpoint,
    EndpointStatus,
    InsStatus,
    Instance,
    PDSwitchMsg,
    ParallelConfig,
    ReadOnlyInstance,
)
from motor.config.controller import ControllerConfig
from motor.controller.core.pd_switch_manager import (
    PDSwitchBadRequestError,
    PDSwitchManager,
)


def _reset_pd_switch_manager(config: ControllerConfig) -> PDSwitchManager:
    if hasattr(PDSwitchManager, "_instances") and PDSwitchManager in PDSwitchManager._instances:
        del PDSwitchManager._instances[PDSwitchManager]
    return PDSwitchManager(config)


def _write_user_config(tmp_path, deploy_overrides=None, include_decode=True):
    deploy_cfg = {
        "p_instances_num": 2,
        "d_instances_num": 2,
        "single_p_instance_pod_num": 1,
        "single_d_instance_pod_num": 1,
        "p_pod_npu_num": 2,
        "d_pod_npu_num": 2,
    }
    if deploy_overrides:
        deploy_cfg.update(deploy_overrides)
    data = {
        "motor_deploy_config": deploy_cfg,
        "motor_engine_prefill_config": {"engine_type": "vllm"},
    }
    if include_decode:
        data["motor_engine_decode_config"] = {"engine_type": "vllm"}
    cfg_path = tmp_path / "user_config.json"
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
    cfg = ControllerConfig()
    cfg.config_path = str(cfg_path)
    return cfg


def _make_ro_instance(
    ins_id: int,
    job_name: str,
    role: str,
    status: InsStatus = InsStatus.ACTIVE,
    ip: str = "10.0.0.1",
) -> ReadOnlyInstance:
    inst = Instance(
        id=ins_id,
        job_name=job_name,
        model_name="qwen",
        role=role,
        status=status,
        parallel_config=ParallelConfig(tp_size=2),
    )
    inst.add_node_mgr(ip, "8080")
    inst.add_endpoints(ip, {0: Endpoint(id=0, ip=ip, business_port="9000", status=EndpointStatus.NORMAL)})
    return ReadOnlyInstance(inst)


def _clean_docker_env(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.delenv("POD_NAMESPACE", raising=False)


def test_switch_validation_rejects_invalid_topology_or_env(tmp_path, monkeypatch):
    _clean_docker_env(monkeypatch)
    cluster = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_ro_instance(3, "d-0", "decode", ip="10.0.0.3"),
        _make_ro_instance(4, "d-1", "decode", ip="10.0.0.4"),
    ]
    msg = PDSwitchMsg(p_instances_num=1, d_instances_num=3)

    # single_container rejected
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path, {"deploy_mode": "single_container"}))
    with pytest.raises(PDSwitchBadRequestError, match="single_container"):
        mgr.switch_pd_instances(msg)

    # asymmetric NPU count rejected
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path, {"p_pod_npu_num": 4, "d_pod_npu_num": 2}))
    with pytest.raises(PDSwitchBadRequestError, match="Pod NPU count"):
        mgr.switch_pd_instances(msg)

    # missing decode section rejected
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path, include_decode=False))
    with pytest.raises(PDSwitchBadRequestError, match="motor_engine_decode_config"):
        mgr.switch_pd_instances(msg)

    # valid config but total pod count mismatch rejected
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path))
    with patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls:
        mock_im_cls.return_value.get_instances.return_value = cluster
        with pytest.raises(PDSwitchBadRequestError, match="Total pod count"):
            mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=1, d_instances_num=2))


def test_switch_validation_ignores_kubernetes_env(tmp_path, monkeypatch):
    """Kubernetes env vars must not block PD switch: the env probe is unreliable in the field."""
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("POD_NAMESPACE", "mindie")
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path))
    cluster = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_ro_instance(3, "d-0", "decode", ip="10.0.0.3"),
        _make_ro_instance(4, "d-1", "decode", ip="10.0.0.4"),
    ]

    with patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls:
        mock_im_cls.return_value.get_instances.return_value = cluster
        # Validation must get past the deploy-mode gate and fail only on pod conservation.
        with pytest.raises(PDSwitchBadRequestError, match="Total pod count"):
            mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=1, d_instances_num=2))


def test_switch_pd_instances_2p2d_to_1p3d_executes_ordered_pipeline(tmp_path, monkeypatch):
    _clean_docker_env(monkeypatch)
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path))
    cluster = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_ro_instance(3, "d-0", "decode", ip="10.0.0.3"),
        _make_ro_instance(4, "d-1", "decode", ip="10.0.0.4"),
    ]
    call_order: list[str] = []

    with (
        patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls,
        patch("motor.controller.core.pd_switch_manager.NodeManagerApiClient") as mock_nm_cls,
    ):
        mock_im = mock_im_cls.return_value
        mock_im.get_instances.return_value = cluster
        mock_im.pause_instance.side_effect = lambda iid: (call_order.append(f"im_pause:{iid}") or True)
        mock_im.remove_instance.side_effect = lambda iid: (call_order.append(f"im_remove:{iid}") or True)

        mock_nm_cls.pause.side_effect = lambda nm: call_order.append("nm_pause") or {}
        mock_nm_cls.drain.side_effect = lambda nm, t: call_order.append(f"nm_drain:{t}") or {"drained": True}
        mock_nm_cls.switch_role.side_effect = lambda nm, role, target_job_name=None: (
            call_order.append(f"nm_switch:{role.value}:{target_job_name}")
            or {"status": "ok", "role": role.value, "job_name": target_job_name}
        )

        res = mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=1, d_instances_num=3, drain_timeout_sec=5.0))

    assert res["status"] == "succeeded"
    assert len(res["instances"]) == 1
    switched = res["instances"][0]
    assert switched["job_name"].startswith("decode-sw-")
    assert len(switched["job_name"]) == len("decode-sw-") + 8
    assert switched["old_instance_ids"] == [2]
    assert switched["from_role"] == "prefill"
    assert switched["to_role"] == "decode"
    assert switched["success"] is True
    assert switched["error"] is None
    assert call_order == [
        "nm_pause",
        "im_pause:2",
        "nm_drain:5.0",
        "im_remove:2",
        f"nm_switch:decode:{switched['job_name']}",
    ]


def test_switch_pd_instances_reports_partial_failure_without_rollback(tmp_path, monkeypatch):
    _clean_docker_env(monkeypatch)
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path))
    cluster = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_ro_instance(3, "p-2", "prefill", ip="10.0.0.3"),
        _make_ro_instance(4, "d-0", "decode", ip="10.0.0.4"),
    ]

    def _prepare_side_effect(nm, role, target_job_name=None):
        if nm.pod_ip == "10.0.0.2":
            raise RuntimeError("engine stop failed")
        return {"status": "ok", "role": role.value, "job_name": target_job_name}

    with (
        patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls,
        patch("motor.controller.core.pd_switch_manager.NodeManagerApiClient") as mock_nm_cls,
    ):
        mock_im = mock_im_cls.return_value
        mock_im.get_instances.return_value = cluster
        mock_im.pause_instance.return_value = True
        mock_nm_cls.pause.return_value = {}
        mock_nm_cls.switch_role.side_effect = _prepare_side_effect

        res = mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=1, d_instances_num=3, drain_timeout_sec=0.0))

    assert res["status"] == "partial_failed"
    by_old_id = {entry["old_instance_ids"][0]: entry for entry in res["instances"]}
    assert by_old_id[3]["success"] is True
    assert by_old_id[2]["success"] is False
    assert "engine stop failed" in by_old_id[2]["error"]
    mock_nm_cls.drain.assert_not_called()


def test_switch_pd_instances_asymmetric_merge_and_split_regroups_pods(tmp_path, monkeypatch):
    _clean_docker_env(monkeypatch)
    # P = 1 pod/instance, D = 2 pods/instance, same NPU/pod
    cfg = _write_user_config(
        tmp_path,
        {"single_p_instance_pod_num": 1, "single_d_instance_pod_num": 2, "p_pod_npu_num": 8, "d_pod_npu_num": 8},
    )

    def _make_2pod_d(ins_id: int, job_name: str, ip1: str, ip2: str) -> ReadOnlyInstance:
        inst = Instance(
            id=ins_id,
            job_name=job_name,
            model_name="qwen",
            role="decode",
            status=InsStatus.ACTIVE,
            parallel_config=ParallelConfig(tp_size=8),
        )
        inst.add_node_mgr(ip1, "8080")
        inst.add_node_mgr(ip2, "8080")
        inst.add_endpoints(ip1, {0: Endpoint(id=0, ip=ip1, business_port="9000", status=EndpointStatus.NORMAL)})
        inst.add_endpoints(ip2, {1: Endpoint(id=1, ip=ip2, business_port="9000", status=EndpointStatus.NORMAL)})
        return ReadOnlyInstance(inst)

    # 1) Merge: 4P (4 pods) + 1D (2 pods) -> 2P (2 pods) + 2D (4 pods)
    mgr = _reset_pd_switch_manager(cfg)
    cluster_merge = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_ro_instance(3, "p-2", "prefill", ip="10.0.0.3"),
        _make_ro_instance(4, "p-3", "prefill", ip="10.0.0.4"),
        _make_2pod_d(5, "d-0", "10.0.0.5", "10.0.0.6"),
    ]
    switch_calls: list[tuple[str, str, str | None, int | None]] = []
    with (
        patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls,
        patch("motor.controller.core.pd_switch_manager.NodeManagerApiClient") as mock_nm_cls,
    ):
        mock_im = mock_im_cls.return_value
        mock_im.get_instances.return_value = cluster_merge
        mock_im.pause_instance.return_value = True
        mock_nm_cls.pause.return_value = {}
        mock_nm_cls.switch_role.side_effect = lambda nm, role, target_job_name=None, target_dp_rpc_port=None: (
            switch_calls.append((nm.pod_ip, role.value, target_job_name, target_dp_rpc_port))
            or {
                "status": "ok",
                "role": role.value,
                "job_name": target_job_name,
                "dp_rpc_port": target_dp_rpc_port if target_dp_rpc_port is not None else 9001,
            }
        )

        # Invalid pod conservation (3*1 + 2*2 = 7 != 6)
        with pytest.raises(PDSwitchBadRequestError, match="Total pod count"):
            mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=3, d_instances_num=2, drain_timeout_sec=0.0))

        res_merge = mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=2, d_instances_num=2, drain_timeout_sec=0.0))

    assert res_merge["status"] == "succeeded"
    assert len(res_merge["instances"]) == 1
    merged = res_merge["instances"][0]
    assert merged["old_instance_ids"] == [3, 4]
    assert merged["to_role"] == "decode"
    assert merged["job_name"].startswith("decode-sw-")
    assert len(switch_calls) == 2
    assert {ip for ip, _, _, _ in switch_calls} == {"10.0.0.3", "10.0.0.4"}
    assert {jn for _, _, jn, _ in switch_calls} == {merged["job_name"]}
    assert switch_calls[0][3] is None
    assert switch_calls[1][3] == 9001

    # 2) Split: 2P (2 pods) + 2D (4 pods) -> 4P (4 pods) + 1D (2 pods)
    cluster_split = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_2pod_d(5, "d-0", "10.0.0.5", "10.0.0.6"),
        _make_2pod_d(6, "d-1", "10.0.0.7", "10.0.0.8"),
    ]
    split_calls: list[tuple[str, str, str | None]] = []
    with (
        patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls,
        patch("motor.controller.core.pd_switch_manager.NodeManagerApiClient") as mock_nm_cls,
    ):
        mock_im = mock_im_cls.return_value
        mock_im.get_instances.return_value = cluster_split
        mock_im.pause_instance.return_value = True
        mock_nm_cls.pause.return_value = {}
        mock_nm_cls.switch_role.side_effect = lambda nm, role, target_job_name=None: (
            split_calls.append((nm.pod_ip, role.value, target_job_name))
            or {"status": "ok", "role": role.value, "job_name": target_job_name}
        )

        res_split = mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=4, d_instances_num=1, drain_timeout_sec=0.0))

    assert res_split["status"] == "succeeded"
    assert len(res_split["instances"]) == 2
    split_job_names = {entry["job_name"] for entry in res_split["instances"]}
    assert len(split_job_names) == 2
    assert all(name.startswith("prefill-sw-") for name in split_job_names)
    assert {ip for ip, _, _ in split_calls} == {"10.0.0.7", "10.0.0.8"}
    assert {jn for _, _, jn in split_calls} == split_job_names


def test_switch_pd_instances_aborts_instance_if_replaced_before_remove(tmp_path, monkeypatch):
    _clean_docker_env(monkeypatch)
    mgr = _reset_pd_switch_manager(_write_user_config(tmp_path))
    cluster = [
        _make_ro_instance(1, "p-0", "prefill", ip="10.0.0.1"),
        _make_ro_instance(2, "p-1", "prefill", ip="10.0.0.2"),
        _make_ro_instance(3, "d-0", "decode", ip="10.0.0.3"),
        _make_ro_instance(4, "d-1", "decode", ip="10.0.0.4"),
    ]
    replacement = Instance(id=99, job_name="p-1", model_name="qwen", role="prefill")

    with (
        patch("motor.controller.core.pd_switch_manager.InstanceManager") as mock_im_cls,
        patch("motor.controller.core.pd_switch_manager.NodeManagerApiClient") as mock_nm_cls,
    ):
        mock_im = mock_im_cls.return_value
        mock_im.get_instances.return_value = cluster
        mock_im.pause_instance.return_value = True
        mock_im.remove_instance.return_value = False
        mock_im.get_instance_by_job_name.return_value = replacement
        mock_nm_cls.pause.return_value = {}

        res = mgr.switch_pd_instances(PDSwitchMsg(p_instances_num=1, d_instances_num=3, drain_timeout_sec=0.0))

    assert res["status"] == "failed"
    assert "replaced by id 99" in res["instances"][0]["error"]
    mock_nm_cls.switch_role.assert_not_called()
