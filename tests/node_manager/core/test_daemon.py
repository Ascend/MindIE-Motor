# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import os
import json
import time
from multiprocessing import get_context
from threading import Event
from types import SimpleNamespace
import pytest
from unittest.mock import patch, MagicMock, mock_open

os.environ["USER_CONFIG_PATH"] = os.path.join(os.path.dirname(__file__), "..", "jsons", "user_config.json")

from motor.node_manager.core.daemon import Daemon, KVStoreStartError
from motor.node_manager.core.services.registry import SERVICE_ENGINE, SERVICE_KV_STORE, registry
from motor.config.node_manager import NodeManagerConfig
from motor.common.resources.endpoint import Endpoint
from motor.common.resources.instance import PDRole, ParallelConfig
from motor.node_manager.core.services.native_engine.models import CommandSpec, LaunchSpec, ProbeSpec, RuntimeState
from motor.node_manager.core.services.native_engine.health_check.vllm.check_generation_methods.native_generation_monitor import (
    NativeGenerationSpec,
)


def _recording_backend():
    backend = MagicMock()

    def prepare(context):
        return LaunchSpec(
            command=CommandSpec(
                argv=(
                    "vllm",
                    "serve",
                    "--host",
                    context.host,
                    "--port",
                    str(context.business_port),
                ),
                env=context.environment,
            ),
            probe=ProbeSpec(timeout_seconds=5, startup_timeout_seconds=1800),
        )

    backend.prepare.side_effect = prepare
    return backend


def _last_launch_context(daemon):
    backend = daemon._services[SERVICE_ENGINE].backend
    return backend.prepare.call_args.args[0]


def create_config_mock(config_data):
    def mock_side_effect(file_path, mode):
        file_path_str = str(file_path)
        if "user_config.json" in file_path_str:
            return mock_open(read_data=json.dumps(config_data)).return_value
        return mock_open().return_value

    return mock_side_effect


@pytest.fixture
def config_data():
    return {
        "parallel_config": {"tp_size": 2, "pp_size": 1},
        "role": "both",
        "controller_api_dns": "localhost",
        "controller_api_port": 8080,
        "node_manager_port": 8080,
        "model_name": "vllm",
    }


@pytest.fixture
def daemon(config_data, request):
    # Clear singleton instance (Daemon is still singleton)
    if hasattr(Daemon, '_instances') and Daemon in Daemon._instances:
        del Daemon._instances[Daemon]

    config_path = os.path.join(os.path.dirname(__file__), '..', 'jsons', 'user_config.json')
    with patch.dict('os.environ', {'JOB_NAME': 'test_job', 'USER_CONFIG_PATH': config_path, 'ROLE': 'both'}):
        config = NodeManagerConfig()
        if hasattr(request, "param"):
            config.fault_tolerance_config.enable_kv_migration = request.param
        # Manually set the configuration data
        config.basic_config.parallel_config = ParallelConfig(
            tp_size=config_data["parallel_config"]["tp_size"], pp_size=config_data["parallel_config"]["pp_size"]
        )
        config.basic_config.job_name = config_data.get("model_name", "test_job")
        config.basic_config.model_name = config_data.get("model_name", "test-model")
        config.basic_config.engine_type = "vllm"
        config.basic_config.role = PDRole(config_data.get("role", "both"))
        config.api_config.node_manager_port = config_data.get("node_manager_port", 8080)

        # Set device_num for testing (simulating visible devices)
        config.basic_config.device_num = 8  # 8 devices for testing

        backend = _recording_backend()
        with patch("motor.node_manager.core.services.native_engine.service.get_backend", return_value=backend):
            daemon_instance = Daemon(config)
            yield daemon_instance


def test_failed_engine_launch_releases_service_reservation(daemon, endpoints, monkeypatch):
    service = SimpleNamespace(prepare=MagicMock(), stop=MagicMock(), health_check=MagicMock())
    monkeypatch.setitem(daemon._services, SERVICE_KV_STORE, service)
    monkeypatch.setattr(registry, "get_preparable", lambda: [SimpleNamespace(name=SERVICE_KV_STORE)])
    with patch.object(daemon._services[SERVICE_ENGINE], "pull", side_effect=RuntimeError("engine failed")):
        with pytest.raises(RuntimeError, match="engine failed"):
            daemon.pull_engine(PDRole.ROLE_U, endpoints, instance_id=1, master_dp_ip="127.0.0.1")
    service.prepare.assert_called_once_with(endpoints_count=len(endpoints), role=PDRole.ROLE_U)
    service.prepare.return_value.assert_called_once_with()


def test_failed_provider_then_retry_preserves_daemon_monitors(daemon, endpoints, monkeypatch):
    engine = daemon._services[SERVICE_ENGINE]
    kv = MagicMock()
    kv.pull.side_effect = [RuntimeError("LocalService exited"), None]
    monkeypatch.setitem(daemon._services, SERVICE_KV_STORE, kv)
    daemon.start_heartbeat_arbitration()
    monitors = daemon._monitor_thread, daemon._arbitration_thread
    ft_started = Event()
    with (
        patch.object(engine.supervisor, "start", side_effect=[False, True, False, True]),
        patch.object(engine.supervisor, "stop") as stop_endpoint,
        patch.object(engine, "wait_ready", return_value=True) as wait_ready,
        patch.object(daemon._engine_ft_manager, "start", side_effect=lambda *a, **kw: ft_started.set()) as start_ft,
    ):
        try:
            args = PDRole.ROLE_P, endpoints[:2], 1, "127.0.0.1"
            with pytest.raises(KVStoreStartError) as error:
                daemon.pull_engine(*args, start_kv_store=True)
            assert str(error.value.__cause__) == "LocalService exited"
            stop_endpoint.assert_called_once_with(endpoints[1].id)
            kv.stop.assert_called_once_with()
            wait_ready.assert_not_called()
            start_ft.assert_not_called()
            daemon.pull_engine(*args, start_kv_store=True)
            assert ft_started.wait(2)
            start_ft.assert_called_once_with(endpoints[:2], instance_id=1)
            assert monitors == (daemon._monitor_thread, daemon._arbitration_thread)
            assert all(thread.is_alive() for thread in monitors)
            assert not daemon._monitor_stop.is_set()
        finally:
            daemon.stop()


def _check_a5_registration(tmp_path):
    from motor.node_manager import node_manager

    config = NodeManagerConfig()
    config.basic_config.hardware_type = "Ascend950"
    config.basic_config.engine_type = "vllm"
    config.kv_cache_store_config.enable = True
    config.kv_cache_store_config.local_service_mode = "standalone"
    config.kv_cache_store_config.local_config_path = str(tmp_path / "missing.conf")
    with (
        patch.object(Daemon, "_start_process_monitor"),
        patch.object(Daemon, "start_heartbeat_arbitration"),
        patch.object(node_manager, "NodeManagerAPI"),
        patch.object(node_manager, "HeartbeatManager"),
        patch.object(node_manager, "RegisterManager") as registration,
        patch("subprocess.Popen") as spawn,
    ):
        app = node_manager.NodeManager(config)
        app.init_modules()
        registration.assert_called_once_with(config)
        with pytest.raises(FileNotFoundError, match="worker config"):
            app.daemon.pull_engine(PDRole.ROLE_U, [], instance_id=1, master_dp_ip="127.0.0.1")
        spawn.assert_not_called()


def test_a5_node_registration_precedes_provider_validation(tmp_path):
    # A real engine Pod discovers just one KV backend in a fresh interpreter.
    process = get_context("spawn").Process(target=_check_a5_registration, args=(tmp_path,))
    process.start()
    try:
        process.join(timeout=20)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


@pytest.fixture
def endpoints():
    return [Endpoint(id=i, ip=f"192.168.1.{100 + i}", business_port=str(8000 + i * 2)) for i in range(3)]


@pytest.mark.parametrize(
    ("daemon", "mode", "override", "expected"),
    [
        (True, "standalone", None, None),
        (True, "standalone", "from-controller", None),
        (True, "inprocess", "from-controller", "from-controller"),
        (False, "standalone", None, "from-pod"),
        (False, "standalone", "from-controller", "from-controller"),
    ],
    indirect=["daemon"],
)
def test_engine_launch_scopes_memcache_storage_label(daemon, endpoints, monkeypatch, mode, override, expected):
    kv = daemon.config.kv_cache_store_config
    kv.enable = True
    kv.backend = "memcache"
    kv.local_service_mode = mode
    key = "MMC_LOCAL_SERVICE_NODE_LABEL"
    monkeypatch.setenv(key, "from-pod")
    engine = daemon._services[SERVICE_ENGINE]
    with (
        patch("motor.node_manager.core.register_manager.RegisterManager") as manager,
        patch.object(engine.supervisor, "start", return_value=True),
    ):
        manager.return_value.extra_env = {key: override} if override else {}
        engine.pull(PDRole.ROLE_U, endpoints[:1], instance_id=1, master_dp_ip="127.0.0.1")
    assert _last_launch_context(daemon).environment.get(key) == expected
    assert os.environ[key] == "from-pod"


class TestDaemon:
    def test_apply_fault_tolerance_forwards_to_matching_endpoint(self, daemon, endpoints):
        daemon._endpoints_info = endpoints
        daemon._config.fault_tolerance_config.poll_timeout_sec = 7.0
        payload = {"instruction": "retry", "params": {"engine_id": 1}}

        with patch(
            "motor.node_manager.core.daemon.apply_engine_ft_instruction", return_value={"accepted": True}
        ) as mock_apply:
            response = daemon.apply_fault_tolerance(payload)

        assert response == {"accepted": True}
        mock_apply.assert_called_once_with(endpoints[1], "retry", {"engine_id": 1}, "", 7.0)

    def test_apply_fault_tolerance_requires_engine_id_for_multiple_endpoints(self, daemon, endpoints):
        daemon._endpoints_info = endpoints

        with pytest.raises(ValueError, match="engine_id is required"):
            daemon.apply_fault_tolerance({"instruction": "retry", "params": {}})

    def test_engine_ft_manager_starts_only_after_engines_are_ready(self, daemon, endpoints):
        engine = daemon._services[SERVICE_ENGINE]
        daemon._engine_ft_manager = MagicMock()
        daemon._engine_ft_manager.is_fast_recovery_guard_active.return_value = False
        engine.wait_ready = MagicMock(return_value=True)

        daemon._wait_engines_ready(endpoints, instance_id=7)

        engine.wait_ready.assert_called_once_with(endpoints)
        daemon._engine_ft_manager.start.assert_called_once_with(endpoints, instance_id=7)
        assert daemon.engine_ready_event.is_set()

    def test_engine_ft_manager_does_not_start_when_engine_readiness_times_out(self, daemon, endpoints):
        engine = daemon._services[SERVICE_ENGINE]
        daemon._engine_ft_manager = MagicMock()
        daemon._engine_ft_manager.is_fast_recovery_guard_active.return_value = False
        engine.wait_ready = MagicMock(return_value=False)

        daemon._wait_engines_ready(endpoints, instance_id=7)

        daemon._engine_ft_manager.start.assert_not_called()
        # Heartbeat must still be released to handle the failed startup.
        assert daemon.engine_ready_event.is_set()

    def test_engine_ft_manager_does_not_start_when_engine_readiness_raises(self, daemon, endpoints):
        engine = daemon._services[SERVICE_ENGINE]
        daemon._engine_ft_manager = MagicMock()
        daemon._engine_ft_manager.is_fast_recovery_guard_active.return_value = False
        engine.wait_ready = MagicMock(side_effect=RuntimeError("probe failed"))

        daemon._wait_engines_ready(endpoints, instance_id=7)

        daemon._engine_ft_manager.start.assert_not_called()
        assert daemon.engine_ready_event.is_set()

    @pytest.mark.parametrize(
        ("launch_env", "expected_host_ip", "expected_mc_ipv6"),
        [
            (
                {"POD_IP": "10.0.0.8", "MOONCAKE_ASCEND_IPV6_EXPERIMENT": "1"},
                "10.0.0.8",
                "1",
            ),
            (
                {
                    "POD_IP": "10.0.0.8",
                    "VLLM_HOST_IP": "10.0.0.9",
                    "MOONCAKE_ASCEND_IPV6_EXPERIMENT": "1",
                    "MC_USE_IPV6": "0",
                },
                "10.0.0.9",
                "0",
            ),
        ],
    )
    @patch('subprocess.Popen')
    def test_engine_launch_environment_contract(
        self,
        mock_popen,
        daemon,
        launch_env,
        expected_host_ip,
        expected_mc_ipv6,
    ):
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process
        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")

        with patch.dict(os.environ, launch_env, clear=True):
            daemon.pull_engine(PDRole.ROLE_U, [endpoint], instance_id=1, master_dp_ip="192.168.1.100")

        child_env = mock_popen.call_args.kwargs["env"]
        assert child_env["VLLM_HOST_IP"] == expected_host_ip
        assert child_env["MC_USE_IPV6"] == expected_mc_ipv6
        assert child_env["ASCEND_RT_VISIBLE_DEVICES"] == "0,1"

    @patch('subprocess.Popen')
    def test_pull_engine_success(self, mock_popen, daemon, endpoints):
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None  # Process is still running
        mock_popen.return_value = mock_process
        instance_id = 1
        master_dp_ip = "192.168.1.100"
        daemon.pull_engine(PDRole.ROLE_P, endpoints, instance_id, master_dp_ip)
        # Verify that process was added to engine_pids
        assert len(daemon.engine_pids) > 0
        assert 12345 in daemon.engine_pids

    def test_pull_engine_failure_rolls_back_only_new_endpoints(self, daemon, endpoints):
        engine = daemon._services[SERVICE_ENGINE]
        with (
            patch.object(engine.supervisor, "start", side_effect=[False, True, RuntimeError("start failed")]),
            patch.object(engine.supervisor, "stop") as stop,
            pytest.raises(RuntimeError, match="start failed"),
        ):
            daemon.pull_engine(PDRole.ROLE_P, endpoints, instance_id=1, master_dp_ip="192.168.1.100")

        stop.assert_called_once_with(endpoints[1].id)

    def test_get_engine_runtime_state_passes_instance_id(self, daemon):
        engine = daemon._services[SERVICE_ENGINE]
        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")
        with patch.object(engine, "runtime_state", return_value=RuntimeState.READY) as runtime_state:
            result = daemon.get_engine_runtime_state(endpoint, instance_id=42)

        assert result == RuntimeState.READY
        runtime_state.assert_called_once_with(endpoint, 42)

    def test_get_engine_runtime_state_no_engine_returns_stopped(self, daemon):
        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")
        with patch.object(daemon, "_services", {}):
            assert daemon.get_engine_runtime_state(endpoint, instance_id=1) == RuntimeState.STOPPED

    @patch('subprocess.Popen')
    def test_native_metrics_target_uses_business_port(self, mock_popen, daemon):
        process = MagicMock(pid=12345)
        process.poll.return_value = None
        mock_popen.return_value = process
        endpoint = Endpoint(id=0, ip="2001:db8::8", business_port="8000")
        daemon.pull_engine(PDRole.ROLE_U, [endpoint], instance_id=1, master_dp_ip="192.168.1.100")

        assert daemon.get_engine_metrics_target(endpoint) == "http://[2001:db8::8]:8000/metrics"

        endpoint.headless = True
        assert daemon.get_engine_metrics_target(endpoint) is None

    @patch('subprocess.Popen')
    @patch('motor.node_manager.core.daemon.logger')
    def test_command_format(self, mock_logger, mock_popen, daemon):
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None  # Process is still running
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=5, ip="10.0.0.1", business_port="9000")
        instance_id = 1
        master_dp_ip = "192.168.1.100"
        daemon.pull_engine(PDRole.ROLE_P, [endpoint], instance_id, master_dp_ip)

        # Verify that process was added to engine_pids
        assert len(daemon.engine_pids) > 0
        assert 12345 in daemon.engine_pids
        # Verify Popen was called
        mock_popen.assert_called_once()
        assert mock_popen.call_args.args[0][:2] == ["vllm", "serve"]
        assert "engine_server" not in mock_popen.call_args.args[0]

    @patch('subprocess.Popen')
    def test_hybrid_role_starts_union_engine(self, mock_popen, daemon):
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")
        daemon.pull_engine(PDRole.ROLE_U, [endpoint], instance_id=1, master_dp_ip="192.168.1.100")

        context = _last_launch_context(daemon)
        assert context.role == PDRole.ROLE_U

    @patch('subprocess.Popen')
    def test_single_container_hybrid_omits_kv_port_when_unset(self, mock_popen, config_data):
        if hasattr(Daemon, '_instances') and Daemon in Daemon._instances:
            del Daemon._instances[Daemon]

        config_path = os.path.join(os.path.dirname(__file__), '..', 'jsons', 'user_config.json')
        with patch.dict('os.environ', {'JOB_NAME': 'test_job', 'USER_CONFIG_PATH': config_path, 'ROLE': 'both'}):
            config = NodeManagerConfig()
            config.basic_config.parallel_config = ParallelConfig(
                tp_size=config_data["parallel_config"]["tp_size"],
                pp_size=config_data["parallel_config"]["pp_size"],
            )
            config.basic_config.device_num = 8
            config.basic_config.enable_multi_endpoints = False
            config.basic_config.engine_type = "vllm"
            config.single_container_config.single_container_flag = True
            config.single_container_config.device_offset = 0
            config.single_container_config.kv_port = None
            config.single_container_config.dp_rpc_port = 9000
            backend = _recording_backend()
            with patch("motor.node_manager.core.services.native_engine.service.get_backend", return_value=backend):
                daemon = Daemon(config)

        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")
        daemon.pull_engine(PDRole.ROLE_U, [endpoint], instance_id=1, master_dp_ip="192.168.1.100")

        context = _last_launch_context(daemon)
        assert context.kv_port is None
        assert context.dp_rpc_port == 9000

    # ===== D2D Weight Transfer Tests =====

    @patch('subprocess.Popen')
    def test_pull_engine_with_d2d_peer_ips(self, mock_popen, daemon):
        """pull_engine adds --d2d-peer-ips CLI arg when d2d_peer_ips is provided."""
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")
        d2d_peer_ips = ["0:192.168.1.10", "0:192.168.1.11"]

        daemon.pull_engine(
            PDRole.ROLE_P,
            [endpoint],
            instance_id=1,
            master_dp_ip="192.168.1.100",
            d2d_peer_ips=d2d_peer_ips,
        )

        mock_popen.assert_called_once()
        context = _last_launch_context(daemon)
        assert context.d2d_peer_ips == ("192.168.1.10", "192.168.1.11")

    @patch('subprocess.Popen')
    def test_pull_engine_without_d2d_peer_ips(self, mock_popen, daemon):
        """pull_engine does NOT add --d2d-peer-ips when d2d_peer_ips is None."""
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")

        daemon.pull_engine(
            PDRole.ROLE_P,
            [endpoint],
            instance_id=1,
            master_dp_ip="192.168.1.100",
        )

        mock_popen.assert_called_once()
        assert _last_launch_context(daemon).d2d_peer_ips == ()

    @patch('subprocess.Popen')
    def test_pull_engine_with_empty_d2d_peer_ips(self, mock_popen, daemon):
        """pull_engine does NOT add --d2d-peer-ips when d2d_peer_ips is empty list
        (no peers means no D2D transfer needed; upstream returns None, not []).
        """
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")

        daemon.pull_engine(
            PDRole.ROLE_P,
            [endpoint],
            instance_id=1,
            master_dp_ip="192.168.1.100",
            d2d_peer_ips=[],
        )

        mock_popen.assert_called_once()
        assert _last_launch_context(daemon).d2d_peer_ips == ()

    @patch('subprocess.Popen')
    def test_pull_engine_with_d2d_peer_ips_rank_encoded(self, mock_popen, daemon):
        """pull_engine routes rank-encoded d2d_peer_ips to matching endpoint.id engines."""
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoints = [
            Endpoint(id=0, ip="10.0.0.1", business_port="9000"),
            Endpoint(id=1, ip="10.0.0.1", business_port="9001"),
        ]
        d2d_peer_ips = ["0:192.168.1.10", "1:192.168.1.11"]

        daemon.pull_engine(
            PDRole.ROLE_P,
            endpoints,
            instance_id=1,
            master_dp_ip="192.168.1.100",
            d2d_peer_ips=d2d_peer_ips,
        )

        assert mock_popen.call_count == 2
        contexts = [call.args[0] for call in daemon._services[SERVICE_ENGINE].backend.prepare.call_args_list]
        assert contexts[0].d2d_peer_ips == ("192.168.1.10",)
        assert contexts[1].d2d_peer_ips == ("192.168.1.11",)

    @patch('subprocess.Popen')
    def test_pull_engine_d2d_peer_ips_no_match_for_endpoint(self, mock_popen, daemon):
        """pull_engine does NOT add --d2d-peer-ips when d2d_peer_ips has no entries for this endpoint.id."""
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=1, ip="10.0.0.1", business_port="9000")
        d2d_peer_ips = ["0:192.168.1.10"]

        daemon.pull_engine(
            PDRole.ROLE_P,
            [endpoint],
            instance_id=1,
            master_dp_ip="192.168.1.100",
            d2d_peer_ips=d2d_peer_ips,
        )

        mock_popen.assert_called_once()
        assert _last_launch_context(daemon).d2d_peer_ips == ()

    @patch('subprocess.Popen')
    def test_pull_engine_includes_node_rank(self, mock_popen, daemon):
        """Test that the default node rank is passed to the backend."""
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="9000")
        daemon.pull_engine(PDRole.ROLE_P, [endpoint], instance_id=1, master_dp_ip="192.168.1.100")

        assert _last_launch_context(daemon).node_rank == 0

    @patch('subprocess.Popen')
    def test_pull_engine_custom_node_rank(self, mock_popen, daemon):
        """Test that the configured node rank is passed to the backend."""
        mock_process = MagicMock(pid=12345)
        mock_process.poll.return_value = None
        mock_popen.return_value = mock_process

        endpoint = Endpoint(id=1, ip="10.0.0.1", business_port="9000")
        daemon.pull_engine(PDRole.ROLE_P, [endpoint], instance_id=1, master_dp_ip="192.168.1.100", node_rank=2)

        assert _last_launch_context(daemon).node_rank == 2


def _patch_restart_params(restart_params):
    """Patch the RegisterManager the Daemon resolves relaunch params from."""
    return patch(
        "motor.node_manager.core.register_manager.RegisterManager",
        return_value=MagicMock(get_restart_params=MagicMock(return_value=restart_params)),
    )


def _restart_params():
    return {
        "role": "prefill",
        "endpoints": [Endpoint(id=i, ip=f"192.168.1.{100 + i}", business_port=str(8000 + i * 2)) for i in range(2)],
        "instance_id": 1,
        "master_dp_ip": "192.168.1.100",
        "d2d_peer_ips": None,
        "node_rank": 0,
    }


@patch("subprocess.Popen")
def test_restart_engine_relaunches_engines_in_place(mock_popen, daemon, endpoints, capsys):
    """restart_engine only touches the engine service: KV store and monitor
    thread stay alive, the EngineFtManager is paused/resumed for the window.
    """
    mock_process = MagicMock(pid=12345)
    mock_process.poll.return_value = None
    mock_popen.return_value = mock_process

    kv_service = SimpleNamespace(prepare=MagicMock(), stop=MagicMock(), health_check=MagicMock(return_value=[]))
    daemon._services[SERVICE_KV_STORE] = kv_service
    daemon.pull_engine(PDRole.ROLE_P, endpoints, 1, "192.168.1.100")
    assert 12345 in daemon._services["engine"].pid_list()

    engine_ft_manager = MagicMock()
    daemon._engine_ft_manager = engine_ft_manager
    engine_service = daemon._services["engine"]
    engine_service.wait_ready = MagicMock(return_value=True)
    with (
        _patch_restart_params(_restart_params()),
        patch.object(registry, "get_preparable", return_value=[SimpleNamespace(name=SERVICE_KV_STORE)]),
    ):
        daemon.restart_engine(1)

    kv_service.prepare.return_value.assert_called_once_with()
    deadline = time.monotonic() + 1
    while daemon.is_engine_restart_in_progress() and time.monotonic() < deadline:
        time.sleep(0.01)

    kv_service.stop.assert_not_called()
    assert daemon._monitor_thread is not None and daemon._monitor_thread.is_alive()
    assert len(daemon._services["engine"].pid_list()) == len(_restart_params()["endpoints"])
    engine_ft_manager.pause.assert_called_once()
    engine_ft_manager.resume.assert_called_once()
    assert not daemon.is_engine_restart_in_progress()
    # The relaunch separator (with per-container count) hits the container
    # stdout stream so log review can delimit relaunch #N.
    assert engine_service._restart_count == 1
    assert "[ENGINE RELAUNCH #1] instance_id=1" in capsys.readouterr().out


def test_successful_relaunch_allows_same_endpoint_fault_to_be_reported_again(daemon):
    """A relaunch ends the old fault episode even when recovery happened during the freeze window."""
    engine = MagicMock()
    engine.wait_ready.return_value = True
    daemon._engine_ft_manager = MagicMock()
    daemon._engine_ft_manager.is_fast_recovery_guard_active.return_value = False
    daemon._instance_id = 7
    daemon._seen_normal_endpoint_ids.add(0)
    daemon._reported_abnormal_endpoint_ids.add(0)

    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0):
        daemon.freeze_heartbeat_arbitration(720)

    daemon._finish_engine_restart(engine, [Endpoint(id=0, ip="10.0.0.1", business_port="9000")])
    assert not daemon.is_heartbeat_arbitration_frozen()

    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as heartbeat_cls,
        patch("motor.node_manager.core.daemon.ControllerApiClient") as controller_cls,
    ):
        heartbeat = heartbeat_cls.return_value
        heartbeat.endpoints_generation.return_value = 0
        heartbeat.is_within_grace_period.return_value = False
        heartbeat.normal_endpoint_ids.return_value = []
        heartbeat.abnormal_endpoint_ids.return_value = [0]
        controller_cls.report_software_fault.return_value = True
        daemon._last_endpoints_generation = 0

        for _ in range(daemon.config.basic_config.heartbeat_fault_report_threshold):
            daemon._check_abnormal_endpoints()

    controller_cls.report_software_fault.assert_called_once()
    assert daemon.is_heartbeat_arbitration_frozen()


@pytest.mark.parametrize(
    "prepare,error",
    [
        (lambda d: setattr(d, "_engine_restart_in_progress", True), "EngineRestartInProgressError"),
        (lambda d: None, "EngineRestartParamError"),
    ],
    ids=["already_in_progress", "no_start_recorded"],
)
def test_restart_engine_rejects_invalid_requests(daemon, prepare, error):
    """Overlapping relaunches and missing launch params are rejected, not raced."""
    from motor.node_manager.core.daemon import (
        EngineRestartInProgressError,
        EngineRestartParamError,
    )

    expected = EngineRestartInProgressError if error == "EngineRestartInProgressError" else EngineRestartParamError
    prepare(daemon)
    with (
        _patch_restart_params(None if error == "EngineRestartParamError" else _restart_params()),
        pytest.raises(expected),
    ):
        daemon.restart_engine(1)


def test_arbitration_counter_reset_conditions(daemon):
    """Healthy endpoints, the grace period or a generation change reset the counter."""
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as mock_hb_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        mock_hb = mock_hb_cls.return_value
        mock_hb.endpoints_generation.return_value = 0
        mock_hb.is_within_grace_period.return_value = False
        mock_hb.abnormal_endpoint_ids.return_value = [0]

        daemon._last_endpoints_generation = 0
        daemon.abnormal_rounds = {0: 4}
        mock_hb.abnormal_endpoint_ids.return_value = []
        daemon._check_abnormal_endpoints()
        assert not daemon.abnormal_rounds

        daemon.abnormal_rounds = {0: 4}
        mock_hb.is_within_grace_period.return_value = True
        mock_hb.abnormal_endpoint_ids.return_value = [0]
        daemon._check_abnormal_endpoints()
        assert not daemon.abnormal_rounds

        daemon.abnormal_rounds = {0: 4}
        mock_hb.endpoints_generation.return_value = 1
        daemon._check_abnormal_endpoints()
        assert not daemon.abnormal_rounds


def test_freeze_suspends_counting_and_expires(daemon):
    """A freeze window suspends counting; deadline expiry or abort resumes it."""
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as mock_hb_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        mock_hb = mock_hb_cls.return_value
        mock_hb.endpoints_generation.return_value = 0
        mock_hb.is_within_grace_period.return_value = False
        mock_hb.abnormal_endpoint_ids.return_value = [0]

        daemon._last_endpoints_generation = 0
        daemon.freeze_heartbeat_arbitration(60)
        daemon.abnormal_rounds = {0: 4}
        daemon._check_abnormal_endpoints()
        assert not daemon.abnormal_rounds

    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1100.0):
        assert not daemon.is_heartbeat_arbitration_frozen()

    daemon.unfreeze_heartbeat_arbitration()
    assert not daemon.is_heartbeat_arbitration_frozen()


def test_stale_engine_ft_finalize_cannot_release_new_transaction(daemon):
    daemon.guard_engine_ft_transaction("old", 60)
    with pytest.raises(RuntimeError, match="another engine FT transaction is active"):
        daemon.guard_engine_ft_transaction("new", 60)
    daemon.finalize_engine_ft_transaction("old", [], False)
    daemon.guard_engine_ft_transaction("new", 60)

    with pytest.raises(RuntimeError, match="stale engine FT transaction finalize"):
        daemon.finalize_engine_ft_transaction("old", [], False)

    assert daemon.is_heartbeat_arbitration_frozen()
    daemon.finalize_engine_ft_transaction("new", [], False)
    assert not daemon.is_heartbeat_arbitration_frozen()


def test_restore_rebinds_probes_with_the_original_process_mapping_after_retry(daemon, endpoints):
    engine = daemon._services[SERVICE_ENGINE]
    with patch("motor.node_manager.core.services.native_engine.supervisor.subprocess.Popen") as popen:
        popen.return_value.poll.return_value = None
        engine.pull(PDRole.ROLE_U, endpoints[:2], 1, "127.0.0.1")
    endpoints[2].headless = True
    invalid = endpoints[1].model_copy(update={"business_port": "invalid"})
    with pytest.raises(ValueError):
        daemon.rebind_engine_endpoints_after_restore([endpoints[2], invalid], 7)
    with patch.object(engine.supervisor.health_check, "rebind_endpoints") as rebind:
        mapping = daemon.rebind_engine_endpoints_after_restore([endpoints[2], endpoints[1]], 7)
    assert mapping == {0: 1, 1: 2}
    rebind.assert_called_once_with(mapping, {1: (endpoints[1].ip, 8002)}, 7)


def test_engine_ft_commit_forwards_master_without_local_retirements(daemon):
    engine = daemon._services[SERVICE_ENGINE]
    with patch.object(engine.supervisor.health_check, "promote") as promote:
        daemon.guard_engine_ft_transaction("request", 60)
        daemon.finalize_engine_ft_transaction("request", [], True, 0)
    promote.assert_called_once_with(0)


def test_engine_ft_commit_failure_releases_scale_down_lease(daemon):
    engine = daemon._services[SERVICE_ENGINE]
    daemon.guard_engine_ft_transaction("request", 60)
    with (
        patch.object(engine, "commit_scale_down", side_effect=RuntimeError("commit failed")),
        patch.object(engine, "set_scale_down_lease") as set_lease,
        pytest.raises(RuntimeError, match="commit failed"),
    ):
        daemon.finalize_engine_ft_transaction("request", [], True, 1)
    set_lease.assert_called_once_with(0)
    assert not daemon.is_heartbeat_arbitration_frozen()


@pytest.mark.parametrize("dp_master_rank", [None, 1])
def test_ft_finalize_cancels_only_committed_native_probes(daemon, dp_master_rank):
    health_check = daemon._services[SERVICE_ENGINE].supervisor.health_check
    retired, active = MagicMock(paused_until=0.0), MagicMock(paused_until=0.0)
    for rank, monitor in enumerate((retired, active)):
        health_check._generation_check_specs[rank] = MagicMock(spec=NativeGenerationSpec)
        health_check._native_monitors[rank] = monitor

    daemon._engine_ft_manager = MagicMock()
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager"),
        patch(type(health_check).__module__ + ".monotonic", return_value=100.0) as clock,
    ):
        daemon.guard_engine_ft_transaction("abort", 60)
        assert retired.paused_until == active.paused_until == 160
        clock.return_value = 105
        daemon.guard_engine_ft_transaction("abort", 10)
        assert retired.paused_until == active.paused_until == 160
        daemon.guard_engine_ft_transaction("abort", 60)
        assert retired.paused_until == active.paused_until == 165
        daemon.finalize_engine_ft_transaction("abort", [0], False, dp_master_rank)
        retired.cancel.assert_not_called()
        assert retired.paused_until == active.paused_until == 105
        daemon.guard_engine_ft_transaction("commit", 60)
        clock.return_value = 110
        daemon.finalize_engine_ft_transaction("commit", [0], True, dp_master_rank)

    assert retired.paused_until == 165
    assert active.paused_until == 110
    retired.cancel.assert_called_once()
    active.cancel.assert_not_called()
    assert health_check._native_monitors == {1: active}
    assert set(health_check._generation_check_specs) == {1}


def test_commit_retired_endpoint_updates_monitors_and_filters_pid_death(daemon):
    reporter = MagicMock()
    daemon._engine_ft_manager = reporter
    daemon._instance_id = 7
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as heartbeat_cls,
        patch.object(daemon._services[SERVICE_ENGINE], "commit_scale_down") as commit,
        patch.object(daemon, "_report_engine_death", return_value=True) as report_death,
    ):
        daemon.commit_retired_endpoints([1])
        daemon._handle_engine_deaths([(101, 1), (102, 0)])

    heartbeat_cls.return_value.retire_endpoints.assert_called_once_with([1])
    heartbeat_cls.return_value.validate_retire_endpoints.assert_called_once_with([1])
    reporter.validate_retire_endpoints.assert_called_once_with([1])
    reporter.retire_endpoints.assert_called_once_with([1])
    commit.assert_called_once_with([1], None)
    report_death.assert_called_once_with(0, "Engine process died")


def test_commit_retired_endpoint_validates_all_monitors_before_mutation(daemon):
    reporter = MagicMock()
    daemon._engine_ft_manager = reporter
    reporter.validate_retire_endpoints.side_effect = ValueError("unknown rank")
    with patch("motor.node_manager.core.daemon.HeartbeatManager") as heartbeat_cls:
        with pytest.raises(ValueError, match="unknown rank"):
            daemon.commit_retired_endpoints([9])

    heartbeat_cls.return_value.retire_endpoints.assert_not_called()
    reporter.retire_endpoints.assert_not_called()


def test_freeze_does_not_shorten_existing_relaunch_window(daemon):
    """A concurrent short death-report freeze must not replace relaunch freeze."""
    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0):
        daemon.freeze_heartbeat_arbitration(720)

    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1001.0):
        daemon.freeze_heartbeat_arbitration(180)

    # 1500 is between the short deadline (1181) and the relaunch deadline (1720).
    # A direct-assignment regression would expire here; max-based behavior stays frozen.
    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1500.0):
        assert daemon.is_heartbeat_arbitration_frozen()
    assert daemon._arbitration_freeze_until == 1720.0

    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1179.0):
        assert daemon.is_heartbeat_arbitration_frozen()

    with patch("motor.node_manager.core.daemon.time.monotonic", return_value=1721.0):
        assert not daemon.is_heartbeat_arbitration_frozen()


def test_engine_death_reported_and_deduped_by_pid(daemon):
    """A dead engine PID freezes heartbeat arbitration and reports once; a fresh PID reports again."""
    with (
        patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        mock_client_cls.report_software_fault.return_value = True
        daemon._config.fault_tolerance_config.engine_restart_wait_timeout_sec = 60.0
        daemon._config.api_config.pod_ip = "10.0.0.1"
        daemon._instance_id = 7

        daemon._handle_engine_deaths([(12345, 0)])
        daemon._handle_engine_deaths([(12345, 0)])
        daemon._handle_engine_deaths([(54321, 0)])

        assert daemon.is_heartbeat_arbitration_frozen()
        assert mock_client_cls.report_software_fault.call_count == 2
        fault = mock_client_cls.report_software_fault.call_args_list[0][0][0]
        assert fault["engine_id"] == 0
        assert fault["engine_status"] == 1
        assert fault["exception_type"] == "EngineDeadError"
        assert fault["pod_ip"] == "10.0.0.1"
        assert fault["instance_id"] == 7


def test_engine_death_report_failure_retried_without_freeze(daemon):
    """A failed report is neither deduped nor frozen: a later observation can retry."""
    with (
        patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        daemon._instance_id = 7
        mock_client_cls.report_software_fault.side_effect = RuntimeError("controller down")
        daemon._handle_engine_deaths([(12345, 0)])
        assert 12345 not in daemon._reported_dead_pids
        assert not daemon.is_heartbeat_arbitration_frozen()

        mock_client_cls.report_software_fault.side_effect = None
        mock_client_cls.report_software_fault.return_value = True
        daemon._handle_engine_deaths([(12345, 0)])
        assert 12345 in daemon._reported_dead_pids
        assert daemon.is_heartbeat_arbitration_frozen()
        assert mock_client_cls.report_software_fault.call_count == 2


def test_engine_death_report_rejected_not_deduped_not_frozen(daemon):
    """A report the Controller did not accept (accepted=false) must not be
    deduplicated and must not freeze heartbeat arbitration — no relaunch is coming.
    """
    with (
        patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        daemon._instance_id = 7
        mock_client_cls.report_software_fault.return_value = False
        daemon._handle_engine_deaths([(12345, 0)])
        assert 12345 not in daemon._reported_dead_pids
        assert not daemon.is_heartbeat_arbitration_frozen()

        mock_client_cls.report_software_fault.return_value = True
        daemon._handle_engine_deaths([(12345, 0)])
        assert 12345 in daemon._reported_dead_pids
        assert daemon.is_heartbeat_arbitration_frozen()


def test_engine_death_not_reported_before_instance_start(daemon):
    """Without an instance id the Controller cannot attribute the fault, so
    nothing is sent and nothing is deduplicated.
    """
    with patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls:
        daemon._handle_engine_deaths([(12345, 0)])
        mock_client_cls.report_software_fault.assert_not_called()
        assert 12345 not in daemon._reported_dead_pids


def test_engine_death_reported_without_freeze_when_relaunch_disabled(daemon):
    """With enable_engine_relaunch off the death is still reported, but the
    heartbeat arbitration continues.
    """
    with (
        patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        mock_client_cls.report_software_fault.return_value = True
        daemon._config.fault_tolerance_config.enable_engine_relaunch = False
        daemon._config.api_config.pod_ip = "10.0.0.1"
        daemon._instance_id = 7

        daemon._handle_engine_deaths([(12345, 0)])

        assert mock_client_cls.report_software_fault.call_count == 1
        assert 12345 in daemon._reported_dead_pids
        assert not daemon.is_heartbeat_arbitration_frozen()


def test_abnormal_cold_start_endpoint_not_reported(daemon):
    """An ABNORMAL endpoint that was never NORMAL is still loading — no death report."""
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as mock_hb_cls,
        patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        mock_hb = mock_hb_cls.return_value
        mock_hb.endpoints_generation.return_value = 0
        mock_hb.is_within_grace_period.return_value = False
        mock_hb.abnormal_endpoint_ids.return_value = [0, 1]
        mock_hb.normal_endpoint_ids.return_value = []
        mock_client_cls.report_software_fault.return_value = True

        daemon._last_endpoints_generation = 0
        for _ in range(5):
            daemon._check_abnormal_endpoints()

        assert mock_client_cls.report_software_fault.call_count == 0


@pytest.mark.parametrize("threshold", [1, 3, 5])
def test_abnormal_after_normal_reported_until_recovery(daemon, threshold):
    """Once an endpoint turned NORMAL, its ABNORMAL is reported — once, until recovery."""
    daemon.config.basic_config.heartbeat_fault_report_threshold = threshold
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as mock_hb_cls,
        patch("motor.node_manager.core.daemon.ControllerApiClient") as mock_client_cls,
        patch("motor.node_manager.core.daemon.time.monotonic", return_value=1000.0),
    ):
        mock_hb = mock_hb_cls.return_value
        mock_hb.endpoints_generation.return_value = 0
        mock_hb.is_within_grace_period.return_value = False
        mock_client_cls.report_software_fault.return_value = True

        mock_hb.abnormal_endpoint_ids.return_value = []
        mock_hb.normal_endpoint_ids.return_value = [0]
        daemon._last_endpoints_generation = 0
        daemon._instance_id = 7
        daemon._check_abnormal_endpoints()

        mock_hb.abnormal_endpoint_ids.return_value = [0]
        mock_hb.normal_endpoint_ids.return_value = []
        for _ in range(threshold - 1):
            daemon._check_abnormal_endpoints()
        mock_client_cls.report_software_fault.assert_not_called()
        daemon._check_abnormal_endpoints()
        assert mock_client_cls.report_software_fault.call_count == 1
        assert daemon.is_heartbeat_arbitration_frozen()

        daemon.unfreeze_heartbeat_arbitration()
        mock_hb.normal_endpoint_ids.return_value = [0]
        mock_hb.abnormal_endpoint_ids.return_value = []
        daemon._check_abnormal_endpoints()
        assert daemon._reported_abnormal_endpoint_ids == set()
        mock_hb.normal_endpoint_ids.return_value = []
        mock_hb.abnormal_endpoint_ids.return_value = [0]
        for _ in range(threshold):
            daemon._check_abnormal_endpoints()
        assert mock_client_cls.report_software_fault.call_count == 2


def test_fast_recovery_guard_suspends_heartbeat_arbitration(daemon):
    daemon._engine_ft_manager.is_fast_recovery_guard_active = MagicMock(return_value=True)
    with patch("motor.node_manager.core.daemon.HeartbeatManager") as heartbeat_cls:
        heartbeat = heartbeat_cls.return_value
        heartbeat.endpoints_generation.return_value = daemon._last_endpoints_generation
        daemon.abnormal_rounds = {0: 2}
        daemon._check_abnormal_endpoints()
    heartbeat.abnormal_endpoint_ids.assert_not_called()
    assert not daemon.abnormal_rounds


@pytest.mark.parametrize("explicit", [False, True])
def test_ft_excludes_headless_and_retired_endpoints(daemon, endpoints, explicit):
    daemon._endpoints_info = endpoints
    endpoints[1].headless = True
    daemon._retired_endpoint_ids.add(2)
    with (
        patch("motor.node_manager.core.daemon.query_engine_ft_status", return_value={"engines": []}) as query,
        patch("motor.node_manager.core.daemon.apply_engine_ft_instruction", return_value={}) as apply,
    ):
        status = daemon.query_fault_tolerance_status()
        assert [entry["engine_id"] for entry in status["engines"]] == [0]
        assert query.call_args.args[0] == endpoints[0]
        query.assert_called_once()
        if explicit:
            for rank in (1, 2):
                with pytest.raises(ValueError):
                    daemon.apply_fault_tolerance({"instruction": "retry", "params": {"engine_ids": [rank]}})
            apply.assert_not_called()
        else:
            daemon.apply_fault_tolerance({"instruction": "retry", "params": {"scope": "all_local_endpoints"}})
            apply.assert_called_once()
            assert apply.call_args.args[0] == endpoints[0]


@pytest.mark.parametrize("previous_shrink", [False, True])
def test_restart_restores_retired_endpoints_and_invalidates_old_guard(daemon, previous_shrink):
    params = _restart_params()
    daemon._services["engine"] = MagicMock()
    daemon._retired_endpoint_ids = {1} if previous_shrink else set()
    daemon._engine_ft_transaction_id = "old-shrink" if previous_shrink else None
    daemon._engine_ft_manager = MagicMock()
    daemon._engine_ft_manager.is_fast_recovery_guard_active.return_value = False
    with (
        _patch_restart_params(params),
        patch("motor.node_manager.core.daemon.HeartbeatManager") as hb,
        patch("motor.node_manager.core.daemon.threading.Thread"),
    ):
        daemon.restart_engine(1)
    assert daemon._retired_endpoint_ids == set()
    assert daemon._engine_ft_transaction_id is None
    if previous_shrink:
        hb.return_value.reset_after_engine_restart.assert_called_once_with(params["endpoints"])
        daemon._engine_ft_manager.reset_retired_endpoints.assert_called_once()
    else:
        hb.return_value.reset_after_engine_restart.assert_not_called()
        daemon._engine_ft_manager.reset_retired_endpoints.assert_not_called()


@pytest.mark.parametrize("multi", [False, True])
def test_switch_role_reuses_ports_updates_env_in_memory_only(tmp_path, multi):
    from motor.node_manager.core.daemon import RoleSwitchInvalidStateError

    if hasattr(Daemon, "_instances") and Daemon in Daemon._instances:
        del Daemon._instances[Daemon]

    user_cfg = {
        "motor_deploy_config": {"hardware_type": "800I-A3", "p_pod_npu_num": 2, "d_pod_npu_num": 2},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "tensor_parallel_size": 2,
                "data_parallel_size": 1,
                "data_parallel_rpc_port": 9001,
                "kv-transfer-config": {"kv_connector": "AscendStoreConnector", "kv_port": "20001"},
            },
            "motor_nodemanger_config": {
                "api_config": {"pod_ip": "10.0.0.10", "node_manager_port": 1026},
                "endpoint_config": {"base_port": 10000},
                "basic_config": {
                    "job_name": "p-0",
                    "model_name": "qwen",
                    "parallel_config": {"tp_size": 2, "dp_size": 1},
                },
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {
                "tensor_parallel_size": 2,
                "data_parallel_size": 1,
                "data_parallel_rpc_port": 9050,
                "kv-transfer-config": {"kv_connector": "AscendStoreConnector", "kv_port": "20050"},
            },
            "motor_nodemanger_config": {
                "api_config": {"pod_ip": "10.0.0.10", "node_manager_port": 1099},
                "endpoint_config": {"base_port": 11000},
                "basic_config": {
                    "job_name": "d-default",
                    "model_name": "qwen",
                    "parallel_config": {"tp_size": 2, "dp_size": 1},
                },
            },
        },
    }
    if multi:
        user_cfg["motor_engine_prefill_config"]["engine_config"]["kv-transfer-config"] = {
            "kv_connector": "MultiConnector",
            "kv_connector_extra_config": {
                "connectors": [
                    {"kv_connector": "HiSparseConnector"},
                    {"kv_connector": "MooncakeConnectorV2", "kv_port": "20001"},
                ]
            },
        }
    cfg_path = tmp_path / "user_config.json"
    cfg_path.write_text(json.dumps(user_cfg), encoding="utf-8")
    env_payload = {
        "motor_engine_prefill_env": {"OLD_PREFILL_ONLY": "1"},
        "motor_engine_decode_env": {"NEW_DECODE_ONLY": "2"},
    }
    env_path = tmp_path / "env.json"
    env_raw = json.dumps(env_payload)
    env_path.write_text(env_raw, encoding="utf-8")

    env_overrides = {
        "JOB_NAME": "p-0",
        "ROLE": "prefill",
        "POD_IP": "10.0.0.10",
        "USER_CONFIG_PATH": str(cfg_path),
        "CONFIGMAP_PATH": str(tmp_path),
        "OLD_PREFILL_ONLY": "1",
    }
    with patch.dict("os.environ", env_overrides, clear=False):
        os.environ.pop("KUBERNETES_SERVICE_HOST", None)
        os.environ.pop("POD_NAMESPACE", None)
        cfg = NodeManagerConfig.from_json(str(cfg_path))
        with patch(
            "motor.node_manager.core.services.native_engine.service.get_backend", return_value=_recording_backend()
        ):
            daemon_inst = Daemon(cfg)

        daemon_inst._services[SERVICE_ENGINE].stop = MagicMock()
        daemon_inst._services[SERVICE_ENGINE].reconfigure = MagicMock()
        daemon_inst._engine_ft_manager = MagicMock()

        with (
            patch("motor.node_manager.core.daemon.HeartbeatManager") as mock_hb_cls,
            patch.object(daemon_inst, "_get_register_manager") as mock_rm_getter,
            patch("motor.node_manager.core.daemon.NodeManagerConfig.from_json") as mock_from_json,
        ):
            mock_rm = MagicMock()
            mock_rm.post_register_msg.return_value = True
            mock_rm_getter.return_value = mock_rm

            result = daemon_inst.switch_role(PDRole.ROLE_D, target_job_name="decode-sw-1", target_dp_rpc_port=9005)
            mock_from_json.assert_not_called()

        mock_hb_cls.return_value.freeze_heartbeat.assert_called_once()
        daemon_inst._services[SERVICE_ENGINE].stop.assert_called_once()
        mock_rm.apply_role_switch_config.assert_called_once()
        mock_rm.post_register_msg.assert_called_once()
        reconfigure_kwargs = daemon_inst._services[SERVICE_ENGINE].reconfigure.call_args.kwargs
        assert reconfigure_kwargs["kv_port"] == 20001
        assert reconfigure_kwargs["dp_rpc_port"] == 9005
        assert daemon_inst.config.basic_config.role == PDRole.ROLE_D
        assert daemon_inst.config.basic_config.job_name == "decode-sw-1"
        assert daemon_inst.config.api_config.node_manager_port == 1026
        assert daemon_inst.config.endpoint_config.base_port == 10000
        assert daemon_inst.config.endpoint_config.service_ports == ["10000"]
        assert result == {"status": "ok", "role": "decode", "job_name": "decode-sw-1", "dp_rpc_port": 9005}
        assert os.environ["ROLE"] == "decode"
        assert os.environ["JOB_NAME"] == "decode-sw-1"
        assert "OLD_PREFILL_ONLY" not in os.environ
        assert os.environ["NEW_DECODE_ONLY"] == "2"
        assert env_path.read_text(encoding="utf-8") == env_raw

        with pytest.raises(RoleSwitchInvalidStateError, match="unsupported target role"):
            daemon_inst.switch_role(PDRole.ROLE_U)


def test_drain_engines_waits_for_zero_active_or_times_out(daemon, endpoints):
    daemon._endpoints_info = [endpoints[0]]
    engine = daemon._services[SERVICE_ENGINE]
    engine.metrics_target = MagicMock(return_value="http://127.0.0.1:8000/metrics")
    engine.supervisor = MagicMock()
    engine.supervisor.probe_spec.return_value = None

    with (
        patch.object(Daemon, "_query_engine_active_requests", side_effect=[(1, 2), (0, 0)]),
        patch("motor.node_manager.core.daemon.time.sleep"),
    ):
        drained = daemon.drain_engines(10.0)
    assert drained == {"drained": True, "remaining_requests": 0}

    with (
        patch.object(Daemon, "_query_engine_active_requests", return_value=(2, 1)),
        patch("motor.node_manager.core.daemon.time.monotonic", side_effect=[0.0, 0.0, 2.0]),
        patch("motor.node_manager.core.daemon.time.sleep"),
    ):
        timed_out = daemon.drain_engines(1.0)
    assert timed_out == {"drained": False, "remaining_requests": 3}


def test_abnormal_rounds_are_independent_per_endpoint(daemon):
    daemon.config.basic_config.heartbeat_fault_report_threshold = 2
    daemon._last_endpoints_generation = 0
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as manager,
        patch.object(daemon, "_report_abnormal_engines") as report,
    ):
        hb = manager.return_value
        hb.endpoints_generation.return_value = 0
        hb.is_within_grace_period.return_value = False
        for normal, abnormal in [([1], [0]), ([0], [1]), ([1], [0]), ([0], [1])]:
            hb.normal_endpoint_ids.return_value = normal
            hb.abnormal_endpoint_ids.return_value = abnormal
            daemon._check_abnormal_endpoints()
        report.assert_not_called()
        daemon._check_abnormal_endpoints()
        report.assert_called_once_with([1])


def test_abnormal_endpoint_retries_next_round_until_accepted(daemon):
    daemon.config.basic_config.heartbeat_fault_report_threshold = 2
    daemon.config.fault_tolerance_config.enable_engine_relaunch = False
    daemon._last_endpoints_generation = 0
    daemon._seen_normal_endpoint_ids.add(0)
    with (
        patch("motor.node_manager.core.daemon.HeartbeatManager") as manager,
        patch.object(daemon, "_report_engine_death", side_effect=[False, True]) as report,
    ):
        hb = manager.return_value
        hb.endpoints_generation.return_value = 0
        hb.is_within_grace_period.return_value = False
        hb.normal_endpoint_ids.return_value = []
        hb.abnormal_endpoint_ids.return_value = [0]
        for expected_calls in (0, 1, 2, 2):
            daemon._check_abnormal_endpoints()
            assert report.call_count == expected_calls
