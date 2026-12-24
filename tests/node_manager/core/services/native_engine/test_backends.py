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
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from motor.common.resources.instance import PDRole
from motor.config.endpoint import DeployConfig, EndpointConfig, EngineConfig, ModelConfig, ParallelConfig
from motor.config.endpoint import HealthCheckConfig
from motor.config.tls_config import TLSConfig
from motor.node_manager.core.services.native_engine.backends.base import build_endpoint_config
from motor.node_manager.core.services.native_engine.backends.sglang.backend import (
    SGLANG_ZBAL_BOOTSTRAP_PORT,
    SGLANG_ZBAL_BOOTSTRAP_URL_ENV,
    SGLangBackend,
)
from motor.node_manager.core.services.native_engine.backends.vllm import backend as vllm_backend
from motor.node_manager.core.services.native_engine.backends.vllm.backend import VllmBackend
from motor.node_manager.core.services.native_engine.factory import get_backend, get_health_check
from motor.node_manager.core.services.native_engine.health_check.base import EngineHealthCheck
from motor.node_manager.core.services.native_engine.models import LaunchContext, RuntimeState
from motor.node_manager.core.services.native_engine.supervisor import ProcessSupervisor


def _context(
    *,
    role: PDRole = PDRole.ROLE_P,
    headless: bool = False,
    dp_rank: int = 2,
    environment: dict | None = None,
    snapshot_metadata: str | None = None,
    master_dp_ip: str | None = "10.0.0.1",
    engine_config_overrides: dict | None = None,
) -> LaunchContext:
    return LaunchContext(
        role=role,
        instance_id=7,
        dp_rank=dp_rank,
        node_rank=1,
        host="10.0.0.2",
        business_port=8002,
        config_path="/config/user_config.json",
        master_dp_ip=master_dp_ip,
        kv_port=5002,
        lookup_rpc_port=6002,
        dp_rpc_port=7002,
        d2d_peer_ips=("10.0.0.3",),
        environment=environment or {"VLLM_HOST_IP": "10.0.0.2"},
        headless=headless,
        snapshot_metadata=snapshot_metadata,
        engine_config_overrides=engine_config_overrides or {},
    )


def _endpoint(
    *,
    engine_type: str,
    role: str,
    connector: str | None = None,
    enable_virtual_inference: bool = False,
    npu_usage_threshold: int = 3,
):
    engine_config = {}
    if connector is not None:
        engine_config["kv_transfer_config"] = {"kv_connector": connector}
    return SimpleNamespace(
        engine_type=engine_type,
        role=role,
        snapshot_metadata=None,
        deploy_config=SimpleNamespace(
            engine_config=engine_config,
            dispatch_profile=None,
            health_check_config=SimpleNamespace(
                health_collector_timeout=5,
                health_collector_timeout_retry_attempts=3,
                startup_timeout=1800,
                enable_virtual_inference=enable_virtual_inference,
                npu_usage_threshold=npu_usage_threshold,
            ),
            infer_tls_config=None,
        ),
    )


def _prepare_with_config(backend, context, endpoint):
    native_config = MagicMock()
    native_config.get_cli_args.return_value = ["--model", "/models/glm-test", "--port", "8002"]
    with (
        patch(
            "motor.node_manager.core.services.native_engine.backends.base.build_endpoint_config", return_value=endpoint
        ),
        patch("motor.node_manager.core.services.native_engine.config_factory.ConfigFactory") as factory,
    ):
        factory.return_value.build_cli_config.return_value = native_config
        return backend.prepare(context)


def _build_with_config(backend, context, endpoint):
    return _prepare_with_config(backend, context, endpoint).command


def test_vllm_backend_builds_native_command_and_preserves_environment():
    context = _context()
    spec = _build_with_config(
        VllmBackend(),
        context,
        _endpoint(engine_type="vllm", role="prefill", connector="MooncakeConnectorV1"),
    )

    assert spec.argv == ("vllm", "serve", "--model", "/models/glm-test", "--port", "8002")
    assert dict(spec.env) == {"VLLM_HOST_IP": "10.0.0.2"}
    assert "engine_server" not in spec.argv


def test_backend_prepares_command_and_probe_from_one_endpoint_config():
    context = _context()
    endpoint = _endpoint(engine_type="vllm", role="prefill", connector="MooncakeConnectorV1")
    native_config = MagicMock()
    native_config.get_cli_args.return_value = ["--model", "/models/glm-test"]

    with (
        patch(
            "motor.node_manager.core.services.native_engine.backends.base.build_endpoint_config",
            return_value=endpoint,
        ) as build_endpoint,
        patch("motor.node_manager.core.services.native_engine.config_factory.ConfigFactory") as factory,
    ):
        factory.return_value.build_cli_config.return_value = native_config
        launch_spec = VllmBackend().prepare(context)

    build_endpoint.assert_called_once_with(context, "vllm")
    assert launch_spec.command.argv == ("vllm", "serve", "--model", "/models/glm-test")
    assert not launch_spec.probe.snapshot
    native_config.get_cli_args.assert_called_once_with()


@pytest.mark.parametrize(
    "connector",
    ["MooncakeConnectorV1", "MooncakeConnectorV2", "MooncakeHybridConnector", "NixlConnector"],
)
def test_vllm_backend_accepts_frozen_handoff_connector_whitelist(connector):
    context = _context()

    spec = _build_with_config(
        VllmBackend(),
        context,
        _endpoint(engine_type="vllm", role="prefill", connector=connector),
    )

    assert spec.argv[:2] == ("vllm", "serve")


def test_vllm_backend_accepts_multi_connector_with_handoff_transport():
    context = _context()
    endpoint = _endpoint(engine_type="vllm", role="prefill", connector="MooncakeConnectorV1")
    endpoint.deploy_config.engine_config = {
        "kv_transfer_config": {
            "kv_connector": "MultiConnector",
            "kv_connector_extra_config": {
                "connectors": [
                    {"kv_connector": "NixlConnector"},
                    {"kv_connector": "AscendStoreConnector"},
                ]
            },
        }
    }

    spec = _build_with_config(VllmBackend(), context, endpoint)

    assert spec.argv[:2] == ("vllm", "serve")


@pytest.mark.parametrize(
    "connector,profile",
    [
        ("UnknownConnector", "unknown"),
    ],
)
def test_vllm_backend_rejects_non_handoff_pd_connector(connector, profile):
    context = _context()
    endpoint = _endpoint(engine_type="vllm", role="prefill", connector=connector)

    with (
        patch(
            "motor.node_manager.core.services.native_engine.backends.base.build_endpoint_config", return_value=endpoint
        ),
        pytest.raises(ValueError, match=rf"resolved dispatch profile is {profile}"),
    ):
        VllmBackend().prepare(context)


def test_vllm_backend_accepts_layerwise_connector():
    context = _context()
    spec = _build_with_config(
        VllmBackend(),
        context,
        _endpoint(engine_type="vllm", role="prefill", connector="MooncakeLayerwiseConnector"),
    )
    assert spec.argv[:2] == ("vllm", "serve")


def test_vllm_backend_accepts_explicit_trigger_profile():
    context = _context()
    endpoint = _endpoint(
        engine_type="vllm",
        role="prefill",
        connector="MooncakeConnectorV1",
    )
    endpoint.deploy_config.dispatch_profile = "trigger"

    spec = _build_with_config(VllmBackend(), context, endpoint)
    assert spec.argv[:2] == ("vllm", "serve")


def test_vllm_backend_allows_union_without_kv_connector():
    context = _context(role=PDRole.ROLE_U)

    spec = _build_with_config(
        VllmBackend(),
        context,
        _endpoint(engine_type="vllm", role="union"),
    )

    assert spec.argv[:2] == ("vllm", "serve")


def test_sglang_backend_builds_native_module_command():
    context = _context(role=PDRole.ROLE_D)

    spec = _build_with_config(
        SGLangBackend(),
        context,
        _endpoint(engine_type="sglang", role="decode"),
    )

    assert spec.argv[:3] == ("python3", "-m", "sglang.launch_server")
    assert "engine_server" not in spec.argv


def test_sglang_backend_rejects_encode_before_loading_config():
    context = _context(role=PDRole.ROLE_E)

    with (
        patch("motor.node_manager.core.services.native_engine.backends.base.build_endpoint_config") as build_endpoint,
        pytest.raises(ValueError, match="SGLang encode role is not supported"),
    ):
        SGLangBackend().prepare(context)

    build_endpoint.assert_not_called()


# ------------------------------------------------------------------
# SGLang generative health endpoint switch
# ------------------------------------------------------------------


def _sglang_prepare(*, dp_rank: int = 0, headless: bool = False, env=None, master_dp_ip: str | None = "10.0.0.1"):
    context = _context(
        role=PDRole.ROLE_D,
        dp_rank=dp_rank,
        headless=headless,
        environment=env,
        master_dp_ip=master_dp_ip,
    )
    endpoint = _endpoint(engine_type="sglang", role="decode")
    return _prepare_with_config(SGLangBackend(), context, endpoint)


@pytest.mark.parametrize(
    "dp_rank, headless",
    [
        (0, False),
        (1, False),
        (0, True),
    ],
    ids=["dp0", "non_dp0", "headless"],
)
def test_sglang_backend_generation_env_always_true(dp_rank, headless):
    """Motor never runs virtual inference for SGLang: the generative /health
    switch is always pinned to true regardless of DP rank or headless.
    """
    spec = _sglang_prepare(dp_rank=dp_rank, headless=headless)

    assert spec.command.env["SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION"] == "true"


def test_sglang_backend_overrides_external_generation_env():
    """The generative /health switch is pinned true, overriding any external value."""
    external_env = {"VLLM_HOST_IP": "10.0.0.2", "SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION": "false"}
    spec = _sglang_prepare(env=external_env)

    assert spec.command.env["SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION"] == "true"
    assert spec.command.env["VLLM_HOST_IP"] == "10.0.0.2"


def test_sglang_generation_env_true_even_with_non_error_log_level():
    """Log-level gate is vLLM-only; SGLang generative /health stays forced on."""
    spec = _sglang_prepare(env={"ASCEND_GLOBAL_LOG_LEVEL": "1"})

    assert spec.command.env["SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION"] == "true"
    assert not spec.probe.snapshot


def test_sglang_backend_probe_stays_lightweight_health():
    spec = _sglang_prepare()

    assert not spec.probe.snapshot


def test_sglang_backend_pins_generation_env_when_deploy_config_missing():
    """Generative /health must stay pinned even if a stub/base path omits deploy_config."""
    from motor.node_manager.core.services.native_engine.models import CommandSpec, LaunchSpec, ProbeSpec

    context = _context(role=PDRole.ROLE_D, dp_rank=0)
    base_spec = LaunchSpec(
        command=CommandSpec(
            argv=("python3", "-m", "sglang.launch_server"),
            env={"SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION": "false", "KEEP": "1"},
        ),
        probe=ProbeSpec(timeout_seconds=5.0, startup_timeout_seconds=1800.0),
        deploy_config=None,
    )
    backend = SGLangBackend()
    with patch(
        "motor.node_manager.core.services.native_engine.backends.base.BaseNativeEngineBackend.prepare",
        return_value=base_spec,
    ):
        spec = backend.prepare(context)

    assert spec.deploy_config is None
    assert spec.command.env["SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION"] == "true"
    assert spec.command.env["KEEP"] == "1"
    assert not spec.probe.snapshot


# ------------------------------------------------------------------
# SGLang ZBAL bootstrap URL (PP rendezvous)
# ------------------------------------------------------------------


def test_sglang_backend_injects_zbal_bootstrap_url_from_master_dp_ip():
    """PP ranks must rendezvous on Controller master_dp_ip, not each pod POD_IP."""
    spec = _sglang_prepare(master_dp_ip="192.168.1.100")

    assert spec.command.env[SGLANG_ZBAL_BOOTSTRAP_URL_ENV] == f"tcp://192.168.1.100:{SGLANG_ZBAL_BOOTSTRAP_PORT}"


def test_sglang_backend_overrides_static_zbal_bootstrap_url():
    """Static env.json POD_IP value must not win over Controller master_dp_ip."""
    external_env = {
        "VLLM_HOST_IP": "10.0.0.2",
        SGLANG_ZBAL_BOOTSTRAP_URL_ENV: "tcp://10.0.0.2:24691",
    }
    spec = _sglang_prepare(env=external_env, master_dp_ip="192.168.1.100")

    assert spec.command.env[SGLANG_ZBAL_BOOTSTRAP_URL_ENV] == "tcp://192.168.1.100:24691"


def test_sglang_backend_skips_zbal_bootstrap_url_without_master_dp_ip():
    external_env = {SGLANG_ZBAL_BOOTSTRAP_URL_ENV: "tcp://10.0.0.2:24691"}
    spec = _sglang_prepare(env=external_env, master_dp_ip=None)

    assert spec.command.env[SGLANG_ZBAL_BOOTSTRAP_URL_ENV] == "tcp://10.0.0.2:24691"


def test_vllm_backend_does_not_inject_sglang_zbal_bootstrap_url():
    """ZBAL bootstrap is SGLang-only; vLLM must not inherit this env."""
    context = _context(role=PDRole.ROLE_P, master_dp_ip="192.168.1.100")
    spec = _prepare_with_config(
        VllmBackend(),
        context,
        _endpoint(engine_type="vllm", role="prefill", connector="MooncakeConnectorV1"),
    )

    assert SGLANG_ZBAL_BOOTSTRAP_URL_ENV not in spec.command.env


@pytest.mark.parametrize("factory", [get_backend, get_health_check])
def test_factory_rejects_unknown_engine(factory):
    with pytest.raises(ValueError, match="Unsupported engine type"):
        factory("unknown")


@pytest.mark.parametrize("factory", [get_backend, get_health_check])
@pytest.mark.parametrize("engine", ["vllm", "sglang"])
def test_factory_creates_new_instance_per_call(factory, engine):
    first = factory(f" {engine.upper()} ")
    second = factory(engine)
    assert type(first) is type(second)
    assert first is not second


def testbuild_endpoint_config_maps_launch_context_without_cli_globals():
    context = _context()

    with (
        patch.object(EndpointConfig, "validate") as validate,
        patch.object(EndpointConfig, "load_deploy_config") as load_deploy_config,
    ):
        endpoint_config = build_endpoint_config(context, "vllm")

    validate.assert_called_once_with()
    load_deploy_config.assert_called_once_with()
    assert endpoint_config.role == "prefill"
    assert endpoint_config.dp_rank == 2
    assert endpoint_config.node_rank == 1
    assert endpoint_config.d2d_peer_ips == "10.0.0.3"


@pytest.mark.parametrize(
    ("snapshot_metadata", "expected_enable_auto_checkpoint"),
    [
        ("/snapshot/metadata.json", True),
        (None, False),
    ],
)
def test_build_endpoint_config_enables_auto_checkpoint_from_snapshot_metadata(
    snapshot_metadata, expected_enable_auto_checkpoint
):
    context = _context(snapshot_metadata=snapshot_metadata)

    with (
        patch.object(EndpointConfig, "validate"),
        patch.object(EndpointConfig, "load_deploy_config"),
    ):
        endpoint_config = build_endpoint_config(context, "vllm")

    assert endpoint_config.snapshot_metadata == snapshot_metadata
    assert endpoint_config.enable_auto_checkpoint is expected_enable_auto_checkpoint


def _build_config_with_overrides(native_config, overrides):
    engine_config = EngineConfig.from_dict(native_config)

    def load_deploy_config(endpoint_config):
        endpoint_config.deploy_config = SimpleNamespace(engine_config=engine_config)

    with (
        patch.object(EndpointConfig, "validate"),
        patch.object(EndpointConfig, "load_deploy_config", autospec=True, side_effect=load_deploy_config),
    ):
        return build_endpoint_config(_context(engine_config_overrides=overrides), "vllm")


def test_build_endpoint_config_merges_graph_reuse_overrides_without_losing_user_settings():
    endpoint_config = _build_config_with_overrides(
        {
            "enforce-eager": True,
            "compilation-config": {"cudagraph_mode": "FULL_AND_PIECEWISE", "level": 2},
            "additional-config": {
                "custom_option": "keep",
                "ascend_compilation_config": {"enable_npugraph_ex": False, "enable_static_kernel": False},
            },
        },
        {
            "enforce_eager": False,
            "compilation_config": {"cudagraph_mode": "FULL"},
            "additional_config": {"ascend_compilation_config": {"enable_npugraph_ex": True}},
        },
    )
    merged = endpoint_config.deploy_config.engine_config.configs
    assert merged["enforce_eager"] is False
    assert merged["compilation_config"] == {"cudagraph_mode": "FULL", "level": 2}
    assert merged["additional_config"]["custom_option"] == "keep"
    assert merged["additional_config"]["ascend_compilation_config"] == {
        "enable_npugraph_ex": True,
        "enable_static_kernel": False,
    }


def test_build_endpoint_config_rejects_non_object_native_config_required_for_graph_reuse():
    with pytest.raises(ValueError, match="engine_config.compilation_config must be an object"):
        _build_config_with_overrides(
            {"compilation_config": "invalid"},
            {"compilation_config": {"cudagraph_mode": "FULL"}},
        )


def test_backend_builds_native_health_probe_from_engine_config():
    context = _context()
    tls_config = TLSConfig(enable_tls=True, ca_file="/certs/ca.crt")
    endpoint = _endpoint(engine_type="vllm", role="prefill", connector="MooncakeConnectorV1")
    endpoint.deploy_config.health_check_config = SimpleNamespace(
        health_collector_timeout=7,
        health_collector_timeout_retry_attempts=4,
        startup_timeout=900,
    )
    endpoint.deploy_config.infer_tls_config = tls_config

    probe = _prepare_with_config(VllmBackend(), context, endpoint).probe

    assert not probe.snapshot
    assert probe.timeout_seconds == 7
    assert probe.max_attempts == 4
    assert probe.startup_timeout_seconds == 900
    assert probe.tls_config is tls_config
    assert probe.process_only is False


def test_vllm_backend_uses_snapshot_health_probe():
    context = _context(snapshot_metadata="/snapshot/metadata.json")
    endpoint = _endpoint(
        engine_type="vllm",
        role="prefill",
        connector="MooncakeConnectorV1",
    )
    endpoint.snapshot_metadata = context.snapshot_metadata
    endpoint.deploy_config.health_check_config = HealthCheckConfig(
        enable_virtual_inference=True, use_native_health_generate=True
    )

    probe = _prepare_with_config(VllmBackend(), context, endpoint).probe

    assert probe.snapshot
    assert get_health_check("vllm").heartbeat_path(probe) == "/snapshot/health"


def test_headless_backend_uses_process_only_probe():
    context = _context(headless=True)
    endpoint = _endpoint(engine_type="vllm", role="prefill", connector="MooncakeConnectorV1")
    endpoint.deploy_config.health_check_config = HealthCheckConfig(
        enable_virtual_inference=True, use_native_health_generate=True
    )
    launch = _prepare_with_config(VllmBackend(), context, endpoint)
    assert launch.probe.process_only
    checks = get_health_check("vllm")
    checks.configure([(context, launch)])
    assert not checks._generation_check_specs


@pytest.fixture
def supported_vllm_logs(monkeypatch):
    versions = MagicMock(return_value={"vllm": "0.33.0", "vllm-ascend": "0.33.0"})
    monkeypatch.setattr(vllm_backend, "read_engine_versions", versions)
    return versions


def _prepare_log_config(native_config, environment):
    def load_deploy_config(endpoint):
        endpoint.deploy_config = DeployConfig(
            engine_type="vllm",
            model_config=ModelConfig("test", "/weights", 0.8, ParallelConfig(), ParallelConfig(), ParallelConfig()),
            engine_config=EngineConfig.from_dict(native_config),
            mgmt_tls_config=None,
            infer_tls_config=None,
        )

    with (
        patch.object(EndpointConfig, "validate"),
        patch.object(EndpointConfig, "load_deploy_config", autospec=True, side_effect=load_deploy_config),
    ):
        return VllmBackend().prepare(_context(role=PDRole.ROLE_U, environment=environment))


@pytest.mark.parametrize(
    "explicit_paths", [{}, {"ascend_log_path": "/user/logs", "runtime_config_path": "/config.json"}]
)
def test_vllm_backend_serializes_default_and_explicit_log_paths(supported_vllm_logs, explicit_paths):
    root = "/logs/unit/vllm/endpoint-1"
    environment = {"SERVICE_ENGINE_LOG_PATH": root, "ASCEND_WORK_PATH": "/work", "VLLM_CACHE_ROOT": "/cache"}
    watchdog = {"dump_dir": "/user/stacks", "timeout": 60}
    configured = {"additional_config": explicit_paths, "watchdog_config": watchdog}
    spec = _prepare_log_config(configured, environment)
    argv = spec.command.argv
    assert argv[:2] == ("vllm", "serve")
    assert argv.count("--additional-config") == 1
    assert not any(argument.startswith("--additional-config.") for argument in argv)
    assert json.loads(argv[argv.index("--additional-config") + 1]) == {
        "ascend_log_path": root + "/vllm_ascend",
        "runtime_config_path": root + "/runtime/config/runtime_config.json",
        "runtime_report_dir": root + "/runtime/report",
        "runtime_dump_dir": root + "/runtime/kv_cache",
        **explicit_paths,
    }
    assert json.loads(argv[argv.index("--watchdog-config") + 1]) == watchdog
    assert dict(spec.command.env) == environment


def test_vllm_backend_omits_unsupported_options_from_cli(monkeypatch):
    monkeypatch.setattr(vllm_backend, "read_engine_versions", lambda: {"vllm": "0.30.0", "vllm-ascend": "0.11.0rc1"})
    configured = {
        "additional_config": {"runtime_report_dir": "/outside", "unrelated": "keep"},
        "watchdog_config.dump_dir": "/outside",
    }
    argv = _prepare_log_config(configured, {"SERVICE_ENGINE_LOG_PATH": "/logs/unit/vllm"}).command.argv
    assert json.loads(argv[argv.index("--additional-config") + 1]) == {
        "unrelated": "keep",
        "ascend_log_path": "/logs/unit/vllm/vllm_ascend",
    }
    assert not any(argument.startswith("--watchdog-config") for argument in argv)


@pytest.mark.parametrize("engine_root", [None, ""])
def test_vllm_without_engine_log_root_preserves_native_options(engine_root, supported_vllm_logs):
    environment = {} if engine_root is None else {"SERVICE_ENGINE_LOG_PATH": engine_root}
    configured = {
        "additional_config": {"ascend_log_path": "/previous/logs", "runtime_report_dir": "/previous/reports"},
        "watchdog_config": {"dump_dir": "/previous/watchdog"},
    }
    argv = _prepare_log_config(configured, environment).command.argv
    assert json.loads(argv[argv.index("--additional-config") + 1]) == configured["additional_config"]
    assert json.loads(argv[argv.index("--watchdog-config") + 1]) == configured["watchdog_config"]
    supported_vllm_logs.assert_not_called()


@pytest.mark.parametrize(
    "engine_root,profiler_path",
    [
        ("/logs/unit/sglang", None),
        ("/logs/unit/sglang", ""),
        ("/logs/unit/sglang", "/previous/profile"),
        (None, "/previous/profile"),
    ],
)
def test_sglang_profiler_defaults_and_explicit_paths(engine_root, profiler_path):
    environment = {"KEEP": "1"}
    if engine_root is not None:
        environment["SERVICE_ENGINE_LOG_PATH"] = engine_root
    if profiler_path is not None:
        environment["SGLANG_TORCH_PROFILER_DIR"] = profiler_path
    before = dict(environment)
    spec = _sglang_prepare(env=environment)
    assert spec.command.env["SGLANG_TORCH_PROFILER_DIR"] == (profiler_path or engine_root + "/profile")
    assert environment == before


@pytest.mark.parametrize(
    "engine_root,profiler_path",
    [("relative", "/profile"), ("/logs/../unit", "/profile"), ("/logs/unit", "relative/profile")],
)
def test_sglang_rejects_invalid_log_paths(engine_root, profiler_path):
    with pytest.raises(ValueError, match="SERVICE_ENGINE_LOG_PATH|SGLANG_TORCH_PROFILER_DIR"):
        _sglang_prepare(env={"SERVICE_ENGINE_LOG_PATH": engine_root, "SGLANG_TORCH_PROFILER_DIR": profiler_path})


def test_native_generation_flag_requires_explicit_boolean():
    assert not HealthCheckConfig().use_native_health_generate
    assert HealthCheckConfig().health_generate_grace_seconds == 120.0
    assert HealthCheckConfig(health_generate_grace_seconds=0).health_generate_grace_seconds == 0
    for invalid in (True, -1, float("inf"), float("nan"), "120"):
        with pytest.raises(ValueError, match="health_generate_grace_seconds"):
            HealthCheckConfig(health_generate_grace_seconds=invalid)
    with pytest.raises(ValueError, match="use_native_health_generate"):
        HealthCheckConfig.from_dict({"use_native_health_generate": "false"})


@pytest.mark.parametrize("engine", ["sglang", "vllm"])
def test_backend_heartbeat_and_generation_share_only_sglang_request(engine):
    context = _context(role=PDRole.ROLE_D, dp_rank=0)
    endpoint = _endpoint(engine_type=engine, role="decode", connector="MooncakeConnectorV1")
    endpoint.deploy_config.health_check_config = HealthCheckConfig(
        enable_virtual_inference=True, use_native_health_generate=True
    )
    backend = get_backend(engine)
    assert not hasattr(backend, "health_check")
    health_check = get_health_check(engine)
    assert isinstance(health_check, EngineHealthCheck)
    launch = _prepare_with_config(backend, context, endpoint)
    supervisor = ProcessSupervisor(health_check)
    with (
        patch("motor.node_manager.core.services.native_engine.supervisor.subprocess.Popen") as popen,
        patch("motor.node_manager.core.services.native_engine.supervisor.SafeHTTPSClient") as http,
        patch(
            "motor.node_manager.core.services.native_engine.health_check.vllm.health_check.NativeGenerationMonitor"
        ) as native,
    ):
        popen.return_value.poll.return_value = None
        native.return_value.spec = SimpleNamespace(
            instance_id=context.instance_id, endpoint_id=0, host=context.host, port=context.business_port
        )
        native.return_value.is_abnormal.return_value = False
        supervisor.start(0, launch.command, launch.probe)
        health_check.configure([(context, launch)])
        native.return_value.start.assert_not_called()
        assert (
            supervisor.runtime_state(0, context.host, context.business_port, context.instance_id) == RuntimeState.READY
        )
        http.return_value.__enter__.return_value.do_get.assert_called_once_with("/health")
        if engine == "sglang":
            native.assert_not_called()
            assert launch.command.env["SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION"] == "true"
        else:
            native.return_value.start.assert_called_once()
