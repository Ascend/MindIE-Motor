# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Unit tests for role-batched rolling upgrades of Motor P/D engine workloads."""

import io
import json
import ssl
import subprocess
import urllib.request
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy import parse_arguments
from examples.deployer.probe import probe
from lib import constant as C
from lib.utils import load_yaml
from upgrade.controller import ControllerUpgrade
from upgrade.coordinator import CoordinatorUpgrade
from upgrade.engine import EngineUpgrade, validate_topology
from upgrade.kubernetes import (
    EngineWorkload,
    InferEngineWorkload,
    InferServiceSetClient,
    KubectlClient,
    MotorManagementClient,
)
from upgrade.orchestrator import RollingUpgradeOrchestrator, select_upgrade_config, validate_rolling_upgrade_config


def _config(image="motor:old", p=2, d=2, mode=None, job="motor-test"):
    deploy = {
        C.CONFIG_JOB_ID: job,
        C.DEPLOY_MODE_CONFIG_KEY: mode or C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML,
        C.P_INSTANCES_NUM: p,
        C.D_INSTANCES_NUM: d,
        C.SINGER_P_INSTANCES_NUM: 1,
        C.SINGER_D_INSTANCES_NUM: 1,
    }
    if image is not None:
        deploy[C.IMAGE_NAME] = image
    return {
        C.MOTOR_DEPLOY_CONFIG: deploy,
        C.MOTOR_ENGINE_PREFILL_CONFIG: {"engine_config": {"model": "test-model"}},
        C.MOTOR_ENGINE_DECODE_CONFIG: {"engine_config": {"model": "test-model"}},
    }


def _instance(iid, role, pool="available", status="active"):
    return {
        "id": iid,
        "role": role,
        "dispatch_capabilities": ["decode_colocation"] if role == C.ROLE_DECODE else [],
        "job_name": f"motor-test-{'p' if role == C.ROLE_PREFILL else 'd'}{iid}",
        "pool": pool,
        "status": status,
        "endpoints": [{"ip": f"10.0.0.{iid}", "business_port": "10000"}],
    }


def _workload(instance, image="motor:old"):
    return EngineWorkload(
        "Deployment", f"ws-{instance['job_name'][-2:]}", "engine", ("pod",), image, instance["job_name"]
    )


def _drained(**kw):
    status = {
        "pool": "paused",
        "metrics_available": True,
        "request_count": 0,
        "drained": True,
        "endpoints": [{"waiting": 0, "running": 0}],
    }
    status.update(kw)
    return status


def _clock(step=0.001):
    state = {"now": 0.0}

    def tick():
        state["now"] += step
        return state["now"]

    return tick


class _Rig:
    """One fake kube + management surface shared by the orchestrator tests."""

    serving = (("coordinator-pod", "10.0.0.1"),)

    def __init__(self, instances, images=None, drain_fn=None, fail_start=None, fail_wait=None, probe=True):
        self.instances = instances
        self.images = dict(images or {i["job_name"]: "motor:old" for i in instances})
        self.drain_fn = drain_fn or (lambda _iid: _drained())
        self.fail_start = fail_start
        self.fail_wait = fail_wait
        self.probe = probe
        self.events, self.replacements, self.resumed = [], [], []

    def _set(self, key, pool, status):
        item = next(i for i in self.instances if key in (i["id"], i["job_name"]))
        item["pool"], item["status"] = pool, status

    # kube surface
    def ready_pod(self, component="coordinator"):
        return f"{component}-pod"

    def discover_workload(self, instance):
        return _workload(instance, self.images[instance["job_name"]])

    def workload_image(self, workload):
        return self.images[workload.job_name]

    def pod_uids(self, workload):
        return {workload.job_name}

    def wait_pods_removed(self, old_uids, _timeout):
        for uid in old_uids:
            self.events.append(("removed", uid))

    def release(self, instance_id, job_name):
        assert any(event == ("removed", job_name) for event in self.events)
        self.events.append(("release", job_name))

    def start_replace(self, workload, image):
        self.events.append(("start", workload.job_name))
        self.replacements.append((workload.job_name, image))
        if self.fail_start and self.fail_start(workload.job_name, image):
            raise RuntimeError("set image failed")
        self.images[workload.job_name] = image

    def wait_replaced(self, workload, _timeout):
        self.events.append(("wait", workload.job_name))
        if self.fail_wait and self.fail_wait(workload.job_name, self.images[workload.job_name]):
            raise TimeoutError("rollout timeout")
        self._set(workload.job_name, "available", "active")

    def probe_coordinator(self, *_a, **_kw):
        return self.probe

    def serving_coordinators(self, _service):
        return list(self.serving)

    def management_request(self, *_a):
        return {"instances": [dict(i) for i in self.instances]}

    # management surface
    def controller_tracks_instances(self, _ids):
        return True

    def list_instances(self):
        return self.instances

    def quiesce(self, instance_id, _timeout):
        self.events.append(("quiesce", instance_id))
        self._set(int(instance_id), "paused", "paused")

    def drain_status(self, instance_id, *, deadline):
        self.events.append(("drain", instance_id))
        return self.drain_fn(int(instance_id))

    def resume(self, instance_id):
        self.resumed.append(instance_id)
        self._set(int(instance_id), "available", "active")


def _orchestrate(rig, config=None, timeout=60, **run_kwargs):
    return RollingUpgradeOrchestrator(rig, rig, config or _config(image="motor:new"), timeout).run(**run_kwargs)


def test_upgrade_saves_only_user_config(monkeypatch):
    from upgrade import orchestrator

    kube = Mock()
    monkeypatch.setattr(orchestrator, "KubectlClient", Mock(return_value=kube))
    monkeypatch.setattr(orchestrator, "get_baseline_config_from_configmap", lambda _: _config())
    monkeypatch.setattr(orchestrator, "configmap_name", lambda: "motor-config")
    monkeypatch.setattr(orchestrator, "rolling_upgrade", lambda *args, **kwargs: kwargs["save_target"]())
    target = _config(image="motor:new")
    orchestrator.upgrade_from_config(target, "user_config.json", "all", 60, show_progress=False)
    resource, operations = kube.patch_json.call_args.args
    assert resource == "configmap/motor-config"
    assert len(operations) == 1 and operations[0]["path"] == "/data/user_config.json"
    assert json.loads(operations[0]["value"]) == target


def test_validate_config_allows_image_only_change():
    validate_rolling_upgrade_config(_config(), _config(image="motor:new"))


def test_validate_config_rejects_topology_change():
    target = _config(image="motor:new")
    target[C.MOTOR_DEPLOY_CONFIG][C.D_INSTANCES_NUM] = 3

    with pytest.raises(ValueError, match="--update_instance_num"):
        validate_rolling_upgrade_config(_config(), target)


def test_validate_config_rejects_disaggregated_or_missing_roles():
    hybrid = _config()
    hybrid[C.MOTOR_DEPLOY_CONFIG][C.HYBRID_INSTANCES_NUM] = 1
    with pytest.raises(ValueError, match="disaggregated P/D"):
        validate_rolling_upgrade_config(hybrid, deepcopy(hybrid))

    with pytest.raises(ValueError, match="at least one P instance and one D instance"):
        validate_rolling_upgrade_config(_config(d=0), _config(d=0))


def test_validate_config_rejects_unsupported_deployment_mode():
    mode = C.DEPLOY_MODE_RBG

    with pytest.raises(ValueError, match="multi_deployment and infer_service_set"):
        validate_rolling_upgrade_config(_config(mode=mode), _config(mode=mode))


def test_validate_config_rejects_non_image_setting_change():
    target = _config(image="motor:new")
    target[C.MOTOR_DEPLOY_CONFIG]["weight_mount_path"] = "/mnt/weight/other"

    with pytest.raises(ValueError, match="only changes images"):
        validate_rolling_upgrade_config(_config(), target)


@pytest.mark.parametrize(
    "component, sections",
    [
        ("controller", {C.MOTOR_CONTROLLER_CONFIG}),
        ("coordinator", {C.MOTOR_COORDINATOR_CONFIG}),
        ("engine", {C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG}),
    ],
)
def test_component_upgrade_keeps_unselected_images(component, sections):
    baseline = _config()
    target = _config(image="motor:new")

    selected = select_upgrade_config(baseline, target, component)

    assert selected[C.MOTOR_DEPLOY_CONFIG] == baseline[C.MOTOR_DEPLOY_CONFIG]
    assert {
        section
        for section, config in selected.items()
        if isinstance(config, dict) and config.get(C.IMAGE_NAME) == "motor:new"
    } == sections


def test_validate_config_allows_only_control_plane_image_to_change():
    target = _config()
    target[C.MOTOR_CONTROLLER_CONFIG] = {C.IMAGE_NAME: "motor:new"}

    validate_rolling_upgrade_config(_config(), target)


@pytest.mark.parametrize(
    "component, fails", [("controller", False), ("controller", True), ("coordinator", False), ("coordinator", True)]
)
def test_control_plane_upgrade_skips_engines_and_restores_failed_component(monkeypatch, component, fails):
    rig = _Rig([_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)])
    orchestrator = RollingUpgradeOrchestrator(rig, rig, _config(p=1, d=1), 60)
    prepare_engines = Mock()
    monkeypatch.setattr(orchestrator.engine, "prepare", prepare_engines)
    stage = Mock(image="motor:new", mutated=True)
    stage.precheck.return_value = True
    if fails:
        stage.run.side_effect = RuntimeError("verification failed")
    factories = {name: Mock(return_value=stage) for name in ("controller", "coordinator")}
    for name, factory in factories.items():
        monkeypatch.setattr(f"upgrade.orchestrator.{name.capitalize()}Upgrade", factory)
    save_completed, save_target = Mock(), Mock()
    args = {
        "controller_image": "motor:new" if component == "controller" else None,
        "coordinator_image": "motor:new" if component == "coordinator" else None,
        "upgrade_engines": False,
        "save_completed": save_completed,
        "save_target": save_target,
    }

    if fails:
        with pytest.raises(RuntimeError, match="verification failed"):
            orchestrator.run(**args)
        stage.rollback.assert_called_once()
        save_completed.assert_called_once_with({})
        save_target.assert_not_called()
    else:
        orchestrator.run(**args)
        save_completed.assert_called_once_with({getattr(C, f"MOTOR_{component.upper()}_CONFIG"): "motor:new"})
        save_target.assert_called_once()
        stage.rollback.assert_not_called()
    stage.run.assert_called_once()
    prepare_engines.assert_not_called()
    for name in factories.keys() - {component}:
        factories[name].assert_not_called()


def test_coordinator_restores_only_started_native_deployment(monkeypatch):
    upgrade = CoordinatorUpgrade(Mock(), _config(), "motor:new")
    baseline = {
        "metadata": {"name": "coordinator"},
        "spec": {"template": {"spec": {"containers": [{"name": "mindie-motor-coordinator", "image": "motor:old"}]}}},
    }
    untouched = deepcopy(baseline)
    untouched["metadata"]["name"] = "untouched"
    upgrade.deployment = baseline
    upgrade.deployments = [baseline, untouched]
    upgrade._native_replacements = [baseline]
    replace, verify = Mock(), Mock()
    monkeypatch.setattr(CoordinatorUpgrade, "_update_deployment", replace)
    monkeypatch.setattr(CoordinatorUpgrade, "_verify_native_rollout", verify)

    upgrade.rollback(Mock(), {"job"})

    replace.assert_called_once_with(baseline)
    verify.assert_called_once_with("coordinator")


@pytest.mark.parametrize("original_changed", [True, False])
def test_ha_coordinator_rolls_back_original_group_behind_bridge(monkeypatch, original_changed):
    kube = Mock()
    config = _config()
    config[C.MOTOR_COORDINATOR_CONFIG] = {C.STANDBY_CONFIG: {C.ENABLE_MASTER_STANDBY: True}}
    upgrade = CoordinatorUpgrade(kube, config, "motor:new")
    deployment = {
        "metadata": {"name": "original"},
        "spec": {
            "replicas": 2,
            "template": {"spec": {"containers": [{"name": "mindie-motor-coordinator", "image": "motor:old"}]}},
        },
    }
    upgrade.deployment = deployment
    upgrade.deployments = [deployment]
    upgrade.bridge = "bridge"
    upgrade.selector = {"app": "coordinator"}
    upgrade._original_changed = original_changed
    kube.json.return_value = {"spec": {"selector": {**upgrade.selector, "motor-coordinator-upgrade": "original"}}}
    bridge = {"metadata": {"name": "bridge"}}
    original = {"metadata": {"name": "original", "labels": {}}}
    calls = Mock()
    monkeypatch.setattr(upgrade, "_pods", lambda name: [bridge] if name == "bridge" else [original])
    monkeypatch.setattr(upgrade, "_ready", lambda pods: pods)
    monkeypatch.setattr(upgrade, "_delete_bridge", calls.delete_bridge)
    monkeypatch.setattr(upgrade, "_route", calls.route)
    monkeypatch.setattr(upgrade, "_probe_service", Mock(return_value=True))
    monkeypatch.setattr(CoordinatorUpgrade, "_update_deployment", calls.replace)
    monkeypatch.setattr(CoordinatorUpgrade, "_wait_verified", calls.verify)
    calls.verify.return_value = original

    upgrade.rollback(Mock(), {"job"})

    expected = ["replace"] if original_changed else []
    assert [call[0] for call in calls.mock_calls] == expected + ["verify", "route", "delete_bridge"]
    if original_changed:
        calls.replace.assert_called_once_with(deployment, parallel=2)
    else:
        calls.replace.assert_not_called()
    calls.verify.assert_called_once_with("original", {"job"}, replicas=2)


@pytest.mark.parametrize(
    "option, scope",
    [
        ("--rolling-upgrade", "all"),
        ("--upgrade-controller", "controller"),
        ("--upgrade-coordinator", "coordinator"),
        ("--upgrade-engine", "engine"),
    ],
)
def test_upgrade_options_select_one_scope(monkeypatch, option, scope):
    monkeypatch.setattr("sys.argv", ["deploy.py", option])
    assert parse_arguments().rolling_upgrade == scope


def test_upgrade_options_are_mutually_exclusive(monkeypatch):
    monkeypatch.setattr("sys.argv", ["deploy.py", "--rolling-upgrade", "--upgrade-engine"])
    with pytest.raises(SystemExit) as error:
        parse_arguments()
    assert error.value.code == 2


def test_validate_topology_accepts_healthy_pair_and_rejects_unavailable():
    validate_topology([_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)])

    with pytest.raises(RuntimeError, match="not ACTIVE and available"):
        validate_topology([_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE, "paused", "paused")])
    with pytest.raises(RuntimeError, match="Both P and D"):
        validate_topology([_instance(1, C.ROLE_PREFILL)])


def test_validate_role_images_rejects_inconsistent_images():
    workloads = [
        _workload(_instance(1, C.ROLE_DECODE), "motor:old"),
        _workload(_instance(2, C.ROLE_DECODE), "motor:new"),
    ]

    with pytest.raises(RuntimeError, match="inconsistent or missing"):
        EngineUpgrade._validate_role_images(C.ROLE_DECODE, workloads)


def test_is_drained_requires_every_condition():
    assert EngineUpgrade._is_drained(_drained()) is True
    assert EngineUpgrade._is_drained(_drained(request_count=1)) is False
    assert EngineUpgrade._is_drained(_drained(metrics_available=False)) is False
    assert EngineUpgrade._is_drained(_drained(drained=False)) is False


def test_wait_role_drained_requires_three_stable_polls(monkeypatch):
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock())
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    calls = {"n": 0}

    def drain(_iid):
        calls["n"] += 1
        return _drained()

    rig = _Rig([_instance(2, C.ROLE_DECODE, "paused", "paused")], drain_fn=drain)
    RollingUpgradeOrchestrator(rig, rig, _config(), 10).engine._wait_role_drained(rig.instances)

    assert calls["n"] == 3


def test_wait_role_drained_continues_after_timeout(monkeypatch, caplog):
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock(step=1.0))
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    rig = _Rig(
        [_instance(2, C.ROLE_DECODE, "paused", "paused")],
        drain_fn=lambda _iid: _drained(request_count=2, drained=False),
    )

    RollingUpgradeOrchestrator(rig, rig, _config(), 3).engine._wait_role_drained(rig.instances)
    assert "continuing with replacement" in caplog.text


def test_drain_deadline_stops_batch_and_limits_http_timeout(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("upgrade.engine.time.monotonic", lambda: now[0])
    kube = KubectlClient("motor-test")
    monkeypatch.setattr(kube, "ready_pod", lambda _: "controller")
    monkeypatch.setattr(kube, "_pod_ip", lambda _: "10.0.0.7")
    opener = Mock()
    monkeypatch.setattr(kube, "_http_transport", lambda _: ("http", {}, opener))

    def slow_query(*_args, **_kwargs):
        now[0] = 4.0
        return io.BytesIO(json.dumps(_drained()).encode())

    opener.open.side_effect = slow_query
    engine = RollingUpgradeOrchestrator(kube, MotorManagementClient(kube), _config(), 3).engine
    engine._wait_role_drained([{"id": 1}, {"id": 2}])

    opener.open.assert_called_once()
    assert opener.open.call_args.kwargs["timeout"] == 3


def test_orchestrator_upgrades_decode_before_prefill(monkeypatch):
    monkeypatch.setattr("upgrade.engine._DRAIN_STABLE_POLLS", 1)
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock())
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    instances = [
        _instance(i, r) for i, r in ((1, C.ROLE_PREFILL), (2, C.ROLE_PREFILL), (3, C.ROLE_DECODE), (4, C.ROLE_DECODE))
    ]
    rig = _Rig(instances)
    _orchestrate(rig)

    last_decode = max(i for i, e in enumerate(rig.events) if "d4" in str(e))
    first_prefill = min(i for i, e in enumerate(rig.events) if "p1" in str(e))
    assert last_decode < first_prefill
    for instance in instances:
        job_name = instance['job_name']
        assert rig.events.index(('removed', job_name)) < rig.events.index(('release', job_name))
        assert rig.events.index(('release', job_name)) < rig.events.index(('wait', job_name))


def test_orchestrator_rolls_back_changed_and_resumes_unchanged(monkeypatch):
    monkeypatch.setattr("upgrade.engine._DRAIN_STABLE_POLLS", 1)
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock())
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE), _instance(3, C.ROLE_DECODE)]
    rig = _Rig(instances, fail_start=lambda job, image: job.endswith("d3") and image == "motor:new")

    with pytest.raises(RuntimeError, match="set image failed"):
        _orchestrate(rig, _config(image="motor:new", p=1, d=2))

    assert ("motor-test-d2", "motor:old") in rig.replacements
    assert rig.resumed == [3]


def test_drain_timeout_continues_upgrading_all_instances(monkeypatch):
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock())
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE), _instance(3, C.ROLE_DECODE)]
    rig = _Rig(instances, drain_fn=lambda _iid: _drained(request_count=1, drained=False))

    _orchestrate(rig, _config(image="motor:new", p=1, d=2), timeout=1)

    assert rig.replacements == [
        ("motor-test-d2", "motor:new"),
        ("motor-test-d3", "motor:new"),
        ("motor-test-p1", "motor:new"),
    ]
    assert not rig.resumed


def test_start_replace_patches_recreate_then_sets_image(monkeypatch):
    calls = []
    kube = KubectlClient("motor-test")
    monkeypatch.setattr(
        kube, "_run", lambda *a, timeout, stdin=None: calls.append(a) or subprocess.CompletedProcess(a, 0, "", "")
    )

    kube.start_replace(EngineWorkload("Deployment", "engine-d0", "engine", ("pod",)), "motor:new")

    assert [c[0] for c in calls] == ["patch", "set"] and "engine=motor:new" in calls[1]


def test_start_replace_rejects_non_deployment_workload():
    with pytest.raises(RuntimeError, match="requires Deployment workloads"):
        KubectlClient("motor-test").start_replace(EngineWorkload("StatefulSet", "e", "engine", ("pod",)), "motor:new")


def test_wait_replaced_uses_rollout_status(monkeypatch):
    calls = []
    kube = KubectlClient("motor-test")
    monkeypatch.setattr(
        kube,
        "_run",
        lambda *a, timeout, stdin=None: calls.append((a, timeout)) or subprocess.CompletedProcess(a, 0, "", ""),
    )

    kube.wait_replaced(EngineWorkload("Deployment", "engine-d0", "engine", ("pod",)), 30.0)

    assert calls[-1][0][:3] == ("rollout", "status", "deployment.apps/engine-d0")
    assert calls[-1][0][-1] == "--timeout=30s"


def test_quiesce_posts_to_controller_with_timeout():
    requests = []

    class Rig(_Rig):
        def management_request(self, *args):
            requests.append(args)
            return {}

    MotorManagementClient(Rig([])).quiesce(7, 600)

    assert requests == [
        ("controller-pod", "controller", "POST", "/controller/instances/7/quiesce", {"timeout_sec": 600})
    ]


@pytest.mark.parametrize("role", [C.ROLE_PREFILL, C.ROLE_DECODE])
def test_verify_fallback_engine_requires_an_available_instance(role):
    instance = _instance(1, C.ROLE_DECODE)
    instance["dispatch_capabilities"] = []
    rig = _Rig([instance])
    orchestrator = RollingUpgradeOrchestrator(rig, rig, _config(), 60)

    with pytest.raises(RuntimeError, match="No role [PD] engine is available"):
        orchestrator.engine._verify_fallback_engine(role)


def test_verify_serving_view_rejects_forbidden_role(monkeypatch):
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock(step=1.0))
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    rig = _Rig([_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)])
    orchestrator = RollingUpgradeOrchestrator(rig, rig, _config(), 1)

    with pytest.raises(TimeoutError, match="did not verify routing"):
        orchestrator.engine._verify_serving_view({C.ROLE_PREFILL}, forbidden_role=C.ROLE_DECODE)


def test_validate_config_requires_job_id():
    base = _config(job="")

    with pytest.raises(ValueError, match="Missing motor_deploy_config.job_id"):
        validate_rolling_upgrade_config(base, deepcopy(base))


def test_validate_instance_counts_rejects_wrong_count():
    orchestrator = RollingUpgradeOrchestrator(_Rig([]), _Rig([]), _config(p=1, d=3), 60)

    with pytest.raises(RuntimeError, match="Role D has 1 registered instances but requires 3"):
        orchestrator.engine._validate_instance_counts([_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)])


def test_wait_role_drained_resets_on_unavailable_metrics(monkeypatch):
    """A failed drain-status query must clear the consecutive-zero counter."""
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock())
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    seq = ["ok", "fail", "ok", "ok", "ok"]
    calls = {"n": 0}

    def drain(_iid):
        outcome = seq[min(calls["n"], len(seq) - 1)]
        calls["n"] += 1
        if outcome == "fail":
            raise RuntimeError("No ready controller Pod found")
        return _drained()

    rig = _Rig([_instance(2, C.ROLE_DECODE, "paused", "paused")], drain_fn=drain)
    RollingUpgradeOrchestrator(rig, rig, _config(), 10).engine._wait_role_drained(rig.instances)

    # 1 ok, fail resets the streak, then three consecutive ok: five queries
    assert calls["n"] == 5


def test_orchestrator_skips_role_already_on_target_image():
    rig = _Rig(
        [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)],
        images={"motor-test-p1": "motor:new", "motor-test-d2": "motor:new"},
    )
    _orchestrate(rig, _config(image="motor:new", p=1, d=1))

    assert rig.events == []


def test_missing_image_rolls_back_failed_role(monkeypatch):
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _: None)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)]
    rig = _Rig(instances, fail_wait=lambda _job, image: image == "motor:missing")
    saved = []
    with pytest.raises(TimeoutError, match="rollout timeout"):
        _orchestrate(rig, _config(image="motor:missing", p=1, d=1), save_target=lambda: saved.append(True))
    assert rig.images == {"motor-test-p1": "motor:old", "motor-test-d2": "motor:old"}
    assert saved == []


def test_prefill_rollback_failure_preserves_serving_decode(monkeypatch):
    monkeypatch.setattr("upgrade.engine._DRAIN_STABLE_POLLS", 1)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)]
    rig = _Rig(instances, fail_wait=lambda job, image: job == "motor-test-p1")

    with pytest.raises(RuntimeError, match="Role P recovery failed"):
        _orchestrate(rig, _config(image="motor:new", p=1, d=1))

    assert rig.images["motor-test-d2"] == "motor:new"
    assert rig.events.count(("quiesce", 2)) == 1


def test_prefill_failure_rolls_back_completed_decode_role(monkeypatch):
    """D completed, P failed: the completed D batch must be restored to its old image."""
    monkeypatch.setattr("upgrade.engine._DRAIN_STABLE_POLLS", 1)
    monkeypatch.setattr("upgrade.engine.time.monotonic", _clock())
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)]
    rig = _Rig(instances, fail_wait=lambda job, image: job == "motor-test-p1" and image == "motor:new")

    controller = Mock(image="controller:new", mutated=True)
    coordinator = Mock(image="coordinator:new", mutated=True)
    monkeypatch.setattr("upgrade.orchestrator.ControllerUpgrade", Mock(return_value=controller))
    monkeypatch.setattr("upgrade.orchestrator.CoordinatorUpgrade", Mock(return_value=coordinator))
    save_completed = Mock()

    with pytest.raises(TimeoutError, match="rollout timeout"):
        _orchestrate(
            rig,
            _config(image="motor:new", p=1, d=1),
            controller_image=controller.image,
            coordinator_image=coordinator.image,
            save_completed=save_completed,
        )

    controller.rollback.assert_not_called()
    coordinator.rollback.assert_not_called()
    assert save_completed.call_args.args[0] == {
        C.MOTOR_CONTROLLER_CONFIG: controller.image,
        C.MOTOR_COORDINATOR_CONFIG: coordinator.image,
    }

    # D was already switched, so it must be replaced back to motor:old
    assert ("motor-test-d2", "motor:new") in rig.replacements
    assert ("motor-test-d2", "motor:old") in rig.replacements
    assert rig.events.count(("drain", 2)) == 1


@pytest.mark.parametrize(
    "component,port_key,port",
    [("controller", "controller_api_port", 2026), ("coordinator", "coordinator_api_mgmt_port", 3026)],
)
def test_management_request_uses_configured_port(tmp_path, monkeypatch, component, port_key, port):
    config = {f"motor_{component}_config": {"api_config": {port_key: port}}}
    opener = Mock()
    opener.open.return_value = io.BytesIO(b'{"ready": true}')
    monkeypatch.setattr(urllib.request, "build_opener", Mock(return_value=opener))
    kube = KubectlClient("motor-test", config, tmp_path)
    read_pod = Mock(return_value={"status": {"podIP": "2001:db8::1"}})
    monkeypatch.setattr(kube, "json", read_pod)
    monkeypatch.setattr(kube, "_run", Mock(side_effect=AssertionError("must not use kubectl exec")))

    assert kube.management_request("test-pod", component, "GET", "/ready", None) == {"ready": True}
    read_pod.assert_called_once_with("pod", "test-pod")
    assert opener.open.call_args.args[0].full_url == f"http://[2001:db8::1]:{port}/ready"


def test_management_request_rejects_missing_credentials(tmp_path):
    config = {"motor_controller_config": {"mgmt_tls_config": {"enable_tls": True, "ca_file": "ca.crt"}}}
    kube = KubectlClient("motor-test", config, tmp_path)
    with pytest.raises(ValueError, match="missing.*ca.crt"):
        kube._http_transport("controller")


def test_management_request_reports_certificate_identity_failure(monkeypatch):
    kube = KubectlClient("motor-test")
    monkeypatch.setattr(kube, "_pod_ip", lambda _: "10.0.0.7")
    opener = Mock()
    error = ssl.SSLCertVerificationError()
    error.verify_message = "IP address mismatch"
    opener.open.side_effect = urllib.error.URLError(error)
    monkeypatch.setattr(kube, "_http_transport", lambda _: ("https", {}, opener))
    with pytest.raises(RuntimeError, match="TLS verification failed for 10.0.0.7: IP address mismatch"):
        kube.management_request("controller", "controller", "GET", "/liveness", None)


def test_management_request_loads_local_tls_and_api_key(tmp_path, monkeypatch):
    (tmp_path / "management.key").write_text("test-key\n", encoding="utf-8")
    config = {
        "motor_coordinator_config": {
            "mgmt_api_key_config": {"enable_api_key": True, "api_key_file": "management.key"},
            "mgmt_tls_config": {
                "enable_tls": True,
                "ca_file": "ca.crt",
                "cert_file": "client.crt",
                "key_file": "client.key",
            },
        }
    }
    for name in ("ca.crt", "client.crt", "client.key"):
        (tmp_path / name).touch()
    make_context = Mock()
    monkeypatch.setattr(ssl, "create_default_context", make_context)
    opener = Mock()
    opener.open.return_value = io.BytesIO(b"{}")
    monkeypatch.setattr(urllib.request, "build_opener", Mock(return_value=opener))
    kube = KubectlClient("motor-test", config, tmp_path)
    monkeypatch.setattr(kube, "json", Mock(return_value={"status": {"podIP": "10.0.0.7"}}))

    kube.management_request("coordinator", "coordinator", "GET", "/instances", None)

    make_context.assert_called_once_with(cafile=tmp_path / "ca.crt")
    make_context.return_value.load_cert_chain.assert_called_once_with(
        certfile=tmp_path / "client.crt", keyfile=tmp_path / "client.key", password=None
    )
    request = opener.open.call_args.args[0]
    assert request.full_url == "https://10.0.0.7:1026/instances"
    assert request.get_header("X-motor-management-key") == "test-key"


def test_run_raises_with_stderr_when_kubectl_fails(monkeypatch):
    monkeypatch.setattr(
        "lib.generator.k8s_utils.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "deployment not found"),
    )

    with pytest.raises(RuntimeError, match="Command failed.*deployment not found"):
        KubectlClient("motor-test")._run("get", "pods", timeout=10)


def test_coordinator_probe_uses_single_non_streaming_request(monkeypatch):
    kube = KubectlClient("motor-test")
    opener = Mock()
    opener.open.return_value = io.BytesIO(b'{"choices": [{}]}')
    monkeypatch.setattr(urllib.request, "build_opener", Mock(return_value=opener))
    monkeypatch.setattr(kube, "_pod_ip", lambda _: "10.0.0.7")
    assert kube.probe_coordinator("coordinator", "Qwen3-8B", None)
    request = opener.open.call_args.args[0]
    assert json.loads(request.data)["stream"] is False
    assert request.full_url == "http://10.0.0.7:1025/v1/chat/completions"
    opener.open.assert_called_once()


def test_serving_coordinators_keeps_only_ready_pods(monkeypatch):
    kube = KubectlClient("motor-test")
    monkeypatch.setattr(
        kube,
        "json",
        lambda *_a: {
            "items": [
                {
                    "endpoints": [
                        {
                            "conditions": {"ready": True},
                            "targetRef": {"kind": "Pod", "name": "a"},
                            "addresses": ["10.0.0.2"],
                        },
                        {
                            "conditions": {"ready": False},
                            "targetRef": {"kind": "Pod", "name": "b"},
                            "addresses": ["10.0.0.3"],
                        },
                    ]
                }
            ]
        },
    )

    assert kube.serving_coordinators("svc") == [("a", "10.0.0.2")]


def test_resume_polls_until_active(monkeypatch):
    states = iter(["recovering", "active"])
    calls = []

    class Rig(_Rig):
        def management_request(self, *args):
            _pod, _component, method, path, _payload = args
            calls.append((method, path))
            return {} if method == "POST" else {"data": {"state": next(states)}}

    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    MotorManagementClient(Rig([])).resume(7)

    assert calls[0] == ("POST", "/controller/instances/7/resume") and len(calls) == 3


def test_list_instances_rejects_invalid_response():
    class Rig(_Rig):
        def management_request(self, *_a):
            return {"instances": "not-a-list"}

    with pytest.raises(RuntimeError, match="invalid response"):
        MotorManagementClient(Rig([])).list_instances()


@pytest.mark.parametrize("conflict", ["disabled", "pipeline_parallel", "native_pipeline_parallel", "recompute_json"])
def test_rejects_unavailable_prefill_fallback_before_quiesce(conflict):
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)]
    rig = _Rig(instances)
    config = _config(image="motor:new", p=1, d=1)
    if conflict == "disabled":
        config[C.MOTOR_COORDINATOR_CONFIG] = {"scheduler_config": {"enable_pd_separation_fallback_to_hybrid": False}}
    elif conflict == "pipeline_parallel":
        config[C.MOTOR_ENGINE_PREFILL_CONFIG]["model_config"] = {"parallel_config": {"pp_size": 2}}
    elif conflict == "native_pipeline_parallel":
        config[C.MOTOR_ENGINE_PREFILL_CONFIG]["engine_config"]["pipeline-parallel-size"] = 2
    else:
        config[C.MOTOR_ENGINE_DECODE_CONFIG]["engine_config"]["additional_config"] = json.dumps(
            {"scheduler-config": {"recompute-scheduler-enable": True}}
        )

    from motor.config.coordinator import CoordinatorConfig

    runtime = CoordinatorConfig()
    runtime.scheduler_config.enable_pd_separation_fallback_to_hybrid = conflict != "disabled"
    runtime._apply_pd_fallback_guard(config)
    assert not runtime.scheduler_config.enable_pd_separation_fallback_to_hybrid
    with pytest.raises(RuntimeError, match="Coordinator P/D co-location fallback is disabled"):
        _orchestrate(rig, config)
    assert not any(event[0] == "quiesce" for event in rig.events)
    assert not rig.replacements


def test_precheck_rejects_unavailable_decode_fallback_before_any_upgrade(monkeypatch):
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)]
    instances[1]["dispatch_capabilities"] = []
    rig = _Rig(instances)
    controller = Mock()
    monkeypatch.setattr("upgrade.orchestrator.ControllerUpgrade", Mock(return_value=controller))

    with pytest.raises(RuntimeError, match="No role D engine is available"):
        _orchestrate(rig, _config(image="motor:new", p=1, d=1), controller_image="motor:new")

    controller.run.assert_not_called()
    assert not rig.events
    assert not rig.replacements


def test_precheck_only_requires_fallback_for_changed_roles(monkeypatch):
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _s: None)
    instances = [_instance(1, C.ROLE_PREFILL), _instance(2, C.ROLE_DECODE)]
    instances[1]["dispatch_capabilities"] = []
    rig = _Rig(instances)
    config = _config(p=1, d=1)
    config[C.MOTOR_ENGINE_DECODE_CONFIG][C.IMAGE_NAME] = "motor:new"

    _orchestrate(rig, config)

    assert rig.replacements == [("motor-test-d2", "motor:new")]


def test_coordinator_replacement_deployment_has_uninstall_label():
    kube = Mock()
    name = "coordinator-replacement"
    upgrade = CoordinatorUpgrade(kube, _config(), "motor:new")
    source = {
        "metadata": {"labels": {"app": "mindie-motor-coordinator"}},
        "spec": {
            "template": {
                "metadata": {"labels": {"app": "mindie-motor-coordinator"}},
                "spec": {"containers": [{"name": "mindie-motor-coordinator", "image": "motor:old"}]},
            }
        },
    }

    upgrade.deployment = source
    upgrade.bridge = name
    upgrade._isolate_bridge_config = Mock()
    upgrade._create_bridge()

    deployment = kube.create_json.call_args.args[0]
    assert deployment["metadata"]["labels"] == {
        "app": "mindie-motor-coordinator",
        "motor-coordinator-replica": name,
    }
    assert deployment["spec"]["template"]["metadata"]["labels"]["motor-coordinator-replica"] == name


@pytest.mark.parametrize(
    "role,probe_type,status_code,body,exit_code",
    [
        ("coordinator", "readiness", 200, {"ready": True}, 0),
        ("coordinator", "readiness", 200, {"ready": False}, 0),
        ("coordinator", "readiness", 200, {}, 0),
        ("coordinator", "readiness", 503, {}, 1),
        ("coordinator", "liveness", 200, {}, 0),
        ("controller", "readiness", 200, {}, 0),
    ],
)
def test_probe_uses_http_status(monkeypatch, role, probe_type, status_code, body, exit_code):
    monkeypatch.setattr(probe.sys, "argv", ["probe.py", role, probe_type])
    monkeypatch.setenv("POD_IP", "127.0.0.1")
    monkeypatch.setattr(probe, "get_config", lambda _role: {})
    client = Mock()
    client.get.return_value = probe.httpx.Response(status_code, json=body)
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: nullcontext(client))

    with pytest.raises(SystemExit) as error:
        probe.main()

    assert error.value.code == exit_code


@pytest.mark.parametrize("ha", [False, True])
def test_coordinator_syncs_readiness_probe_before_creating_replacements(monkeypatch, ha):
    kube = Mock()
    config = _config()
    config[C.MOTOR_COORDINATOR_CONFIG] = {C.STANDBY_CONFIG: {C.ENABLE_MASTER_STANDBY: ha}}
    upgrade = CoordinatorUpgrade(kube, config, "motor:new")
    upgrade.deployments = [
        {"spec": {"template": {"spec": {"volumes": [{"name": "motor-config", "configMap": {"name": "config"}}]}}}}
    ]

    def verify_probe_updated(*_args):
        kube.patch_json.assert_called_once()
        resource, operations = kube.patch_json.call_args.args
        assert resource == "configmap/config"
        assert operations[0]["path"] == "/data/probe.py"
        assert operations[0]["value"] == Path(probe.__file__).read_text(encoding="utf-8")

    replacement = Mock(side_effect=verify_probe_updated)
    monkeypatch.setattr(upgrade, "_run_ha" if ha else "_run_native", replacement)
    upgrade.run(Mock(), set())

    replacement.assert_called_once()


@pytest.mark.parametrize("ha,surge,unavailable", [(False, 1, 0), (True, 2, 2)])
def test_coordinator_rollout_replaces_template_and_keeps_selector(ha, surge, unavailable):
    kube = Mock()
    config = _config()
    config[C.MOTOR_COORDINATOR_CONFIG] = {C.STANDBY_CONFIG: {C.ENABLE_MASTER_STANDBY: ha}}
    sync = Mock()
    upgrade = CoordinatorUpgrade(kube, config, "motor:new", sync_image=sync)
    deployment = {
        "metadata": {"name": "coordinator", "resourceVersion": "9"},
        "spec": {
            "template": {
                "metadata": {"labels": {"app": "mindie-motor-coordinator", "motor-coordinator-upgrade": "original"}},
                "spec": {"containers": [{"name": "mindie-motor-coordinator", "image": "motor:old"}]},
            }
        },
    }

    def read_deployment(*_args):
        sync.assert_called_once_with(deployment, "motor:new")
        return deployment

    kube.json.side_effect = read_deployment

    upgrade._update_deployment(deployment, parallel=surge)

    operations = {op["path"]: op["value"] for op in kube.patch_json.call_args.args[1]}
    template = operations["/spec/template"]
    assert operations["/spec/strategy"]["rollingUpdate"] == {"maxSurge": surge, "maxUnavailable": unavailable}
    assert operations["/spec/minReadySeconds"] == 15
    assert "/spec/selector" not in operations
    assert "motor-coordinator-upgrade" not in template["metadata"]["labels"]
    assert template["spec"]["terminationGracePeriodSeconds"] == 600
    assert upgrade._has_prestop(template)


def test_coordinator_precheck_rejects_occupied_anti_affinity_nodes():
    kube = Mock()
    upgrade = CoordinatorUpgrade(kube, _config(), "motor:new")
    term = {
        "topologyKey": "kubernetes.io/hostname",
        "labelSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["coordinator"]}]},
    }
    template = {
        "metadata": {"labels": {"app": "coordinator"}},
        "spec": {"affinity": {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [term]}}},
    }
    upgrade.deployments = [{"spec": {"template": template}}]
    pod = {"metadata": template["metadata"], "spec": {"nodeName": "node-1"}}
    nodes = [{"metadata": {"name": "node-1"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]
    kube.json.return_value = {"items": nodes}
    with pytest.raises(RuntimeError, match="additional schedulable node"):
        upgrade._check_node_capacity({"coordinator": [pod]})
    nodes.append({**nodes[0], "metadata": {"name": "node-2"}})
    upgrade._check_node_capacity({"coordinator": [pod]})


def test_dual_coordinator_upgrade_and_rollback_reuse_two_nodes(monkeypatch):
    kube = Mock()
    config = _config()
    config[C.MOTOR_COORDINATOR_CONFIG] = {C.DUAL_ACTIVE_CONFIG: {C.ENABLE_DUAL_ACTIVE: True}}
    upgrade = CoordinatorUpgrade(kube, config, "motor:new")
    path = Path(__file__).resolve().parents[3] / "examples/deployer/yaml_template/coordinator_template.yaml"
    deployment = load_yaml(path, False)[0]
    deployment["metadata"]["resourceVersion"] = "9"
    template = deployment["spec"]["template"]
    service = {"spec": {"selector": template["metadata"]["labels"], "clusterIP": "10.0.0.1"}}
    ready = {"conditions": [{"type": "Ready", "status": "True"}]}
    nodes = [{"metadata": {"name": name}, "status": ready} for name in ("node-1", "node-2")]
    pods = [
        {
            "metadata": {**template["metadata"], "name": f"pod-{i}"},
            "spec": {**template["spec"], "nodeName": node["metadata"]["name"]},
            "status": ready,
        }
        for i, node in enumerate(nodes)
    ]
    kube.component_deployments.return_value = [deployment]
    kube.deployment_pods.return_value = pods[:1]
    resources = {"service": service, "nodes": {"items": nodes}, "deployment": deployment}
    kube.json.side_effect = lambda kind, *_: resources[kind]
    monkeypatch.setattr(upgrade, "_verify_native_rollout", Mock())

    with pytest.raises(RuntimeError, match="not stable"):
        upgrade.precheck()
    deployment["spec"]["replicas"] = 2
    kube.deployment_pods.return_value = pods
    nodes[0]["spec"] = {"unschedulable": True}
    with pytest.raises(RuntimeError, match="two schedulable nodes"):
        upgrade.precheck()
    nodes[0]["spec"] = {}
    assert upgrade.precheck()
    upgrade.run(Mock(), set())
    upgrade.rollback(Mock(), set())

    patches = [call.args[1] for call in kube.patch_json.call_args_list if call.args[0].startswith("deployment/")]
    assert len(patches) == 2
    for patch, image in zip(patches, ["motor:new", upgrade._container(template)["image"]]):
        changes = {op["path"]: op["value"] for op in patch}
        assert changes["/spec/strategy"]["rollingUpdate"] == {"maxSurge": 0, "maxUnavailable": 1}
        assert upgrade._container(changes["/spec/template"])["image"] == image


def test_coordinator_precheck_rejects_source_without_prestop(monkeypatch):
    kube = Mock()
    upgrade = CoordinatorUpgrade(kube, _config(), "motor:new")
    template = {
        "metadata": {"labels": {"app": "coordinator"}},
        "spec": {"containers": [{"name": "mindie-motor-coordinator", "image": "motor:old"}]},
    }
    deployment = {"metadata": {"name": "coordinator"}, "spec": {"template": template}}
    kube.component_deployments.return_value = [deployment]
    kube.json.return_value = {"spec": {"selector": {"app": "coordinator"}, "clusterIP": "10.0.0.1"}}
    pod = {
        **template,
        "metadata": {"name": "coordinator-0"},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }
    monkeypatch.setattr(upgrade, "_pods", Mock(return_value=[pod]))

    with pytest.raises(RuntimeError, match="requires the current Pods to have the preStop hook"):
        upgrade.precheck()

    kube.patch_json.assert_not_called()


def test_coordinator_handoff_verifies_target_before_retiring_source(monkeypatch):
    upgrade = CoordinatorUpgrade(Mock(), _config(), "motor:new")
    calls = Mock()
    monkeypatch.setattr(upgrade, "_label", calls.label)
    monkeypatch.setattr(upgrade, "_wait_endpoints", calls.endpoints)
    monkeypatch.setattr(upgrade, "_probe", calls.probe)
    monkeypatch.setattr(upgrade, "_wait", lambda check, _description: check())
    source = {"metadata": {"name": "old", "uid": "old"}}
    target = {
        "metadata": {"name": "new", "uid": "new"},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }

    upgrade._expose_target([target], target, [source])
    upgrade._retire_sources([source], [target])

    assert [call[0] for call in calls.mock_calls] == ["label", "endpoints", "probe", "label", "endpoints"]
    calls.endpoints.assert_any_call({"old", "new"})
    calls.endpoints.assert_called_with({"new"})


def test_infer_service_set_config_allows_controller_and_engine_upgrade():
    baseline = _config(mode=C.DEPLOY_MODE_INFER_SERVICE_SET)
    target = deepcopy(baseline)
    target[C.MOTOR_ENGINE_DECODE_CONFIG][C.IMAGE_NAME] = "motor:new"
    validate_rolling_upgrade_config(baseline, target)

    target[C.MOTOR_CONTROLLER_CONFIG] = {C.IMAGE_NAME: "motor:new"}
    validate_rolling_upgrade_config(baseline, target)

    target[C.MOTOR_COORDINATOR_CONFIG] = {C.IMAGE_NAME: "motor:new"}
    validate_rolling_upgrade_config(baseline, target)


def test_infer_service_set_discovers_engine_by_owner_name(monkeypatch):
    kube = InferServiceSetClient("test", {}, None)
    pod = {
        "metadata": {"name": "decode-0", "ownerReferences": [{"kind": "StatefulSet", "name": "decode"}]},
        "status": {"podIP": "10.0.0.1"},
        "spec": {"containers": [{"name": "service1-vllm", "image": "motor:old"}]},
    }
    resources = {
        ("pods",): {"items": [pod]},
        ("replicasets.apps",): {"items": []},
        ("statefulset.apps", "decode"): {
            "metadata": {"uid": "decode-uid"},
            "spec": {"template": {"spec": {"containers": [*pod["spec"]["containers"], {"name": "vllm"}]}}},
        },
    }
    monkeypatch.setattr(kube, "json", lambda *args: resources[args])
    monkeypatch.setattr(kube, "_workload_owners", lambda _: ({}, {"metadata": {"name": "service1-vllm"}}))
    monkeypatch.setattr(
        kube, "_managed_instance_set", lambda *_, **_kw: {"metadata": {"name": "decode-set", "uid": "set"}}
    )
    monkeypatch.setattr(kube, "_owned_pods", lambda _: [pod])

    workload = kube.discover_workload(_instance(1, C.ROLE_DECODE))

    assert (workload.container, workload.image) == ("service1-vllm", "motor:old")


@pytest.mark.parametrize("component", ["controller", "coordinator"])
def test_control_plane_deployment_discovered_without_app_label(monkeypatch, component):
    kube = InferServiceSetClient("test", {}, None)
    deployment = {
        "metadata": {"name": f"vllm-0-{component}-0", "uid": "deployment"},
        "spec": {"template": {"metadata": {"labels": {"app": f"mindie-motor-{component}"}}}},
    }
    resources = {("deployments.apps",): {"items": [deployment, {"metadata": {"uid": "other-service"}}]}}
    monkeypatch.setattr(kube, "json", lambda *args: resources[args])
    assert kube.component_deployments(component) == [deployment]


@pytest.mark.parametrize("tracks_instances", [True, False])
def test_controller_recovery_accepts_runtime_normalized_image(monkeypatch, tracks_instances):
    kube = Mock()
    kube.controller_workload.return_value = EngineWorkload("Deployment", "controller", "mindie-motor-controller", ())
    management = Mock()
    management.list_instances.return_value = [_instance(1, C.ROLE_PREFILL)]
    management.controller_tracks_instances.return_value = tracks_instances
    image = "motor:new"
    container = {"name": "mindie-motor-controller", "image": image}
    deployment = {
        "metadata": {"generation": 2},
        "spec": {"replicas": 1, "template": {"spec": {"containers": [container]}}},
        "status": {"observedGeneration": 2, "updatedReplicas": 1, "replicas": 1},
    }
    pod = {
        "metadata": {"name": "controller-new"},
        "spec": {"containers": [container]},
        "status": {
            "containerStatuses": [{**container, "image": "docker.io/library/motor:new", "state": {"running": {}}}]
        },
    }
    kube.json.side_effect = [deployment, {"items": [pod]}]
    monkeypatch.setattr("upgrade.controller.time.monotonic", Mock(side_effect=[0, 1, 7200]))
    monkeypatch.setattr("upgrade.controller.time.sleep", Mock())

    upgrade = ControllerUpgrade(kube, management, image)
    if tracks_instances:
        upgrade._wait_recovered("controller", image, {"motor-test-p1"})
    else:
        with pytest.raises(TimeoutError, match=r"/controller/check_instance has not confirmed all instance IDs: \[1\]"):
            upgrade._wait_recovered("controller", image, {"motor-test-p1"})

    management.controller_tracks_instances.assert_called_once_with({1})


def test_infer_service_set_waits_for_operator_before_triggering_rebuild(monkeypatch):
    kube = InferServiceSetClient("test", {}, None)
    workload = InferEngineWorkload(
        "StatefulSet",
        "decode",
        "engine",
        ("decode-1", "decode-0"),
        role="decode",
        instance_set="d-set",
        instance_set_uid="d-uid",
    )

    def spec(image):
        return {
            "template": {
                "spec": {"containers": [{"name": "sidecar", "image": "sidecar"}, {"name": "engine", "image": image}]}
            }
        }

    current = {
        "metadata": {"name": "service1-vllm", "resourceVersion": "2"},
        "spec": {"template": {"roles": [{"name": "prefill"}, {"name": "decode", "spec": spec("motor:old")}]}},
    }
    stateful_set = {
        "metadata": {
            "uid": "old-sts",
            "ownerReferences": [{"kind": "InstanceSet", "uid": "d-uid"}],
        }
    }
    calls = Mock()
    calls.instance_set.side_effect = [{"spec": {"spec": spec("motor:old")}}, {"spec": {"spec": spec("motor:new")}}]
    monkeypatch.setattr(kube, "_current_set", lambda: current)
    monkeypatch.setattr(kube, "_stateful_set", lambda _: stateful_set)
    monkeypatch.setattr(kube, "_instance_set", calls.instance_set)
    monkeypatch.setattr(kube, "patch_json", calls.patch)
    monkeypatch.setattr(kube, "_run", calls.run)
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _: None)
    monkeypatch.setattr(
        kube,
        "_owned_pods",
        lambda _: [
            {"metadata": {"name": "decode-1", "uid": "second"}},
            {"metadata": {"name": "decode-0", "uid": "first"}},
        ],
    )

    kube.start_replace(workload, "motor:new")

    assert [call[0] for call in calls.mock_calls] == ["patch", "instance_set", "instance_set", "run"]
    assert calls.patch.call_args.args[1][-1] == {
        "op": "replace",
        "path": "/spec/template/roles/1/spec/template/spec/containers/1/image",
        "value": "motor:new",
    }
    assert calls.run.call_args.args[:3] == ("delete", "--raw", "/api/v1/namespaces/test/pods/decode-0")
    assert json.loads(calls.run.call_args.kwargs["stdin"])["preconditions"] == {"uid": "first"}


def test_infer_service_set_pod_requires_target_image_and_ready():
    kube = InferServiceSetClient("test", {}, None)
    status = {"name": "engine", "ready": True, "imageID": "docker-pullable://motor@sha256:other"}
    pod = {
        "metadata": {},
        "spec": {"nodeName": "node", "containers": [{"name": "engine", "image": "motor:new"}]},
        "status": {"containerStatuses": [status]},
    }

    assert not kube.pod_matches_image(pod, "engine", "motor:old")
    status["ready"] = False
    assert not kube.pod_matches_image(pod, "engine", "motor:new")
    status["ready"] = True
    assert kube.pod_matches_image(pod, "engine", "motor:new")


def test_infer_service_set_requires_new_statefulset_uid(monkeypatch):
    kube = InferServiceSetClient("test", {}, None)
    workload = InferEngineWorkload(
        "StatefulSet",
        "decode",
        "engine",
        ("decode-0",),
        role="decode",
        instance_set="d-set",
        instance_set_uid="d-uid",
    )
    kube._replacements["decode"] = ("motor:new", "old")
    spec = {"template": {"spec": {"containers": [{"name": "engine", "image": "motor:new"}]}}}
    old = {
        "metadata": {"uid": "old", "ownerReferences": [{"kind": "InstanceSet", "uid": "d-uid"}]},
        "spec": spec,
        "status": {"readyReplicas": 1, "updatedReplicas": 1},
    }
    new = deepcopy(old)
    new["metadata"]["uid"] = "new"
    monkeypatch.setattr(kube, "_stateful_set", Mock(side_effect=[old, new]))
    owned_pods = Mock(return_value=[{}])
    monkeypatch.setattr(kube, "_owned_pods", owned_pods)
    monkeypatch.setattr(kube, "pod_matches_image", Mock(return_value=True))
    monkeypatch.setattr(kube, "_role_image", Mock(return_value=("", "motor:new")))
    monkeypatch.setattr(kube, "_current_set", Mock())
    monkeypatch.setattr(kube, "_instance_set", Mock(return_value={"spec": {"spec": spec}}))
    monkeypatch.setattr("upgrade.engine.time.sleep", lambda _: None)

    kube.wait_replaced(workload, 10)

    owned_pods.assert_called_once_with("new")


@pytest.mark.parametrize("image", ["motor:new", "motor:old"])
def test_infer_service_set_recreates_controller_after_cr_sync(monkeypatch, image):
    kube = InferServiceSetClient("test", {}, None)
    workload = InferEngineWorkload(
        "Deployment",
        "controller",
        "mindie-motor-controller",
        ("controller-0",),
        role="controller",
        instance_set="controller-set",
        instance_set_uid="controller-uid",
    )
    deployment = {
        "metadata": {
            "name": "controller",
            "ownerReferences": [{"kind": "InstanceSet", "uid": "controller-uid"}],
        }
    }
    calls = Mock()
    monkeypatch.setattr(kube, "json", Mock(return_value=deployment))
    monkeypatch.setattr(kube, "_sync_role_image", calls.sync)
    monkeypatch.setattr(kube, "_run", calls.run)

    kube.start_replace(workload, image)

    assert [call[0] for call in calls.mock_calls] == ["sync", "run", "run"]
    calls.sync.assert_called_once_with(workload, image)
    assert json.loads(calls.run.call_args_list[0].args[-1])["spec"]["strategy"]["type"] == "Recreate"
    assert calls.run.call_args.args == (
        "set",
        "image",
        "deployment.apps/controller",
        f"mindie-motor-controller={image}",
    )


def test_infer_service_set_workload_image_reads_cr_role_image(monkeypatch):
    kube = InferServiceSetClient("test", {}, None)
    workload = InferEngineWorkload(
        "StatefulSet",
        "decode",
        "engine",
        ("decode-0",),
        image="motor:old",
        job_name="motor-test-d1",
        role="decode",
        instance_set="d-set",
        instance_set_uid="d-uid",
    )
    current = {
        "spec": {
            "template": {
                "roles": [
                    {
                        "name": "decode",
                        "spec": {"template": {"spec": {"containers": [{"name": "engine", "image": "motor:old"}]}}},
                    }
                ]
            }
        }
    }
    monkeypatch.setattr(kube, "_current_set", lambda: current)
    monkeypatch.setattr(kube, "json", Mock(side_effect=AssertionError("must not read Deployment")))

    assert kube.workload_image(workload) == "motor:old"


def test_infer_service_set_rollback_skips_replace_when_cr_image_unchanged():
    instance = _instance(1, C.ROLE_DECODE, pool="paused", status="paused")
    job_name = instance["job_name"]
    workload = InferEngineWorkload(
        "StatefulSet",
        "decode",
        "engine",
        ("decode-0",),
        image="motor:old",
        job_name=job_name,
        role=C.ROLE_DECODE,
        instance_set="d-set",
        instance_set_uid="d-uid",
    )
    kube = Mock()
    kube.workload_image.return_value = "motor:old"
    kube.start_replace.side_effect = AssertionError("unchanged StatefulSet image must not be replaced")
    kube.pod_uids.return_value = {"decode-old"}
    management = Mock()
    management.list_instances.side_effect = lambda: [instance]
    management.resume.side_effect = lambda _iid: instance.update(pool="available", status="active")
    engine = EngineUpgrade(kube, management, _config(), 1, lambda *_args: None, lambda: None)

    engine._rollback_role([instance], {job_name: workload}, {1}, {job_name}, {})

    management.resume.assert_called_once_with(1)
    kube.start_replace.assert_not_called()
