# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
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
from unittest.mock import patch

import pytest

from motor.config.endpoint import DeployConfig, EndpointConfig, EngineConfig, ModelConfig, ParallelConfig
from motor.node_manager.core.services.native_engine.backends.vllm.config import VLLMConfig, _supports_enable_scale_out

MODULE = "motor.node_manager.core.services.native_engine.backends.vllm.config"


def _make_endpoint_config(
    nnodes=1,
    master_port=None,
    node_rank=0,
    master_dp_ip="192.168.1.1",
    dp_size=1,
    tp_size=4,
    pcp_size=1,
    render_enabled=False,
):
    """Build an EndpointConfig with minimal fields for testing _flatten_config."""
    engine_cfg = {
        "tensor_parallel_size": tp_size,
        "data_parallel_size": dp_size,
    }
    if nnodes > 1:
        engine_cfg["nnodes"] = nnodes
    if master_port is not None:
        engine_cfg["master_port"] = master_port

    deploy_config = DeployConfig(
        engine_type="vllm",
        model_config=ModelConfig(
            model_name="test",
            model_path="/path/to/model",
            npu_mem_utils=0.9,
            encode_parallel_config=ParallelConfig(),
            prefill_parallel_config=ParallelConfig(dp_size=dp_size, tp_size=tp_size, pcp_size=pcp_size),
            decode_parallel_config=ParallelConfig(dp_size=dp_size, tp_size=tp_size),
        ),
        engine_config=EngineConfig.from_dict(engine_cfg),
        mgmt_tls_config=None,
        infer_tls_config=None,
        render_enabled=render_enabled,
    )
    return EndpointConfig(
        deploy_config=deploy_config,
        host="127.0.0.1",
        port=8000,
        role="union",
        node_rank=node_rank,
        master_dp_ip=master_dp_ip,
        dp_rank=0,
    )


def _set_min_kv_transfer_config(endpoint_config: EndpointConfig) -> None:
    endpoint_config.deploy_config.engine_config.set(
        "kv_transfer_config",
        {
            "kv_connector": "MooncakeLayerwiseConnector",
            "kv_port": "30001",
            "kv_connector_extra_config": {},
        },
    )


def test_no_pcp_params_when_nnodes_is_one():
    """When nnodes=1, no PCP params should be added."""
    endpoint_config = _make_endpoint_config(nnodes=1)
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert "node_rank" not in flattened
    assert "master_addr" not in flattened
    assert "headless" not in flattened


def test_snapshot_config_enables_auto_checkpoint_for_vllm_cli():
    endpoint_config = _make_endpoint_config()
    endpoint_config.snapshot_metadata = "/snapshot/metadata.json"
    endpoint_config.enable_auto_checkpoint = True

    flattened = VLLMConfig(endpoint_config=endpoint_config)._flatten_config()

    assert flattened["snapshot_config"] == {
        "snapshot_metadata": "/snapshot/metadata.json",
        "enable_auto_checkpoint": True,
    }


def test_no_pcp_params_when_nnodes_gt_1_but_no_master_port():
    """When nnodes > 1 but master_port is missing, no PCP params added."""
    endpoint_config = _make_endpoint_config(nnodes=2, master_port=None)
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert "node_rank" not in flattened
    assert "master_addr" not in flattened
    assert "headless" not in flattened


def test_pcp_params_added_for_master_node():
    """Master node (node_rank=0) gets node_rank and master_addr but NOT headless."""
    endpoint_config = _make_endpoint_config(
        nnodes=2,
        master_port=7001,
        node_rank=0,
        master_dp_ip="10.0.0.1",
    )
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("nnodes") == 2
    assert flattened.get("master_port") == 7001
    assert flattened.get("node_rank") == 0
    assert flattened.get("master_addr") == "10.0.0.1"
    assert "headless" not in flattened


def test_pcp_params_added_for_slave_node():
    """Slave node (node_rank > 0) gets node_rank, master_addr, AND headless."""
    endpoint_config = _make_endpoint_config(
        nnodes=2,
        master_port=7001,
        node_rank=1,
        master_dp_ip="10.0.0.1",
    )
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("nnodes") == 2
    assert flattened.get("master_port") == 7001
    assert flattened.get("node_rank") == 1
    assert flattened.get("master_addr") == "10.0.0.1"
    assert flattened.get("headless") is True


def test_pcp_params_engine_config_takes_precedence():
    """Engine_config values for nnodes/master_port take precedence."""
    endpoint_config = _make_endpoint_config(
        nnodes=3,
        master_port=6001,
        node_rank=0,
    )
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("nnodes") == 3
    assert flattened.get("master_port") == 6001
    assert flattened.get("node_rank") == 0


def test_pcp_params_added_when_nnodes_is_string():
    """When nnodes is a string, int() conversion makes it work."""
    endpoint_config = _make_endpoint_config(nnodes=1, master_port=7001)
    endpoint_config.deploy_config.engine_config.set("nnodes", "2")
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    # nnodes="2" → int("2")=2 > 1 → PCP active
    assert flattened.get("node_rank") == 0
    assert flattened.get("master_addr") == "192.168.1.1"
    assert "headless" not in flattened


def test_master_dp_ip_none_handled_gracefully():
    """When master_dp_ip is None, master_addr should not be set."""
    endpoint_config = _make_endpoint_config(
        nnodes=2,
        master_port=7001,
        node_rank=0,
        master_dp_ip=None,
    )
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("node_rank") == 0
    assert "master_addr" not in flattened
    assert "headless" not in flattened


def test_pcp_params_with_master_port_dash_variant():
    """PCP detection works with master-port (dash) in engine_config."""
    endpoint_config = _make_endpoint_config(
        nnodes=2,
        master_port=None,
        node_rank=0,
    )
    # Simulate user writing "master-port" (vLLM native style) instead of "master_port"
    endpoint_config.deploy_config.engine_config.set("master-port", 7001)
    endpoint_config.deploy_config.engine_config.configs.pop("master_port", None)
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("node_rank") == 0
    assert flattened.get("master_addr") == "192.168.1.1"
    assert "headless" not in flattened


# --- UCM store connector (MultiConnector[Mooncake, UCM]) ---------------------------------

_UCM_INLINE = {
    "ucm_connectors": [
        {
            "ucm_connector_name": "UcmPipelineStore",
            "ucm_connector_config": {
                "store_pipeline": "Cache|Posix",
                "storage_backends": "/mnt/ucm",
            },
        }
    ],
    "enable_event_sync": True,
    "use_layerwise": True,
}


def _make_prefill_with_store(store_connector: dict, role: str = "prefill") -> VLLMConfig:
    """VLLMConfig whose kv_transfer_config is MultiConnector[Mooncake, store]."""
    endpoint_config = _make_endpoint_config(dp_size=1, tp_size=4)
    endpoint_config.role = role
    endpoint_config.deploy_config.engine_config.set(
        "kv_transfer_config",
        {
            "kv_connector": "MultiConnector",
            "kv_connector_extra_config": {
                "connectors": [
                    {"kv_connector": "MooncakeConnectorV1", "kv_port": "20001", "kv_connector_extra_config": {}},
                    store_connector,
                ]
            },
        },
    )
    return VLLMConfig(endpoint_config=endpoint_config)


def _ucm_store() -> dict:
    return {
        "kv_connector": "UCMConnector",
        "kv_role": "kv_both",
        "kv_connector_module_path": "ucm.integration.vllm.ucm_connector",
        "kv_connector_extra_config": json.loads(json.dumps(_UCM_INLINE)),  # deep copy
    }


def test_ucm_store_keeps_kv_both_and_injects_no_port():
    """UCM connectors[1] must stay kv_both and receive no rpc/lookup port."""
    config = _make_prefill_with_store(_ucm_store())
    config.initialize()
    store = json.loads(config.kv_transfer_config)["kv_connector_extra_config"]["connectors"][1]

    assert store["kv_role"] == "kv_both"
    assert store["kv_connector_module_path"] == "ucm.integration.vllm.ucm_connector"
    extra = store["kv_connector_extra_config"]
    assert "lookup_rpc_port" not in extra
    assert "mooncake_rpc_port" not in extra


def test_ucm_store_inline_config_not_polluted():
    """The inline UCM config must pass through verbatim, with no injected keys."""
    config = _make_prefill_with_store(_ucm_store())
    config.initialize()
    extra = json.loads(config.kv_transfer_config)["kv_connector_extra_config"]["connectors"][1][
        "kv_connector_extra_config"
    ]

    assert extra["ucm_connectors"][0]["ucm_connector_name"] == "UcmPipelineStore"
    assert extra["enable_event_sync"] is True
    assert set(extra.keys()) == {"ucm_connectors", "enable_event_sync", "use_layerwise"}


def test_ascend_store_still_gets_lookup_rpc_port():
    """Regression: AscendStore path is unchanged (kv_role producer + lookup_rpc_port)."""
    config = _make_prefill_with_store({"kv_connector": "AscendStoreConnector", "kv_connector_extra_config": {}})
    config.initialize()
    store = json.loads(config.kv_transfer_config)["kv_connector_extra_config"]["connectors"][1]

    assert store["kv_role"] == "kv_producer"
    assert store["kv_connector_extra_config"]["lookup_rpc_port"] == str(config.endpoint_config.instance_id)


def _preempt_offload_store() -> dict:
    return {
        "kv_connector": "PreemptOffloadConnector",
        "kv_role": "kv_consumer",
        "kv_connector_extra_config": {"cpu_bytes_to_use_per_rank": 4294967296},
    }


@pytest.mark.parametrize(("role", "expected_kv_role"), [("prefill", "kv_producer"), ("decode", "kv_consumer")])
def test_preempt_offload_store_starts_without_port_injection(role, expected_kv_role):
    """PreemptOffloadConnector as the store must start instead of raising 'is not supported'."""
    config = _make_prefill_with_store(_preempt_offload_store(), role=role)
    config.initialize()
    store = json.loads(config.kv_transfer_config)["kv_connector_extra_config"]["connectors"][1]

    assert store["kv_role"] == expected_kv_role
    extra = store["kv_connector_extra_config"]
    assert extra == {"cpu_bytes_to_use_per_rank": 4294967296}
    assert "lookup_rpc_port" not in extra
    assert "mooncake_rpc_port" not in extra


def test_unknown_connector_is_preserved():
    connector = {"kv_connector": "NotARealStore", "kv_connector_extra_config": {"custom": 1}}
    config = _make_prefill_with_store(connector)
    config.initialize()
    children = json.loads(config.kv_transfer_config)["kv_connector_extra_config"]["connectors"]
    assert children[1] == connector


def test_standalone_ucm_connector_rejected_in_prefill():
    """A top-level standalone UCMConnector (not wrapped in MultiConnector) must fail loud in
    prefill/decode roles instead of silently getting mooncake-style prefill/decode keys
    injected into its inline config.
    """
    endpoint_config = _make_endpoint_config(dp_size=1, tp_size=4)
    endpoint_config.role = "prefill"
    endpoint_config.deploy_config.engine_config.set(
        "kv_transfer_config",
        {
            "kv_connector": "UCMConnector",
            "kv_role": "kv_both",
            "kv_connector_module_path": "ucm.integration.vllm.ucm_connector",
            "kv_connector_extra_config": json.loads(json.dumps(_UCM_INLINE)),
        },
    )
    config = VLLMConfig(endpoint_config=endpoint_config)
    with pytest.raises(ValueError):
        config.initialize()


def test_ucm_before_transport_is_processed_by_type():
    """UCM keeps its inline configuration regardless of position."""
    endpoint_config = _make_endpoint_config(dp_size=1, tp_size=4)
    endpoint_config.role = "prefill"
    endpoint_config.deploy_config.engine_config.set(
        "kv_transfer_config",
        {
            "kv_connector": "MultiConnector",
            "kv_connector_extra_config": {
                "connectors": [
                    _ucm_store(),
                    {"kv_connector": "MooncakeConnectorV1", "kv_port": "20001", "kv_connector_extra_config": {}},
                ]
            },
        },
    )
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    children = json.loads(config.kv_transfer_config)["kv_connector_extra_config"]["connectors"]
    assert children[0] == _ucm_store()
    assert children[1]["kv_role"] == "kv_producer"


def test_cross_node_overrides_placeholder_master_addr_and_node_rank():
    """Runtime node_rank/master_dp_ip must override engine_config placeholders."""
    endpoint_config = _make_endpoint_config(
        nnodes=2,
        master_port=7060,
        node_rank=1,
        master_dp_ip="192.168.66.62",
    )
    # User left static placeholders in engine_config; runtime values must win.
    endpoint_config.deploy_config.engine_config.set("master_addr", "placeholder")
    endpoint_config.deploy_config.engine_config.set("node_rank", 0)

    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("master_addr") == "192.168.66.62"
    assert flattened.get("node_rank") == 1
    assert flattened.get("headless") is True


def test_cross_node_rank0_clears_stale_headless():
    """Master must not keep a leftover headless=True from engine_config."""
    endpoint_config = _make_endpoint_config(
        nnodes=2,
        master_port=7060,
        node_rank=0,
        master_dp_ip="192.168.66.62",
    )
    endpoint_config.deploy_config.engine_config.set("headless", True)

    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened.get("node_rank") == 0
    assert "headless" not in flattened


def test_mooncake_connector_preserves_pp_layer_partition():
    """Non-parallel keys such as pp_layer_partition must survive parallel injection."""
    endpoint_config = _make_endpoint_config(dp_size=1, tp_size=16)
    config = VLLMConfig(endpoint_config=endpoint_config)

    kv_config = {
        "kv_connector": "MooncakeLayerwiseConnector",
        "kv_connector_extra_config": {
            "prefill": {"pp_layer_partition": "41,37"},
            "decode": {"pp_layer_partition": "78"},
        },
    }

    config._process_mooncake_connector(kv_config, add_engine_id=False)

    extra = kv_config["kv_connector_extra_config"]
    # User-provided non-parallel keys preserved.
    assert extra["prefill"]["pp_layer_partition"] == "41,37"
    assert extra["decode"]["pp_layer_partition"] == "78"
    # Parallel keys still injected.
    assert extra["prefill"]["dp_size"] == 1
    assert extra["prefill"]["tp_size"] == 16
    assert "pp_size" in extra["prefill"]
    assert "pp_size" in extra["decode"]


@pytest.mark.parametrize("pcp_size", [1, 8, 16])
@pytest.mark.parametrize("inline_pcp", [None, 4])
def test_mooncake_connector_uses_deployment_pcp_sizes(pcp_size, inline_pcp):
    """Both roles must get current deployment PCP, including defaults and stale metadata."""
    endpoint_config = _make_endpoint_config(pcp_size=pcp_size)
    config = VLLMConfig(endpoint_config=endpoint_config)
    prefill = {"pp_layer_partition": "41,37"}
    decode = {}
    if inline_pcp is not None:
        prefill["pcp_size"] = inline_pcp
        decode["pcp_size"] = inline_pcp
    kv_config = {
        "kv_connector": "MooncakeConnectorV2",
        "kv_connector_extra_config": {"prefill": prefill, "decode": decode},
    }

    config._process_mooncake_connector(kv_config, add_engine_id=False)

    extra = kv_config["kv_connector_extra_config"]
    assert extra["prefill"]["pcp_size"] == pcp_size
    assert extra["decode"]["pcp_size"] == 1
    assert extra["prefill"]["pp_layer_partition"] == "41,37"


@pytest.mark.parametrize(
    "virtual_inference, native_probe, expected_suffix",
    [(False, False, ""), (True, False, ""), (False, True, ""), (True, True, ",/health_generate")],
)
def test_access_log_endpoints_excluded_by_default(virtual_inference, native_probe, expected_suffix):
    """Health, metrics, and FT polling are excluded from access logs by default."""
    endpoint_config = _make_endpoint_config()
    health_check_config = endpoint_config.deploy_config.health_check_config
    health_check_config.enable_virtual_inference = virtual_inference
    health_check_config.use_native_health_generate = native_probe
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    expected = "/health,/metrics,/snapshot/health,/fault_tolerance/status,/v1/fault_tolerance/status" + expected_suffix
    assert flattened["disable_access_log_for_endpoints"] == expected
    cli_args = config.get_cli_args()
    assert cli_args[cli_args.index("--disable-access-log-for-endpoints") + 1] == expected


def test_access_log_endpoints_user_override_wins():
    """A user-set access-log exclusion list overrides the default."""
    endpoint_config = _make_endpoint_config()
    endpoint_config.deploy_config.health_check_config.enable_virtual_inference = True
    endpoint_config.deploy_config.health_check_config.use_native_health_generate = True
    endpoint_config.deploy_config.engine_config.set("disable_access_log_for_endpoints", "/ping")
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert flattened["disable_access_log_for_endpoints"] == "/ping"


def test_access_log_endpoints_dash_style_user_override_wins():
    """vLLM-native dash style key wins and must not duplicate the default into two args."""
    endpoint_config = _make_endpoint_config()
    endpoint_config.deploy_config.engine_config.set("disable-access-log-for-endpoints", "/v1/models")
    config = VLLMConfig(endpoint_config=endpoint_config)
    config.initialize()
    flattened = config._flatten_config()

    assert "disable_access_log_for_endpoints" not in flattened
    assert flattened["disable-access-log-for-endpoints"] == "/v1/models"


@pytest.mark.parametrize(
    "role, render_enabled, frontend_module, explicit, expected",
    [
        ("prefill", True, "common", None, True),
        ("decode", True, "launchers", None, True),
        ("union", True, "common", None, True),
        ("prefill", False, "common", None, False),
        ("prefill", True, None, None, False),
        ("prefill", True, "common", False, False),
    ],
)
def test_scale_out_gate(role, render_enabled, frontend_module, explicit, expected):
    """The final CLI follows Render intent, vLLM module layout, and user override."""
    endpoint_config = _make_endpoint_config(render_enabled=render_enabled)
    endpoint_config.role = role
    if explicit is not None:
        endpoint_config.deploy_config.engine_config.set("enable_scale_out", explicit)
    if role != "union":
        _set_min_kv_transfer_config(endpoint_config)

    def import_frontend(name):
        if name != f"vllm.entrypoints.{frontend_module}.cli_args":
            raise ImportError(name)
        return SimpleNamespace(BaseFrontendArgs=SimpleNamespace(__annotations__={"enable_scale_out": bool}))

    _supports_enable_scale_out.cache_clear()
    try:
        with patch(f"{MODULE}.importlib.import_module", side_effect=import_frontend):
            config = VLLMConfig(endpoint_config=endpoint_config)
            config.initialize()
            cli_args = config.get_cli_args()
    finally:
        _supports_enable_scale_out.cache_clear()

    assert ("--enable-scale-out" in cli_args) is expected


@pytest.mark.parametrize(
    ("render_config", "scheduler_type", "expected"),
    [
        (None, "kv_cache_affinity", True),
        (None, "KV_CACHE_AFFINITY", True),
        ({"enable": False}, "kv_cache_affinity", False),
    ],
)
def test_deploy_config_derives_render_enable_from_root(tmp_path, render_config, scheduler_type, expected):
    """NodeManager must derive Render intent from the shared root configuration."""
    coordinator_config = {"scheduler_config": {"prefill_scheduler_type": scheduler_type}}
    if render_config is not None:
        coordinator_config["render_config"] = render_config
    user_config = {
        "motor_deploy_config": {},
        "motor_coordinator_config": coordinator_config,
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/weights/model", "served_model_name": "model"},
        },
    }
    config_path = tmp_path / "user_config.json"
    config_path.write_text(json.dumps(user_config), encoding="utf-8")

    assert DeployConfig.load(config_path, role="union").render_enabled is expected


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("timeout,expected", [(None, 990), (120, 990), (2000, 2000)])
def test_fast_recovery_extends_native_timeout_without_overriding_resume(tmp_path, timeout, expected, as_json):
    native_ft = {"resume_requests_after_recovery": False}
    native_ft["engine_recovery_timeout_sec"] = timeout
    user_config = {
        "motor_deploy_config": {},
        "motor_controller_config": {"fault_tolerance_config": {"enable_fast_recovery": True}},
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/weights/model",
                "fault_tolerance_config": json.dumps(native_ft) if as_json else native_ft,
            },
        },
    }
    config_path = tmp_path / "user_config.json"
    config_path.write_text(json.dumps(user_config), encoding="utf-8")
    config = DeployConfig.load(config_path, role="union")
    ft = config.engine_config.get("fault_tolerance_config")
    assert ft["engine_recovery_timeout_sec"] == expected
    assert ft["resume_requests_after_recovery"] is False


@pytest.mark.parametrize("key", ["served_model_name", "served-model-name"])
def test_cli_preserves_all_served_model_names(key):
    endpoint = _make_endpoint_config()
    names = ["glm", "glm-pro", "glm-5.3"]
    endpoint.deploy_config.engine_config = EngineConfig.from_dict({key: names})
    args = VLLMConfig(endpoint_config=endpoint).get_cli_args()
    assert args.count("--served-model-name") == 1
    start = args.index("--served-model-name") + 1
    assert args[start : start + len(names)] == names


def test_hisparse_before_mooncake_preserves_native_config():
    endpoint = _make_endpoint_config(dp_size=1, tp_size=4)
    endpoint.role = "decode"
    hisparse = {
        "kv_connector": "HiSparseConnector",
        "kv_role": "kv_consumer",
        "kv_connector_extra_config": {"host_pool_gib": 4},
    }
    expected_hisparse = json.loads(json.dumps(hisparse))
    endpoint.deploy_config.engine_config.set(
        "kv_transfer_config",
        {
            "kv_connector": "MultiConnector",
            "kv_connector_extra_config": {
                "connectors": [
                    hisparse,
                    {
                        "kv_connector": "MooncakeConnectorV2",
                        "kv_port": "28100",
                        "kv_connector_extra_config": {
                            "transfer_backend": "memfabric",
                        },
                    },
                    {"kv_connector": "AscendStoreConnector", "kv_connector_extra_config": {}},
                ]
            },
        },
    )
    config = VLLMConfig(endpoint_config=endpoint)
    config.initialize()
    transfer = json.loads(config.kv_transfer_config)
    children = transfer["kv_connector_extra_config"]["connectors"]
    assert children[0] == expected_hisparse
    assert children[1]["kv_role"] == "kv_consumer"
    assert children[1]["kv_connector_extra_config"]["transfer_backend"] == "memfabric"
    assert children[1]["kv_connector_extra_config"]["decode"]["tp_size"] == 4
    assert children[2]["kv_connector_extra_config"]["lookup_rpc_port"] == str(endpoint.instance_id)


def test_endpoint_injects_port_into_transport_after_hisparse(monkeypatch):
    endpoint = _make_endpoint_config()
    endpoint.role = "decode"
    endpoint.kv_port = 28100
    transfer = {
        "kv_connector": "MultiConnector",
        "kv_connector_extra_config": {
            "connectors": [
                {"kv_connector": "HiSparseConnector", "kv_connector_extra_config": {"host_pool_gib": 4}},
                {"kv_connector": "MooncakeConnectorV2", "kv_port": "20001"},
            ]
        },
    }
    endpoint.deploy_config.engine_config.set("kv_transfer_config", transfer)
    monkeypatch.setattr(DeployConfig, "load", lambda *args, **kwargs: endpoint.deploy_config)
    endpoint.load_deploy_config()
    children = endpoint.deploy_config.engine_config.get("kv_transfer_config")["kv_connector_extra_config"]["connectors"]
    assert "kv_port" not in children[0]
    assert children[1]["kv_port"] == "28100"
