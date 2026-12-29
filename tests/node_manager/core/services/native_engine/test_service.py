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
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

import pytest

from motor.common.resources.dispatch import DispatchProfile
from motor.common.resources.endpoint import Endpoint
from motor.common.resources.instance import PDRole
from motor.config.endpoint import DeployConfig
from motor.config.node_manager import VLLMStartupAccelerationConfig
from motor.node_manager.core.services.native_engine.health_check.vllm import health_check as vllm_health_check
from motor.node_manager.core.services.native_engine import service as service_module
from motor.node_manager.core.services.native_engine.models import CommandSpec, LaunchSpec, ProbeSpec, RuntimeState
from motor.node_manager.core.services.native_engine.service import NativeEngineService
from motor.node_manager.core.services.native_engine.health_check.vllm.check_generation_methods.virtual_inference import (
    VirtualInferenceSpec,
)


def _fake_deploy_config(
    *,
    enable_virtual_inference: bool = True,
    use_native_health_generate: bool = False,
    npu_usage_threshold: int = 3,
    max_failure_count: int = 6,
    infer_tls=None,
    virtual_inference_timeout: float = 5.0,
    virtual_inference_warmup_timeout: float = 300.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        model_config=SimpleNamespace(model_name="test-model"),
        engine_config=SimpleNamespace(configs={}),
        dispatch_profile=None,
        infer_tls_config=infer_tls,
        health_check_config=SimpleNamespace(
            enable_virtual_inference=enable_virtual_inference,
            use_native_health_generate=use_native_health_generate,
            health_generate_grace_seconds=90.0,
            npu_usage_threshold=npu_usage_threshold,
            max_failure_count=max_failure_count,
            virtual_inference_timeout=virtual_inference_timeout,
            virtual_inference_warmup_timeout=virtual_inference_warmup_timeout,
        ),
    )


def _make_endpoint(endpoint_id: int, *, headless: bool = False) -> Endpoint:
    return Endpoint(id=endpoint_id, ip="127.0.0.1", business_port="8000", headless=headless)


def _make_launch_spec(deploy_config=None, env=None) -> LaunchSpec:
    return LaunchSpec(
        command=CommandSpec(argv=("vllm", "serve"), env=env or {}),
        probe=ProbeSpec(timeout_seconds=1, startup_timeout_seconds=10),
        deploy_config=deploy_config,
    )


def _native_engine_service(
    snapshot_metadata: str | None = None,
    engine_type: str = "sglang",
    startup_acceleration_config: VLLMStartupAccelerationConfig | None = None,
) -> NativeEngineService:
    service = NativeEngineService(
        engine_type=engine_type,
        config_path="/tmp/config.json",
        device_num=1,
        parallel_config=SimpleNamespace(local_world_size=1, dp_size=1),
        enable_multi_endpoints=False,
        snapshot_metadata=snapshot_metadata,
        startup_acceleration_config=startup_acceleration_config,
    )
    # Keep backend selection and health check lifecycle real, mock only process I/O.
    service.backend = mock.Mock(wraps=service.backend)
    service.backend.prepare = mock.Mock()
    service.supervisor.start = mock.Mock()
    service.supervisor.state = mock.Mock()
    service.supervisor.stop = mock.Mock()
    service.supervisor.dead_pids = mock.Mock()
    service.supervisor.probe_spec = mock.Mock()
    service.supervisor.stop_all = mock.Mock(wraps=service.supervisor.stop_all)
    return service


def _make_spec(**overrides) -> VirtualInferenceSpec:
    values = {
        "instance_id": 1,
        "endpoint_id": 0,
        "host": "127.0.0.1",
        "port": 8000,
        "role": PDRole.ROLE_U,
        "engine_type": "vllm",
        "model_name": "test-model",
        "dispatch_profile": DispatchProfile.UNKNOWN,
        "tls_config": None,
        "enabled": True,
        "npu_usage_threshold": 3,
        "max_failure_count": 6,
    }
    values.update(overrides)
    return VirtualInferenceSpec(**values)


def _install_monitor(service, worker, spec=None):
    """Install a mock monitor worker, attaching its spec, and return the worker."""
    worker.spec = spec or _make_spec()
    service.supervisor.health_check._generation_check_specs[worker.spec.endpoint_id] = worker.spec
    service.supervisor.health_check._virtual_inference_worker = worker
    return worker


def _arrange_successful_pull(service, *, deploy_config=None, env=None, endpoints=None):
    """Wire prepare/start and pull once; returns the resulting monitor (may be None)."""
    service.backend.prepare.return_value = _make_launch_spec(deploy_config or _fake_deploy_config(), env=env)
    service.supervisor.start.return_value = True
    service.pull(PDRole.ROLE_U, endpoints or [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")
    checks = service.supervisor.health_check
    if not isinstance(checks, vllm_health_check.VllmHealthCheck):
        return None
    if isinstance(checks._generation_check_specs.get(0), vllm_health_check.NativeGenerationSpec):
        return checks._native_monitors.get(0)
    return checks._virtual_inference_worker


def _log_level_warning_emitted(mock_warning) -> bool:
    return any(
        "ASCEND_GLOBAL_LOG_LEVEL" in str(call.args[0]) if call.args else False for call in mock_warning.call_args_list
    )


@pytest.mark.parametrize(
    "engine_type,local_endpoints,devices_per_endpoint", [("vllm", 1, 2), ("vllm", 2, 1), ("sglang", 2, 2)]
)
def test_engine_log_identity_isolated_per_endpoint_without_changing_shared_paths(
    monkeypatch, local_endpoints, devices_per_endpoint, engine_type
):
    engine_root = "/logs/unit/prefill-0/" + engine_type
    monkeypatch.setenv("SERVICE_ENGINE_LOG_PATH", engine_root)
    inherited = {
        "XDG_CONFIG_HOME": "/config/native",
        "XDG_CACHE_HOME": "/cache/native",
        "ASCEND_WORK_PATH": "/work/native",
        "MOTOR_LOG_PATH": "/motor/native",
        "TRITON_HOME": "/triton",
    }
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)
    service = _native_engine_service(engine_type=engine_type)
    service.enable_multi_endpoints = True
    service.parallel_config.dp_size = 2
    service.parallel_config.local_world_size = devices_per_endpoint
    # Spare devices do not create an additional endpoint.
    service.device_num = local_endpoints * devices_per_endpoint + devices_per_endpoint - 1
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True
    for endpoint_id in list(range(local_endpoints)) * 2:
        # A subset retry keeps its endpoint identity and never appends twice.
        service.pull(PDRole.ROLE_P, [_make_endpoint(endpoint_id)], instance_id=1, master_dp_ip="127.0.0.1")
        environment = service.backend.prepare.call_args.args[0].environment
        expected = engine_root + (f"/endpoint-{endpoint_id}" if local_endpoints > 1 else "")
        assert environment["SERVICE_ENGINE_LOG_PATH"] == expected
        assert {name: environment[name] for name in inherited} == inherited
    assert os.environ["SERVICE_ENGINE_LOG_PATH"] == engine_root


@pytest.mark.parametrize(("enable_multi_endpoints", "dp_size"), [(False, 2), (True, 1)])
def test_single_endpoint_configuration_needs_no_endpoint_log_subdirectory(monkeypatch, enable_multi_endpoints, dp_size):
    engine_root = "/logs/unit/prefill-0/vllm"
    monkeypatch.setenv("SERVICE_ENGINE_LOG_PATH", engine_root)
    service = _native_engine_service(engine_type="vllm")
    service.enable_multi_endpoints = enable_multi_endpoints
    service.parallel_config.dp_size = dp_size
    service.device_num = 4

    _arrange_successful_pull(service, deploy_config=_fake_deploy_config(enable_virtual_inference=False))

    environment = service.backend.prepare.call_args.args[0].environment
    assert environment["SERVICE_ENGINE_LOG_PATH"] == engine_root


@pytest.mark.parametrize("engine_root", [None, ""])
def test_multi_endpoint_without_engine_log_path_launches_all_endpoints(monkeypatch, engine_root):
    if engine_root is None:
        monkeypatch.delenv("SERVICE_ENGINE_LOG_PATH", raising=False)
    else:
        monkeypatch.setenv("SERVICE_ENGINE_LOG_PATH", engine_root)
    service = _native_engine_service(engine_type="vllm")
    service.enable_multi_endpoints = True
    service.parallel_config.dp_size = 2
    service.device_num = 2

    _arrange_successful_pull(
        service,
        deploy_config=_fake_deploy_config(enable_virtual_inference=False),
        endpoints=[_make_endpoint(0), _make_endpoint(1)],
    )

    assert service.backend.prepare.call_count == 2
    assert service.supervisor.start.call_count == 2
    for call in service.backend.prepare.call_args_list:
        assert call.args[0].environment.get("SERVICE_ENGINE_LOG_PATH") == engine_root
    assert os.environ.get("SERVICE_ENGINE_LOG_PATH") == engine_root


def test_pull_preserves_moe_distribute_v3_when_dp_scale_up_is_enabled():
    service = _native_engine_service(engine_type="vllm")
    service.enable_dp_scale_up = True
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True

    with patch.dict("os.environ", {}, clear=False):
        os.environ["VLLM_ASCEND_ENABLE_MOE_DISTRIBUTE_V3"] = "0"
        service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    environment = service.backend.prepare.call_args.args[0].environment
    assert environment["VLLM_ASCEND_ENABLE_MOE_DISTRIBUTE_V3"] == "0"


def test_pull_leaves_moe_distribute_v3_unset_when_dp_scale_up_is_disabled():
    service = _native_engine_service(engine_type="vllm")
    service.enable_dp_scale_up = False
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True

    with patch.dict("os.environ", {}, clear=False):
        os.environ.pop("VLLM_ASCEND_ENABLE_MOE_DISTRIBUTE_V3", None)
        service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    environment = service.backend.prepare.call_args.args[0].environment
    assert "VLLM_ASCEND_ENABLE_MOE_DISTRIBUTE_V3" not in environment


def test_pull_forwards_snapshot_metadata_to_launch_context():
    service = _native_engine_service("/snapshot/metadata.json")
    service.backend.prepare.return_value = LaunchSpec(
        command=CommandSpec(argv=("vllm", "serve"), env={}),
        probe=ProbeSpec(snapshot=True, timeout_seconds=1, startup_timeout_seconds=10),
    )
    service.supervisor.start.return_value = True
    endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")

    service.pull(PDRole.ROLE_U, [endpoint], instance_id=1, master_dp_ip="127.0.0.1")

    context = service.backend.prepare.call_args.args[0]
    assert context.snapshot_metadata == "/snapshot/metadata.json"


@pytest.mark.parametrize("native, restored_rank", [(False, 0), (True, 0), (True, 4)])
def test_restore_retargets_generation_before_first_heartbeat(native, restored_rank):
    service = _native_engine_service("/snapshot/metadata.json", engine_type="vllm")
    old = _arrange_successful_pull(service, deploy_config=_fake_deploy_config(use_native_health_generate=native))
    endpoint = Endpoint(id=restored_rank, ip="10.0.0.2", business_port="9000")
    service.supervisor.state.return_value = RuntimeState.READY
    with (
        patch.object(service.supervisor, "rebind_endpoint_ids", return_value={0: restored_rank}),
        patch.object(old, "stop") as stop,
        patch.object(type(old), "start") as start,
        patch.object(type(old), "is_abnormal", return_value=True),
    ):
        service.rebind_endpoints_after_restore([endpoint], 2)
        stop.assert_called_once()
        assert service.runtime_state(_make_endpoint(0), 1) == RuntimeState.READY
        start.assert_not_called()
        assert service.runtime_state(endpoint, 2) == RuntimeState.UNHEALTHY
        start.assert_called_once()


def test_pull_applies_vllm_startup_acceleration_and_runs_preflights_once():
    startup_config = VLLMStartupAccelerationConfig(
        enable_startup_plan=True,
        enable_graph_reuse=True,
        cache_root="/mnt/vllm-cache",
    )
    service = _native_engine_service(engine_type="vllm", startup_acceleration_config=startup_config)
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True

    with (
        patch.object(service_module, "inspect_startup_plan_profiles") as inspect_profiles,
        patch.object(service_module, "inspect_graph_reuse_cache_root") as inspect_graph_cache,
    ):
        service.pull(
            PDRole.ROLE_U,
            [_make_endpoint(0)],
            instance_id=1,
            master_dp_ip="127.0.0.1",
        )

    context = service.backend.prepare.call_args.args[0]
    assert context.environment["VLLM_CACHE_ROOT"] == "/mnt/vllm-cache"
    assert context.environment["VLLM_ENABLE_STARTUP_PLAN"] == "1"
    assert context.environment["VLLM_DISABLE_COMPILE_CACHE"] == "0"
    assert context.engine_config_overrides["enforce_eager"] is False
    assert context.engine_config_overrides["compilation_config"]["cudagraph_mode"] == "FULL"
    assert context.engine_config_overrides["additional_config"]["ascend_compilation_config"] == {
        "enable_npugraph_ex": True
    }
    inspect_profiles.assert_called_once_with("/mnt/vllm-cache")
    inspect_graph_cache.assert_called_once_with("/mnt/vllm-cache")


def test_pull_preserves_vllm_configuration_when_startup_acceleration_is_disabled():
    service = _native_engine_service(engine_type="vllm")
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True
    inherited = {
        "VLLM_CACHE_ROOT": "/engine/cache",
        "VLLM_ENABLE_STARTUP_PLAN": "engine-value",
        "VLLM_DISABLE_COMPILE_CACHE": "engine-value",
    }

    with (
        patch.dict(service_module.os.environ, inherited, clear=True),
        patch.object(service_module, "inspect_startup_plan_profiles") as inspect_profiles,
        patch.object(service_module, "inspect_graph_reuse_cache_root") as inspect_graph_cache,
    ):
        service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    context = service.backend.prepare.call_args.args[0]
    assert {name: context.environment[name] for name in inherited} == inherited
    assert context.engine_config_overrides == {}
    inspect_profiles.assert_not_called()
    inspect_graph_cache.assert_not_called()


def test_kv_event_port_overrides_use_normalized_engine_config_key():
    service = _native_engine_service(engine_type="vllm")
    service.kv_events_port = 15557
    service.kv_replay_port = 15565

    assert service._kv_event_config_overrides() == {
        "kv_events_config": {
            "endpoint": "tcp://*:15557",
            "replay_endpoint": "tcp://*:15565",
        }
    }


def test_health_check_returns_dead_pids():
    service = _native_engine_service()
    service.supervisor.dead_pids.return_value = [(101, 0)]

    assert service.health_check() == [(101, 0)]


def test_health_check_empty_when_no_deaths():
    service = _native_engine_service()
    service.supervisor.dead_pids.return_value = []

    assert service.health_check() == []


def test_wait_ready_returns_true_when_all_endpoints_are_ready():
    service = _native_engine_service()
    endpoints = [_make_endpoint(0), _make_endpoint(1)]
    service.supervisor.state.return_value = RuntimeState.READY

    assert service.wait_ready(endpoints, timeout=1) is True


@pytest.mark.parametrize("include_http", [False, True])
def test_wait_ready_excludes_headless_without_mutating_endpoints(include_http):
    service = _native_engine_service()
    headless = _make_endpoint(0, headless=True)
    http = _make_endpoint(1)
    endpoints = [headless, http] if include_http else [headless]
    original = list(endpoints)
    service.supervisor.probe_spec.return_value = SimpleNamespace(startup_timeout_seconds=1)
    service.supervisor.state.return_value = RuntimeState.READY

    assert service.wait_ready(endpoints) is True
    assert endpoints == original
    assert endpoints[0].headless is True
    if include_http:
        service.supervisor.probe_spec.assert_called_once_with(http.id)
        service.supervisor.state.assert_called_once_with(http.id, http.ip, int(http.business_port))
    else:
        service.supervisor.probe_spec.assert_not_called()
        service.supervisor.state.assert_not_called()


@pytest.mark.parametrize("state", list(RuntimeState))
def test_wait_ready_requires_ready_for_http_endpoint(state):
    service = _native_engine_service()
    service.supervisor.state.return_value = state
    with (
        patch.object(service_module.time, "monotonic", side_effect=[0.0, 0.1, 2.0]),
        patch.object(service_module.time, "sleep"),
    ):
        assert service.wait_ready([_make_endpoint(0)], timeout=1) is (state == RuntimeState.READY)


def test_wait_ready_returns_false_on_timeout():
    service = _native_engine_service()
    service.supervisor.state.return_value = RuntimeState.STARTING

    with patch.object(service_module.time, "monotonic", side_effect=[0.0, 2.0]):
        assert service.wait_ready([_make_endpoint(0)], timeout=1) is False


def test_pull_registers_single_virtual_worker_when_enabled():
    service = _native_engine_service(engine_type="vllm")
    deploy_config = _fake_deploy_config(virtual_inference_warmup_timeout=600.0)
    service.backend.prepare.return_value = _make_launch_spec(deploy_config)
    service.supervisor.start.return_value = True
    service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    assert service.supervisor.health_check._virtual_inference_worker is not None
    worker = service.supervisor.health_check._virtual_inference_worker
    assert worker.spec.enabled is True
    assert worker.spec.model_name == "test-model"
    assert worker.spec.warmup_timeout_seconds == 600.0
    assert worker.spec.npu_usage_threshold == 3
    assert worker.spec.max_failure_count == 6
    assert worker.spec.instance_id == 1
    assert worker.spec.endpoint_id == 0


def test_commit_scale_down_moves_legacy_monitor_to_new_dp_master():
    service = _native_engine_service(engine_type="vllm")
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config())
    service.supervisor.start.return_value = True
    service.pull(
        PDRole.ROLE_U,
        [_make_endpoint(0), _make_endpoint(1)],
        instance_id=1,
        master_dp_ip="127.0.0.1",
    )
    first_worker = service.supervisor.health_check._virtual_inference_worker

    with patch.object(first_worker, "stop") as stop_first:
        service.commit_scale_down([0], 1)

    assert service.supervisor.health_check._virtual_inference_worker is not None
    assert service.supervisor.health_check._virtual_inference_worker.spec.endpoint_id == 1
    stop_first.assert_called_once()


def test_promote_remote_dp_master_clears_local_monitor():
    service = _native_engine_service(engine_type="vllm")
    first_worker = _arrange_successful_pull(service)

    with patch.object(first_worker, "stop") as stop_first:
        service.commit_scale_down([], 2)

    assert service.supervisor.health_check._virtual_inference_worker is None
    stop_first.assert_called_once()


@pytest.mark.parametrize(
    "endpoint_ids, config_kwargs, expect_monitor",
    [
        # config off → no monitor
        ([0], {"enable_virtual_inference": False}, False),
        ([0], {"enable_virtual_inference": False, "use_native_health_generate": True}, False),
        # non-dp0：only endpoint 0 (dp0) is eligible among [0, 1]
        ([0, 1], {}, True),
        # invalid threshold → no monitor
        ([0], {"npu_usage_threshold": 101}, False),
    ],
    ids=["config_off", "master_off_with_native", "non_dp0", "invalid_threshold"],
)
def test_pull_generation_gates(endpoint_ids, config_kwargs, expect_monitor):
    service = _native_engine_service(engine_type="vllm")
    monitor = _arrange_successful_pull(
        service, deploy_config=_fake_deploy_config(**config_kwargs), endpoints=[_make_endpoint(i) for i in endpoint_ids]
    )
    assert (monitor is not None) is expect_monitor


def test_vllm_non_error_log_level_skips_monitor_but_keeps_engine():
    """Eligible vLLM + final env != 3: no monitor, warning, engine kept."""
    service = _native_engine_service(engine_type="vllm")
    with patch.object(vllm_health_check.logger, "warning") as mock_warning:
        monitor = _arrange_successful_pull(service, env={"ASCEND_GLOBAL_LOG_LEVEL": "1", "KEEP": "1"})

    assert monitor is None
    service.supervisor.start.assert_called_once()
    assert _log_level_warning_emitted(mock_warning)


def test_pull_no_eligible_target_clears_previous_monitor():
    service = _native_engine_service(engine_type="vllm")
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config())
    service.supervisor.start.return_value = True
    service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")
    first_worker = service.supervisor.health_check._virtual_inference_worker

    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    with patch.object(first_worker, "stop") as mock_stop:
        service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    assert service.supervisor.health_check._virtual_inference_worker is None
    mock_stop.assert_called_once()


def test_pull_worker_build_failure_keeps_engine_and_clears_monitor():
    """Worker build failure must keep the engine but clear any stale monitor."""
    service = _native_engine_service(engine_type="vllm")
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config())
    service.supervisor.start.return_value = True
    service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")
    first_worker = service.supervisor.health_check._virtual_inference_worker

    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(virtual_inference_timeout=12.5))
    with (
        patch.object(
            vllm_health_check,
            "VirtualInferenceWorker",
            side_effect=RuntimeError("worker build failed"),
        ),
        patch.object(first_worker, "stop") as mock_stop,
    ):
        service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    assert service.supervisor.health_check._virtual_inference_worker is None
    mock_stop.assert_called_once()
    service.supervisor.stop.assert_not_called()


def test_runtime_state_merges_virtual_abnormal_to_unhealthy():
    service = _native_engine_service(engine_type="vllm")
    service.supervisor.state.return_value = RuntimeState.READY
    worker = mock.MagicMock()
    worker.is_abnormal.return_value = True
    _install_monitor(service, worker)

    assert service.runtime_state(_make_endpoint(0), instance_id=1) == RuntimeState.UNHEALTHY


def test_stop_stops_worker_and_supervisor():
    service = _native_engine_service(engine_type="vllm")
    worker = mock.MagicMock()
    _install_monitor(service, worker)

    service.stop()

    worker.stop.assert_called_once()
    service.supervisor.stop_all.assert_called_once()
    assert service.supervisor.health_check._virtual_inference_worker is None


def test_stop_waits_for_inflight_pull_and_monitor_stays_cleared():
    """stop() is serialized with pull() via _pull_lock: after stop() returns, no
    in-flight pull can install a monitor afterwards.
    """
    service = _native_engine_service(engine_type="vllm")
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config())
    service.supervisor.start.return_value = True

    build_started = threading.Event()
    release_build = threading.Event()
    stop_started = threading.Event()
    stop_done = threading.Event()
    real_worker_cls = vllm_health_check.VirtualInferenceWorker

    def blocking_build(spec):
        build_started.set()
        release_build.wait(timeout=5)
        return real_worker_cls(spec)

    with patch.object(vllm_health_check, "VirtualInferenceWorker", side_effect=blocking_build):
        pull_thread = threading.Thread(
            target=service.pull,
            args=(PDRole.ROLE_U, [_make_endpoint(0)], 1, "127.0.0.1"),
        )
        pull_thread.start()
        assert build_started.wait(timeout=5)

        def stop_and_mark():
            stop_started.set()
            service.stop()
            stop_done.set()

        stop_thread = threading.Thread(target=stop_and_mark)
        stop_thread.start()
        assert stop_started.wait(timeout=5)
        # While the pull is still blocked in the worker build (release_build not
        # set), stop() must not have returned — it is waiting on _pull_lock.
        assert not stop_done.wait(timeout=0.3)

        release_build.set()
        pull_thread.join(timeout=5)
        stop_thread.join(timeout=5)

    assert not pull_thread.is_alive()
    assert not stop_thread.is_alive()
    assert stop_done.is_set()
    # stop() must have waited for the in-flight pull and cleared its monitor;
    # otherwise the pull would install the monitor after stop() returned.
    assert service.supervisor.health_check._virtual_inference_worker is None


@pytest.mark.parametrize(
    "device_env,expected",
    [
        ({"MOTOR_START_DEVICES": "11,8,10,9"}, ["11,8", "10,9"]),
        ({"ASCEND_ALLOCATED_DEVICES": "Ascend910-8,Ascend910-9,Ascend910-10,Ascend910-11"}, ["8,9", "10,11"]),
        ({}, ["0,1", "2,3"]),
    ],
)
def test_pull_preserves_explicit_device_order_and_plugin_allocation(device_env, expected):
    """Explicit --devices order and privileged-pod allocation both survive per-DP slicing."""
    service = _native_engine_service(engine_type="vllm")
    service.enable_multi_endpoints = True
    service.device_num = 4
    service.parallel_config.local_world_size = 2
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True
    with (
        patch.dict(os.environ, device_env, clear=True),
        patch("motor.node_manager.core.services.native_engine.ascend_device_ids.glob.glob", return_value=[]),
    ):
        service.pull(PDRole.ROLE_U, [_make_endpoint(0), _make_endpoint(1)], instance_id=1, master_dp_ip="127.0.0.1")
    environments = [call.args[0].environment for call in service.backend.prepare.call_args_list]
    assert [env["ASCEND_RT_VISIBLE_DEVICES"] for env in environments] == expected


def test_pull_restricted_noncontiguous_mount_keeps_engine_on_runtime_indices():
    """A pass-through restricted pod (non-contiguous mounts, < full host) must not
    slice physical ids into ``ASCEND_RT_VISIBLE_DEVICES``.

    Issue scenario: the device plugin allocates physical cards ``2,3,4,5`` and the
    non-privileged Pod mounts only ``/dev/davinci2..5``. Container CANN indexes
    runtime devices ``[0, 4)``, so writing physical ``4,5`` for the second endpoint
    aborts the engine with ``EE2002 ... Expected value: [0, 4)`` (aclInit 107001).
    Physical ownership stays with Controller registration; the engine must get the
    runtime indices ``0,1`` and ``2,3``.
    """
    service = _native_engine_service(engine_type="vllm")
    service.enable_multi_endpoints = True
    service.device_num = 4
    service.parallel_config.local_world_size = 2
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True
    device_env = {"ASCEND_ALLOCATED_DEVICES": "Ascend910-2,Ascend910-3,Ascend910-4,Ascend910-5"}
    mounted = [f"/dev/davinci{i}" for i in (2, 3, 4, 5)]
    with (
        patch.dict(os.environ, device_env, clear=True),
        patch("motor.node_manager.core.services.native_engine.ascend_device_ids.glob.glob", return_value=mounted),
    ):
        service.pull(PDRole.ROLE_U, [_make_endpoint(0), _make_endpoint(1)], instance_id=1, master_dp_ip="127.0.0.1")
    environments = [call.args[0].environment for call in service.backend.prepare.call_args_list]
    assert [env["ASCEND_RT_VISIBLE_DEVICES"] for env in environments] == ["0,1", "2,3"]
    # No physical ASCEND_VISIBLE_DEVICES override for a restricted device view.
    assert all("ASCEND_VISIBLE_DEVICES" not in env for env in environments)


@pytest.mark.parametrize(
    ("mounted", "selection", "offset", "expected_physical", "expected_logical"),
    [
        ("4,7,8,11", None, None, ["4,7", "8,11"], ["0,1", "2,3"]),
        ("4,7,8,11,12", None, None, ["4,7", "8,11"], ["0,1", "2,3"]),
        ("4,7,8,11,12", "11,8,7,4,12", None, ["8,11", "4,7"], ["2,3", "0,1"]),
        ("2,4,6,7", None, 2, ["6,7"], ["2,3"]),
    ],
)
def test_pull_a5_docker_uses_logical_indices_and_retains_physical_ownership(
    mounted, selection, offset, expected_physical, expected_logical
):
    service = _native_engine_service(engine_type="vllm")
    service.enable_multi_endpoints = True
    service.device_num = 4 if offset is None else 2
    service.parallel_config.local_world_size = 2
    endpoints = [_make_endpoint(0), _make_endpoint(1)] if offset is None else [_make_endpoint(0)]
    if offset is not None:
        service.single_container_flag = True
        service.device_offset = offset
    device_env = {"MOTOR_A5_DOCKER_PHYSICAL_IDS": mounted}
    if selection:
        device_env["MOTOR_START_DEVICES"] = selection
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True
    with patch.dict(os.environ, device_env, clear=True):
        service.pull(PDRole.ROLE_U, endpoints, instance_id=1, master_dp_ip="127.0.0.1")
    environments = [call.args[0].environment for call in service.backend.prepare.call_args_list]
    assert [env["ASCEND_VISIBLE_DEVICES"] for env in environments] == expected_physical
    assert [env["ASCEND_RT_VISIBLE_DEVICES"] for env in environments] == expected_logical


@pytest.mark.parametrize(
    ("offset", "physical_ids", "runtime_ids"),
    [(None, "2,4", "0,1"), (2, "6,7", "2,3")],
)
def test_pull_single_endpoint_a5_docker_limits_visible_devices_to_role(monkeypatch, offset, physical_ids, runtime_ids):
    service = _native_engine_service(engine_type="vllm")
    service.device_num = 2
    service.single_container_flag = True
    service.device_offset = offset
    monkeypatch.setenv("MOTOR_A5_DOCKER_PHYSICAL_IDS", "2,4,6,7")
    monkeypatch.delenv("MOTOR_START_DEVICES", raising=False)
    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))

    service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    environment = service.backend.prepare.call_args.args[0].environment
    assert environment["ASCEND_VISIBLE_DEVICES"] == physical_ids
    assert environment["ASCEND_RT_VISIBLE_DEVICES"] == runtime_ids


def test_pull_a5_docker_fails_before_launch_when_role_exceeds_mounted_cards(monkeypatch):
    service = _native_engine_service(engine_type="vllm")
    service.device_num = 2
    service.single_container_flag = True
    service.device_offset = 3
    monkeypatch.setenv("MOTOR_A5_DOCKER_PHYSICAL_IDS", "2,4,6,7")
    monkeypatch.delenv("MOTOR_START_DEVICES", raising=False)

    with pytest.raises(RuntimeError, match="A5 Docker needs 2 distinct mounted cards"):
        service.pull(PDRole.ROLE_U, [_make_endpoint(0)], instance_id=1, master_dp_ip="127.0.0.1")

    service.supervisor.start.assert_not_called()


def test_native_generation_checks_each_ready_rank_and_isolates_failures():
    service = _native_engine_service(engine_type="vllm")
    endpoints = [_make_endpoint(0), _make_endpoint(1)]
    endpoints[1].business_port = "8001"
    _arrange_successful_pull(
        service,
        deploy_config=_fake_deploy_config(
            use_native_health_generate=True, npu_usage_threshold=0, virtual_inference_timeout=2.5
        ),
        env={"ASCEND_GLOBAL_LOG_LEVEL": "1"},
        endpoints=endpoints,
    )
    monitors = service.supervisor.health_check._native_monitors
    first, second = monitors[0], monitors[1]
    assert first.spec.request_timeout_seconds == second.spec.request_timeout_seconds == 2.5
    assert first.spec.timeout_grace_seconds == 90.0
    assert second.spec.port == 8001
    with patch.object(first, "start") as start_first, patch.object(second, "start") as start_second:
        service.supervisor.state.return_value = RuntimeState.STARTING
        assert service.runtime_state(endpoints[0], 1) == RuntimeState.STARTING
        service.supervisor.state.return_value = RuntimeState.READY
        assert service.runtime_state(endpoints[1], 1) == RuntimeState.READY
        start_first.assert_not_called()
        start_second.assert_called_once()
        with patch.object(second, "is_abnormal", return_value=True):
            assert service.runtime_state(endpoints[0], 1) == RuntimeState.READY
            start_first.assert_called_once()
            assert service.runtime_state(endpoints[1], 1) == RuntimeState.UNHEALTHY
    service.commit_scale_down([], 1)
    service.commit_scale_down([], 2)
    assert monitors == {0: first, 1: second}
    with patch.object(second, "cancel") as cancel:
        service.commit_scale_down([1], None)
        cancel.assert_called_once()
        assert monitors == {0: first}
    service.supervisor.health_check.configure([])
    assert not service.supervisor.health_check._native_monitors


@pytest.mark.parametrize(
    "env, expected_grace",
    [({}, 0.0), ({"TRITON_CACHE_AUTOTUNING": "1"}, 0.0), ({"TRITON_CACHE_AUTOTUNING": "0"}, 90.0)],
)
def test_native_grace_on_engine_relaunch(env, expected_grace):
    service = _native_engine_service(engine_type="vllm")
    config = _fake_deploy_config(use_native_health_generate=True)
    monitor = _arrange_successful_pull(service, deploy_config=config, env=env)
    assert monitor.spec.timeout_grace_seconds == 90.0
    service.restart(PDRole.ROLE_U, [_make_endpoint(0)], 1, "127.0.0.1")
    restarted = service.supervisor.health_check._native_monitors[0]
    assert restarted is not monitor
    assert restarted.spec.timeout_grace_seconds == expected_grace


@pytest.mark.parametrize("restore", [False, True])
def test_native_monitors_rebuilt_even_when_targets_are_unchanged(restore):
    service = _native_engine_service(engine_type="vllm")
    checks = service.supervisor.health_check
    config = _fake_deploy_config(use_native_health_generate=True)
    endpoints = [_make_endpoint(2), _make_endpoint(3)]
    _arrange_successful_pull(service, deploy_config=config, endpoints=endpoints)
    first, second = checks._native_monitors[2], checks._native_monitors[3]
    with patch.object(first, "stop") as stop_first, patch.object(second, "stop") as stop_second:
        if restore:
            with patch.object(service.supervisor, "rebind_endpoint_ids", return_value={2: 2, 3: 3}):
                service.rebind_endpoints_after_restore(endpoints, 1)
        else:
            _arrange_successful_pull(service, deploy_config=config, endpoints=endpoints)
        stop_first.assert_called_once()
        stop_second.assert_called_once()
    assert checks._native_monitors[2] is not first
    assert checks._native_monitors[3] is not second


@pytest.mark.parametrize("native_flag", [{}, {"use_native_health_generate": False}])
def test_legacy_deploy_config_preserves_worker_and_readiness(tmp_path, native_flag):
    config = {
        "engine_type": "vllm",
        "model_config": {
            "model_name": "test-model",
            "model_path": "/models/test",
            "npu_mem_utils": 0.9,
            "prefill_parallel_config": {},
            "decode_parallel_config": {},
        },
        "health_check_config": {
            "enable_virtual_inference": True,
            "virtual_inference_timeout": 7,
            "virtual_inference_warmup_timeout": 120,
            **native_flag,
        },
    }
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps(config))
    deploy = DeployConfig.load(path)
    service = _native_engine_service(engine_type="vllm")
    worker = _arrange_successful_pull(service, deploy_config=deploy)
    assert isinstance(worker, vllm_health_check.VirtualInferenceWorker)
    assert worker.spec.request_timeout_seconds == 7
    assert worker.spec.warmup_timeout_seconds == 120
    service.supervisor.state.return_value = RuntimeState.READY
    with patch.object(worker, "start") as start:
        assert service.wait_ready([_make_endpoint(0)], timeout=1)
        start.assert_not_called()
        assert service.runtime_state(_make_endpoint(0), 1) == RuntimeState.READY
        start.assert_called_once()
        assert _arrange_successful_pull(service, deploy_config=deploy) is worker


def test_dead_pid_reporting_does_not_wait_for_pull():
    service = _native_engine_service(engine_type="vllm")
    service.supervisor.dead_pids.return_value = [(101, 0)]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with service._pull_lock:
            assert pool.submit(service.health_check).result(timeout=2) == [(101, 0)]


@pytest.mark.parametrize("failed_rank", [0, 1])
def test_failed_pull_only_clears_legacy_worker_if_its_target_was_rolled_back(failed_rank):
    service = _native_engine_service(engine_type="vllm")
    worker = _arrange_successful_pull(service)
    supervisor = service.supervisor
    # Exercise real process bookkeeping while mocking only the subprocess.
    del supervisor.stop, supervisor.start
    first = _make_endpoint(1 - failed_rank)
    service.backend.prepare.side_effect = [_make_launch_spec(_fake_deploy_config()), ValueError("bad launch")]
    with (
        patch("motor.node_manager.core.services.native_engine.supervisor.subprocess.Popen") as popen,
        patch.object(supervisor, "_stop_runtimes", return_value=[101]),
        patch.object(worker, "stop") as stop,
    ):
        popen.return_value.poll.return_value = None
        with pytest.raises(RuntimeError, match="bad launch"):
            service.pull(PDRole.ROLE_U, [first, _make_endpoint(failed_rank)], 1, "127.0.0.1")
        assert not supervisor.pid_list()
        if first.id == 0:
            stop.assert_called_once()
            assert supervisor.health_check._virtual_inference_worker is None
        else:
            stop.assert_not_called()
            assert supervisor.health_check._virtual_inference_worker is worker


def test_native_target_exiting_during_monitor_build_cannot_be_installed():
    service = _native_engine_service(engine_type="vllm")
    checks = service.supervisor.health_check
    config = _fake_deploy_config(use_native_health_generate=True)
    entered = threading.Event()
    release = threading.Event()
    monitor_class = vllm_health_check.NativeGenerationMonitor

    def build(spec):
        entered.set()
        release.wait(timeout=5)
        return monitor_class(spec)

    with patch.object(vllm_health_check, "NativeGenerationMonitor", side_effect=build), ThreadPoolExecutor(2) as pool:
        pull = pool.submit(_arrange_successful_pull, service, deploy_config=config)
        try:
            assert entered.wait(timeout=2)
            assert checks.check_generation(0, "127.0.0.1", 8000, 1)
            pool.submit(checks.on_endpoint_removed, 0).result(timeout=2)
        finally:
            release.set()
        assert pull.result(timeout=2) is None
    assert not checks._generation_check_specs


@pytest.mark.parametrize("stage", ["spec", "monitor"])
def test_native_initialization_failure_is_rank_local_and_retried_on_restart(stage):
    service = _native_engine_service(engine_type="vllm")
    health_check = service.supervisor.health_check
    endpoints = [_make_endpoint(0), _make_endpoint(1)]
    config = _fake_deploy_config(use_native_health_generate=True)
    service.supervisor.state.return_value = RuntimeState.READY
    target = health_check if stage == "spec" else vllm_health_check
    attr = "_build_generation_spec" if stage == "spec" else "NativeGenerationMonitor"
    build = getattr(target, attr)

    def fail_second(arg, *args):
        rank = arg.dp_rank if stage == "spec" else arg.endpoint_id
        if rank == 1:
            raise RuntimeError("rank 1 initialization failed")
        return build(arg, *args)

    with (
        patch.object(target, attr, side_effect=fail_second),
        patch.object(vllm_health_check.logger, "warning") as warning,
        patch.object(vllm_health_check, "VirtualInferenceWorker") as old,
    ):
        first = _arrange_successful_pull(service, deploy_config=config, endpoints=endpoints)
        warning.assert_called_once()
        assert 1 not in health_check._native_monitors
        with patch.object(first, "start") as start:
            assert service.runtime_state(endpoints[0], 1) == RuntimeState.READY
            assert service.runtime_state(endpoints[1], 1) == RuntimeState.READY
            start.assert_called_once()
            service.commit_scale_down([], 1)
            assert service.runtime_state(endpoints[1], 1) == RuntimeState.READY
        old.assert_not_called()

    service.restart(PDRole.ROLE_U, endpoints, 1, "127.0.0.1")
    assert set(health_check._native_monitors) == {0, 1}
    with patch.object(health_check._native_monitors[1], "start") as start:
        assert service.runtime_state(endpoints[1], 1) == RuntimeState.READY
        start.assert_called_once()


def test_native_thread_start_failure_warns_once_and_preserves_heartbeat():
    service = _native_engine_service(engine_type="vllm")
    config = _fake_deploy_config(use_native_health_generate=True)
    monitor = _arrange_successful_pull(service, deploy_config=config)
    service.supervisor.state.return_value = RuntimeState.READY
    with (
        patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start thread")) as start,
        patch(vllm_health_check.NativeGenerationMonitor.__module__ + ".logger.warning") as warning,
    ):
        for _ in range(2):
            assert service.runtime_state(_make_endpoint(0), 1) == RuntimeState.READY
        start.assert_called_once()
        warning.assert_called_once()
        service.supervisor.state.return_value = RuntimeState.UNHEALTHY
        assert service.runtime_state(_make_endpoint(0), 1) == RuntimeState.UNHEALTHY
    service.restart(PDRole.ROLE_U, [_make_endpoint(0)], 1, "127.0.0.1")
    assert service.supervisor.health_check._native_monitors[0] is not monitor


async def test_native_client_initialization_failure_is_retried_on_restart():
    service = _native_engine_service(engine_type="vllm")
    config = _fake_deploy_config(use_native_health_generate=True)
    monitor = _arrange_successful_pull(service, deploy_config=config)
    with patch(
        vllm_health_check.NativeGenerationMonitor.__module__ + ".AsyncSafeHTTPSClient.create_client",
        side_effect=RuntimeError("cannot create client"),
    ):
        await monitor._run_probe_loop()
    service.restart(PDRole.ROLE_U, [_make_endpoint(0)], 1, "127.0.0.1")
    assert service.supervisor.health_check._native_monitors[0] is not monitor


def test_reconfigure_updates_ports_and_forwards_in_non_single_container_pull():
    from motor.config.node_manager import NodeManagerConfig

    service = _native_engine_service(engine_type="vllm")
    previous_health_check = service.supervisor.health_check
    service.single_container_flag = False
    new_cfg = NodeManagerConfig()
    new_cfg.basic_config.engine_type = "vllm"
    new_cfg.basic_config.device_num = 2
    new_cfg.basic_config.parallel_config.local_world_size = 2

    with patch.object(service_module, "get_backend", return_value=service.backend):
        service.reconfigure(new_cfg, kv_port=20001, dp_rpc_port=9001)

    assert service.supervisor.health_check is not previous_health_check
    assert isinstance(service.supervisor.health_check, vllm_health_check.VllmHealthCheck)

    service.backend.prepare.return_value = _make_launch_spec(_fake_deploy_config(enable_virtual_inference=False))
    service.supervisor.start.return_value = True
    service.pull(PDRole.ROLE_D, [_make_endpoint(0)], instance_id=2, master_dp_ip="127.0.0.1")

    ctx = service.backend.prepare.call_args.args[0]
    assert ctx.kv_port == 20001
    assert ctx.dp_rpc_port == 9001
