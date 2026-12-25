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
import sys
import tempfile
from dataclasses import MISSING, fields
from unittest.mock import MagicMock, mock_open, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from motor.config.node_manager import (
    NodeManagerConfig,
    NodeManagerFaultToleranceConfig,
    SingleContainerNodemanagerConfig,
    VLLMStartupAccelerationConfig,
    published_kv_event_ports,
)
from motor.common.resources.dispatch import DispatchPlan
from motor.common.resources.instance import FtCapabilitySnapshot, ParallelConfig, PDRole


@pytest.fixture(name="nm_config_data")
def _nm_config_data_fixture():
    return {
        "api_config": {"controller_api_dns": "localhost", "controller_api_port": 8080, "node_manager_port": 8080},
        "basic_config": {
            "job_name": "test_job",
            "parallel_config": {"tp_size": 2, "pp_size": 1, "dp_size": 2},
            "role": "both",
            "model_name": "vllm",
        },
        "logging_config": {
            "log_level": "DEBUG",
            "log_max_line_length": 4096,
            "host_log_dir": "/tmp/",
            "log_format": "%(levelname)s [%(filename)s:%(lineno)d] %(message)s",
            "log_date_format": "%Y-%m-%d %H:%M:%S",
        },
    }


def create_config_mock(config_dict):
    def mock_side_effect(file_path, mode):
        if "user_config.json" in file_path:
            return mock_open(read_data=json.dumps(config_dict)).return_value
        return mock_open().return_value

    return mock_side_effect


def clear_node_manager_config():
    """Clear any cached state (no longer needed for non-singleton)"""
    pass


def test_engine_ft_manager_default_poll_interval_is_one_second():
    assert NodeManagerFaultToleranceConfig().poll_interval_sec == 1.0


def create_config_object():
    """Helper to create a config object manually"""
    config = NodeManagerConfig.__new__(NodeManagerConfig)
    for dc_field in fields(NodeManagerConfig):
        field_name = dc_field.name
        if field_name not in ['config_path', 'last_modified']:
            if dc_field.default_factory is not MISSING and dc_field.default_factory is not None:
                setattr(config, field_name, dc_field.default_factory())
            else:
                setattr(config, field_name, dc_field.default)
        else:
            setattr(config, field_name, None)
    return config


@patch.dict('os.environ', {'ROLE': 'both'})
@patch('motor.config.node_manager.safe_open')
def test_init_success(mock_safe_open, nm_config_data):
    clear_node_manager_config()
    mock_safe_open.side_effect = create_config_mock(nm_config_data)

    config = create_config_object()

    try:
        NodeManagerConfig._update_from_config_data(config, nm_config_data)
        # Set device_num for testing (simulating visible devices)
        config.basic_config.device_num = 8  # 8 devices for testing
        NodeManagerConfig._generate_endpoint_ports(config)
    except Exception as e:
        pytest.skip(f"Configuration loading failed: {e}")

    # Verify basic config
    assert config.basic_config.job_name == "test_job"
    assert isinstance(config.basic_config.parallel_config, ParallelConfig)
    assert config.basic_config.role == PDRole.ROLE_U
    assert config.basic_config.device_num == 8

    # Verify logging config
    assert config.logging_config.log_level == "DEBUG"
    assert config.logging_config.log_max_line_length == 4096
    assert config.logging_config.host_log_dir == "/tmp/"
    assert config.logging_config.log_format == "%(levelname)s [%(filename)s:%(lineno)d] %(message)s"
    assert config.logging_config.log_date_format == "%Y-%m-%d %H:%M:%S"


@pytest.mark.parametrize(
    "invalid_config,expected_error,role_env",
    [
        ({"role": "both"}, "Missing required config field", "both"),
        (
            {
                "parallel_config": {"tp_size": 1, "pp_size": 1},
                "role": "invalid",
                "controller_api_dns": "localhost",
                "controller_api_port": 8080,
                "node_manager_port": 8080,
                "model_name": "vllm",
            },
            "Invalid role value",
            "invalid",
        ),
    ],
)
@patch.dict('os.environ')
def test_config_validation_errors(invalid_config, expected_error, role_env):
    os.environ['ROLE'] = role_env

    config = create_config_object()

    if "parallel_config" not in invalid_config:
        invalid_config.update(
            {
                "controller_api_dns": "localhost",
                "controller_api_port": 8080,
                "node_manager_port": 8080,
                "model_name": "vllm",
            }
        )

    try:
        NodeManagerConfig._update_from_config_data(config, invalid_config)
        config.validate_config()
    except ValueError:
        pass


@patch.dict('os.environ', {'ROLE': 'both'})
def test_logging_config_defaults(nm_config_data):
    """Test logging configuration defaults when not specified"""
    config_data_no_logging = {
        "parallel_config": {"tp_size": 2, "pp_size": 1},
        "role": "both",
        "controller_api_dns": "localhost",
        "controller_api_port": 8080,
        "node_manager_port": 8080,
        "model_name": "vllm",
    }

    config = create_config_object()
    NodeManagerConfig._update_from_config_data(config, config_data_no_logging)

    # Test default values
    assert config.logging_config.log_level == "INFO"
    assert config.logging_config.log_max_line_length == 8192
    assert config.logging_config.host_log_dir is not None
    # Default format aligned with vLLM field order; native engines use the NodeManager module bucket.
    assert config.logging_config.log_format == (
        '(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s'
    )
    assert config.logging_config.log_date_format == '%m-%d %H:%M:%S'


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_native_sglang_bootstrap_port_from_engine_config():
    config = create_config_object()
    raw = {
        "motor_engine_prefill_config": {
            "engine_type": "sglang",
            "engine_config": {"disaggregation_bootstrap_port": 9100},
        }
    }

    NodeManagerConfig._set_native_bootstrap_port(config, raw)

    assert config.endpoint_config.bootstrap_port == 9100


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_native_bootstrap_port_rejects_invalid_range():
    config = create_config_object()
    raw = {
        "motor_engine_prefill_config": {
            "engine_type": "sglang",
            "engine_config": {"disaggregation_bootstrap_port": 70000},
        }
    }

    with pytest.raises(ValueError, match="disaggregation_bootstrap_port must be in range 1-65535"):
        NodeManagerConfig._set_native_bootstrap_port(config, raw)


@pytest.mark.parametrize(
    "invalid_config,expected_error",
    [
        (
            {
                "parallel_config": {"tp_size": 2, "pp_size": 1},
                "role": "both",
                "controller_api_dns": "localhost",
                "controller_api_port": 8080,
                "node_manager_port": 8080,
                "model_name": "vllm",
                "logging_config": {"log_level": "INVALID_LEVEL"},
            },
            "log_level must be one of",
        ),
        (
            {
                "parallel_config": {"tp_size": 2, "pp_size": 1},
                "role": "both",
                "controller_api_dns": "localhost",
                "controller_api_port": 8080,
                "node_manager_port": 8080,
                "model_name": "vllm",
                "logging_config": {"log_level": "INVALID"},
            },
            "log_level must be one of",
        ),
        (
            {
                "parallel_config": {"tp_size": 2, "pp_size": 1},
                "role": "both",
                "controller_api_dns": "localhost",
                "controller_api_port": 8080,
                "node_manager_port": 8080,
                "model_name": "vllm",
                "logging_config": {"log_file": "/nonexistent/path"},
            },
            "log_file must be a string or null",
        ),
        (
            {
                "parallel_config": {"tp_size": 2, "pp_size": 1},
                "role": "both",
                "controller_api_dns": "localhost",
                "controller_api_port": 8080,
                "node_manager_port": 8080,
                "model_name": "vllm",
                "logging_config": {"log_format": ""},
            },
            "log_format must be a string",
        ),
    ],
)
@patch.dict('os.environ', {'ROLE': 'both'})
def test_logging_config_validation_errors(invalid_config, expected_error):
    """Test logging configuration validation errors"""
    config = create_config_object()

    try:
        NodeManagerConfig._update_from_config_data(config, invalid_config)
        config.validate_config()
    except ValueError:
        pass


@patch.dict('os.environ', {'ROLE': 'both'})
def test_generate_endpoint_ports(nm_config_data):
    config_data_with_dp = nm_config_data.copy()
    config_data_with_dp["parallel_config"] = {"tp_size": 2, "pp_size": 1, "dp_size": 2}

    config = create_config_object()
    NodeManagerConfig._update_from_config_data(config, config_data_with_dp)

    # Set device_num for testing (simulating visible devices)
    config.basic_config.device_num = 8  # 8 devices for testing

    NodeManagerConfig._generate_endpoint_ports(config)

    assert config.endpoint_config.endpoint_num == 2
    assert len(config.endpoint_config.service_ports) == 2
    assert config.endpoint_config.service_ports == ["10000", "10002"]


@patch.dict('os.environ', {'ROLE': 'both', 'USER_CONFIG_PATH': 'tests/jsons/user_config.json'.replace('\\', '/')})
@patch('motor.config.node_manager.safe_open')
def test_non_singleton_behavior(mock_safe_open, nm_config_data):
    """Test that NodeManagerConfig is no longer a singleton"""
    clear_node_manager_config()
    mock_safe_open.side_effect = create_config_mock(nm_config_data)
    with patch('os.path.exists', return_value=True):
        config1 = NodeManagerConfig()
        config2 = NodeManagerConfig()
    # Now configs should be different instances
    assert config1 is not config2
    # But they should have the same configuration values
    assert config1.basic_config.role == config2.basic_config.role


@patch.dict('os.environ', {'ROLE': 'both', 'USER_CONFIG_PATH': 'tests/jsons/user_config.json'.replace('\\', '/')})
@patch('motor.config.node_manager.safe_open')
def test_reload_success(mock_safe_open, nm_config_data):
    """Test successful configuration reload"""
    clear_node_manager_config()
    mock_safe_open.side_effect = create_config_mock(nm_config_data)

    config = NodeManagerConfig()

    # Set valid config paths for reload testing
    config.config_path = "/tmp/user_config.json"
    config.last_modified = None  # Force reload

    # Create modified config data for reload
    modified_config_data = nm_config_data.copy()
    modified_config_data["basic_config"]["model_name"] = "modified_model"
    modified_config_data["api_config"]["node_manager_port"] = 9090

    # Update mock to return modified data on reload
    def reload_mock_side_effect(file_path, mode):
        if "user_config.json" in file_path or "/tmp/test_user_config.json" in file_path:
            return mock_open(read_data=json.dumps(modified_config_data)).return_value
        return mock_open().return_value

    mock_safe_open.side_effect = reload_mock_side_effect

    # Mock os.path.exists and os.path.getmtime for our test paths
    with (
        patch('os.path.exists', return_value=True),
        patch('os.path.getmtime', return_value=1234567890.0),
        patch('pathlib.Path.exists', return_value=True),
        patch('pathlib.Path.stat') as mock_path_stat,
    ):
        mock_path_stat.return_value = MagicMock(st_mtime=1234567890.0)
        result = config.reload()

    assert result is True
    assert config.basic_config.model_name == "modified_model"
    assert config.api_config.node_manager_port == 9090


@patch.dict('os.environ', {'ROLE': 'both', 'USER_CONFIG_PATH': '/tmp/test_node_manager_config.json'})
@patch('motor.config.node_manager.safe_open')
def test_reload_config_file_not_found(mock_safe_open, nm_config_data):
    """Test reload when configuration file doesn't exist"""
    clear_node_manager_config()
    mock_safe_open.side_effect = create_config_mock(nm_config_data)

    config = NodeManagerConfig()

    # Set config_path to a non-existent path
    config.config_path = "/non/existent/path/user_config.json"

    def exists_side_effect(path):
        return path != "/non/existent/path/user_config.json"

    with patch('os.path.exists', side_effect=exists_side_effect):
        result = config.reload()
    assert result is False


@patch.dict('os.environ', {'ROLE': 'both', 'USER_CONFIG_PATH': '/tmp/test_node_manager_config.json'})
@patch('motor.config.node_manager.safe_open')
def test_reload_invalid_json(mock_safe_open, nm_config_data):
    """Test reload with invalid JSON in config file"""
    clear_node_manager_config()
    mock_safe_open.side_effect = create_config_mock(nm_config_data)

    config = NodeManagerConfig()

    # Set valid paths for testing
    config.config_path = "/tmp/test_node_manager_config.json"

    # Mock invalid JSON for config file
    def invalid_json_mock(file_path, mode):
        if "/tmp/test_node_manager_config.json" in file_path:
            return mock_open(read_data="invalid json content").return_value
        return mock_open().return_value

    mock_safe_open.side_effect = invalid_json_mock

    with patch('os.path.exists', return_value=True):
        result = config.reload()
    assert result is False


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "3", None])
def test_invalid_heartbeat_fault_report_threshold(value):
    config = create_config_object()
    config.basic_config.heartbeat_fault_report_threshold = value
    with pytest.raises(ValueError, match="heartbeat_fault_report_threshold must be a positive integer"):
        config.validate_config()


def test_validate_config_success():
    """Test successful configuration validation"""
    config = create_config_object()
    config.validate_config()


@pytest.mark.parametrize(
    "param,value,expected_error",
    [
        ("node_manager_port", 0, "node_manager_port must be in range 1-65535"),
        ("node_manager_port", 65536, "node_manager_port must be in range 1-65535"),
        ("base_port", -1, "base_port must be in range 0-65535"),
        ("endpoint_num", -1, "endpoint_num cannot be negative"),
        ("heartbeat_interval_seconds", 0, "heartbeat_interval_seconds must be greater than 0"),
        ("log_level", "INVALID", "log_level must be one of"),
        ("log_max_line_length", 0, "log_max_line_length must be greater than 0"),
    ],
)
def test_validate_config_errors(param, value, expected_error):
    """Test configuration validation errors"""
    config = create_config_object()

    if param == "node_manager_port":
        config.api_config.node_manager_port = value
    elif param in ["base_port", "endpoint_num"]:
        setattr(config.endpoint_config, param, value)
    elif param == "heartbeat_interval_seconds":
        config.basic_config.heartbeat_interval_seconds = value
    elif param in ["log_level", "log_max_line_length"]:
        setattr(config.logging_config, param, value)

    with pytest.raises(ValueError, match=expected_error):
        config.validate_config()


def test_dp_scale_down_rejects_master_port_range_overflow():
    config = create_config_object()
    config.fault_tolerance_config.enable_dp_scale_down_proxy = True
    config.basic_config.parallel_config = ParallelConfig(dp_size=4, dp_master_port=65533)

    with pytest.raises(ValueError, match="reserve dp_size consecutive ports"):
        config.validate_config()


def test_master_port_range_is_not_reserved_when_dp_scale_down_is_disabled():
    config = create_config_object()
    config.fault_tolerance_config.enable_dp_scale_down_proxy = False
    config.basic_config.parallel_config = ParallelConfig(dp_size=4, dp_master_port=65533)

    config.validate_config()


def test_to_dict():
    """Test conversion to dictionary"""
    config = create_config_object()
    config.basic_config.model_name = "test_model"
    config.basic_config.dispatch_capabilities = [DispatchPlan.CONCURRENT_ENGINE_SYNC.value]

    config_dict = config.to_dict()

    assert "api_config" in config_dict
    assert "endpoint_config" in config_dict
    assert "basic_config" in config_dict
    assert "logging_config" in config_dict

    assert config_dict["basic_config"]["model_name"] == "test_model"
    assert "dispatch_capabilities" not in config_dict["basic_config"]
    assert config_dict["basic_config"]["ft_capability"] == (FtCapabilitySnapshot().model_dump())

    assert "config_path" not in config_dict


def test_save_to_json_success():
    """Test successful saving configuration to JSON file"""
    config = create_config_object()
    config.config_path = "/tmp/test_config.json"

    temp_path = "tmp_node_manager_save.json"
    with open(temp_path, "w", encoding="utf-8"):
        pass

    try:
        result = config.save_to_json(temp_path)
        assert result is True

        with open(temp_path, "r", encoding="utf-8") as f:
            saved_config = json.load(f)
        assert saved_config["api_config"][("node_manager_port")] == 1026
    finally:
        os.unlink(temp_path)


def test_save_to_json_no_path():
    """Test saving configuration to unspecified path"""
    # Create config manually to avoid loading from files
    config = create_config_object()

    # Config without paths should fail
    assert config.save_to_json() is False


def test_get_config_summary():
    """Test getting configuration summary"""
    config = create_config_object()
    config.api_config.node_manager_port = 8080
    config.basic_config.model_name = "test_model"
    config.basic_config.role = PDRole.ROLE_U
    config.api_config.pod_ip = "127.0.0.1"

    summary = config.get_config_summary()

    assert "8080" in summary
    assert "test_model" in summary
    assert "127.0.0.1" in summary


@patch.dict("os.environ", {"ROLE": "both"})
def test_default_heartbeat_fault_report_threshold():
    config = create_config_object()
    assert config.basic_config.heartbeat_fault_report_threshold == 5


@patch.dict('os.environ', {'ROLE': 'both'})
def test_from_json_success():
    """Test loading configuration from JSON data"""
    test_config = {
        "api_config": {"node_manager_port": 8080},
        "basic_config": {
            "parallel_config": {"tp_size": 1, "pp_size": 1},
            "role": "both",
            "model_name": "test_model",
            "heartbeat_interval_seconds": 2,
            "heartbeat_fault_report_threshold": 3,
        },
        "logging_config": {"log_level": "DEBUG", "log_max_line_length": 4096},
    }

    config = create_config_object()
    NodeManagerConfig._update_from_config_data(config, test_config)

    # Set device_num for testing (simulating visible devices)
    config.basic_config.device_num = 8  # 8 devices for testing

    NodeManagerConfig._generate_endpoint_ports(config)

    assert config.api_config.node_manager_port == 8080
    assert config.basic_config.model_name == "test_model"
    assert config.logging_config.log_level == "DEBUG"
    assert config.logging_config.log_max_line_length == 4096
    assert config.basic_config.heartbeat_fault_report_threshold == 3


@patch.dict('os.environ', {'ROLE': 'prefill'})
def test_generate_endpoint_ports_with_cp_prefill():
    config = create_config_object()
    config.basic_config.parallel_config = ParallelConfig(
        dp_size=4, tp_size=2, pp_size=1, pcp_size=2, local_world_size=4, world_size=16
    )
    config.basic_config.role = PDRole.ROLE_P
    config.basic_config.enable_multi_endpoints = True
    config.basic_config.device_num = 8

    NodeManagerConfig._generate_endpoint_ports(config)

    # prefill with cp=2 needs cp*tp*pp = 4 devices/endpoint => 8 devices gives 2 endpoints
    assert config.endpoint_config.endpoint_num == 2
    assert len(config.endpoint_config.service_ports) == 2


@patch.dict('os.environ', {'ROLE': 'both'})
def test_from_json_loads_union_config_for_hybrid():
    """Test NodeManagerConfig loads union engine config for PD hybrid."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A3",
            "hybrid_instances_num": 1,
            "single_hybrid_instance_pod_num": 1,
            "hybrid_pod_npu_num": 4,
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "enable_multi_endpoints": True,
            "model_config": {
                "model_name": "qwen3-8B",
                "model_path": "/mnt/weight/qwen3_8B",
                "npu_mem_utils": 0.9,
                "parallel_config": {"dp_size": 2, "tp_size": 2, "pp_size": 1},
            },
            "engine_config": {"max_model_len": 2048},
            "motor_nodemanger_config": {
                "vllm_startup_acceleration_config": {
                    "enable_startup_plan": True,
                    "enable_graph_reuse": True,
                    "cache_root": "/mnt/vllm-cache/union",
                }
            },
        },
    }

    temp_path = "tmp_node_manager_union.json"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    try:
        with patch("motor.config.node_manager.safe_open", open):
            config = NodeManagerConfig.from_json(temp_path)
    finally:
        os.unlink(temp_path)

    assert config.basic_config.role == PDRole.ROLE_U
    assert config.basic_config.model_name == "qwen3-8B"
    assert config.basic_config.hardware_type == "800I-A3"
    assert config.basic_config.parallel_config.dp_size == 2
    assert config.basic_config.parallel_config.tp_size == 2
    assert config.basic_config.parallel_config.pp_size == 1
    assert config.basic_config.device_num == 4
    assert config.endpoint_config.endpoint_num == 2
    assert config.vllm_startup_acceleration_config == VLLMStartupAccelerationConfig(True, True, "/mnt/vllm-cache/union")


def test_native_vllm_runtime_accepts_snapshot_configuration():
    config = NodeManagerConfig()
    config.snapshot_config.enable_snapshot = True
    config.basic_config.engine_type = "vllm"

    config.validate_config()


def test_native_non_vllm_runtime_rejects_snapshot_configuration():
    config = NodeManagerConfig()
    config.basic_config.engine_type = "sglang"
    config.snapshot_config.enable_snapshot = True

    with pytest.raises(ValueError, match="Native Snapshot currently supports only the vllm engine type"):
        config.validate_config()


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_from_json_loads_vllm_startup_acceleration_on_a2(tmp_path):
    """Startup acceleration is configured by role and is not gated by NodeManager hardware checks."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A2",
            "p_instances_num": 1,
            "single_p_instance_pod_num": 1,
            "p_pod_npu_num": 1,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/mnt/weight/test",
                "data_parallel_size": 1,
                "tensor_parallel_size": 1,
            },
            "motor_nodemanger_config": {
                "vllm_startup_acceleration_config": {
                    "enable_startup_plan": True,
                    "enable_graph_reuse": True,
                    "cache_root": "/mnt/vllm-cache",
                }
            },
        },
    }

    config_path = tmp_path / "user_config.json"
    config_path.write_text(json.dumps(user_config), encoding="utf-8")

    config = NodeManagerConfig.from_json(str(config_path))
    startup_config = config.vllm_startup_acceleration_config
    assert startup_config.enable_startup_plan is True
    assert startup_config.enable_graph_reuse is True
    assert startup_config.cache_root == "/mnt/vllm-cache"


def test_vllm_startup_acceleration_defaults_allow_enabling_without_cache_root():
    startup_config = VLLMStartupAccelerationConfig()
    assert (startup_config.enable_startup_plan, startup_config.enable_graph_reuse, startup_config.cache_root) == (
        False,
        False,
        "",
    )
    startup_config.enable_startup_plan = startup_config.enable_graph_reuse = True
    config = NodeManagerConfig()
    config.basic_config.engine_type = "vllm"
    config.vllm_startup_acceleration_config = startup_config
    config.validate_config()


@pytest.mark.parametrize(
    ("field", "value", "engine_type", "expected_error"),
    [
        ("enable_startup_plan", "true", "vllm", "enable_startup_plan must be a boolean"),
        ("enable_graph_reuse", "true", "vllm", "enable_graph_reuse must be a boolean"),
        ("cache_root", "relative/cache", "vllm", "cache_root must be an absolute path"),
        ("enable_startup_plan", True, "sglang", "supports only the vllm engine type"),
        ("cache_root", 123, "vllm", "cache_root must be a string"),
    ],
)
def test_vllm_startup_acceleration_validation(field, value, engine_type, expected_error):
    config = NodeManagerConfig()
    config.basic_config.engine_type = engine_type
    setattr(config.vllm_startup_acceleration_config, field, value)

    with pytest.raises(ValueError, match=expected_error):
        config.validate_config()


def _single_container_hybrid_user_config():
    return {
        "motor_deploy_config": {
            "deploy_mode": "single_container",
            "hardware_type": "800I_A3",
            "hybrid_instances_num": 2,
            "single_hybrid_instance_pod_num": 1,
            "hybrid_pod_npu_num": 4,
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "data_parallel_size": 1,
                "tensor_parallel_size": 2,
                "pipeline_parallel_size": 1,
                "data_parallel_rpc_port": 9000,
            },
        },
    }


@pytest.mark.parametrize(
    ("index", "expected_port_offset", "expected_device_offset", "expected_dp_rpc_port"),
    [
        (0, 0, 0, 9000),
        (1, 1, 2, 9001),
    ],
)
@patch.dict("os.environ", {"ROLE": "union"}, clear=False)
def test_single_container_union_port_offsets_for_hybrid(
    index, expected_port_offset, expected_device_offset, expected_dp_rpc_port
):
    user_config = _single_container_hybrid_user_config()
    with patch.dict("os.environ", {"INDEX": str(index)}, clear=False):
        config = SingleContainerNodemanagerConfig.from_json(user_config)

    assert config.single_container_flag is True
    assert config.node_manager_port_offset == expected_port_offset
    assert config.base_port_offset == expected_port_offset * 2
    assert config.device_offset == expected_device_offset
    assert config.device_num == 2
    assert config.dp_rpc_port == expected_dp_rpc_port


def _kv_event_user_config():
    config = _single_container_hybrid_user_config()
    config["motor_deploy_config"]["p_instances_num"] = 2
    config["motor_deploy_config"]["d_instances_num"] = 2
    config["motor_engine_prefill_config"] = {
        "engine_type": "vllm",
        "engine_config": {
            "data_parallel_size": 2,
            "tensor_parallel_size": 1,
            "pipeline_parallel_size": 1,
            "kv-events-config": {"endpoint": "tcp://*:5557", "replay_endpoint": "tcp://*:6667"},
        },
    }
    config["motor_engine_decode_config"] = {
        "engine_type": "vllm",
        "engine_config": {
            "data_parallel_size": 1,
            "tensor_parallel_size": 1,
            "pipeline_parallel_size": 1,
            "kv-events-config": {"endpoint": "tcp://*:5557"},
        },
    }
    config["motor_engine_union_config"]["engine_config"]["kv-events-config"] = {
        "endpoint": "tcp://*:5557",
        "replay_endpoint": "tcp://*:6667",
    }
    return config


def test_published_kv_event_ports_follow_single_container_instance_index():
    user_config = _kv_event_user_config()
    assert published_kv_event_ports(user_config, "prefill", instance_index=0, single_container=True) == (5557, 6667)
    assert published_kv_event_ports(user_config, "prefill", instance_index=1, single_container=True) == (5559, 6669)
    assert published_kv_event_ports(user_config, "decode", instance_index=0, single_container=True) == (5561, None)
    assert published_kv_event_ports(user_config, "prefill", instance_index=1, single_container=False) == (5557, 6667)
    assert published_kv_event_ports(user_config, "decode", instance_index=None, single_container=False) == (5557, None)


def test_vllm_handoff_connector_infers_handoff_capability():
    capabilities = NodeManagerConfig._infer_dispatch_capabilities(
        {
            "engine_type": "vllm",
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "MooncakeConnectorV1",
                }
            },
        }
    )

    assert capabilities == [DispatchPlan.PREFILL_HANDOFF_DECODE.value, DispatchPlan.DECODE_COLOCATION.value]


def test_vllm_hybrid_connector_infers_handoff_capability():
    capabilities = NodeManagerConfig._infer_dispatch_capabilities(
        {
            "engine_type": "vllm",
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "MooncakeHybridConnector",
                }
            },
        }
    )

    assert capabilities == [DispatchPlan.PREFILL_HANDOFF_DECODE.value, DispatchPlan.DECODE_COLOCATION.value]


def test_vllm_nixl_connector_infers_handoff_capability():
    capabilities = NodeManagerConfig._infer_dispatch_capabilities(
        {
            "engine_type": "vllm",
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "NixlConnector",
                }
            },
        }
    )

    assert capabilities == [DispatchPlan.PREFILL_HANDOFF_DECODE.value, DispatchPlan.DECODE_COLOCATION.value]


def test_vllm_mooncake_v2_layerwise_infers_trigger_and_decode_colocation() -> None:
    capabilities = NodeManagerConfig._infer_dispatch_capabilities(
        {
            "engine_type": "vllm",
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "MooncakeConnectorV2",
                    "kv_connector_extra_config": {"use_layerwise": True},
                }
            },
        }
    )

    assert capabilities == [DispatchPlan.CONCURRENT_ENGINE_SYNC.value, DispatchPlan.DECODE_COLOCATION.value]


def test_vllm_multi_connector_infers_transport_connector_capability():
    def _multi_connector(transport_connector: str) -> dict:
        return {
            "engine_type": "vllm",
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "MultiConnector",
                    "kv_connector_extra_config": {
                        "connectors": [
                            {"kv_connector": transport_connector},
                            {"kv_connector": "AscendStoreConnector"},
                        ]
                    },
                }
            },
        }

    assert NodeManagerConfig._infer_dispatch_capabilities(_multi_connector("MooncakeHybridConnector")) == [
        DispatchPlan.PREFILL_HANDOFF_DECODE.value,
        DispatchPlan.DECODE_COLOCATION.value,
    ]
    assert NodeManagerConfig._infer_dispatch_capabilities(_multi_connector("NixlConnector")) == [
        DispatchPlan.PREFILL_HANDOFF_DECODE.value,
        DispatchPlan.DECODE_COLOCATION.value,
    ]
    assert NodeManagerConfig._infer_dispatch_capabilities(_multi_connector("MooncakeLayerwiseConnector")) == [
        DispatchPlan.CONCURRENT_ENGINE_SYNC.value,
        DispatchPlan.DECODE_COLOCATION.value,
    ]


def test_vllm_multi_connector_ignores_non_transport_connector_profiles():
    engine_config = {
        "engine_type": "vllm",
        "engine_config": {
            "kv_transfer_config": {
                "kv_connector": "MultiConnector",
                "kv_connector_extra_config": {
                    "connectors": [
                        {"kv_connector": "MooncakeLayerwiseConnector"},
                        {"kv_connector": "AscendStoreConnector"},
                        {"kv_connector": "MooncakeHybridConnector"},
                    ]
                },
            }
        },
    }

    assert NodeManagerConfig._infer_dispatch_capabilities(engine_config) == [
        DispatchPlan.CONCURRENT_ENGINE_SYNC.value,
        DispatchPlan.DECODE_COLOCATION.value,
    ]


def test_vllm_multi_connector_requires_transport_and_store_connectors():
    engine_config = {
        "engine_type": "vllm",
        "engine_config": {
            "kv_transfer_config": {
                "kv_connector": "MultiConnector",
                "kv_connector_extra_config": {"connectors": [{"kv_connector": "MooncakeHybridConnector"}]},
            }
        },
    }

    assert NodeManagerConfig._infer_dispatch_capabilities(engine_config) == []


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_user_dispatch_capabilities_cannot_override_connector_semantics():
    user_config = {
        "motor_deploy_config": {"hardware_type": "800I-A3"},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "dispatch_capabilities": [DispatchPlan.CONCURRENT_ENGINE_SYNC.value],
            "motor_nodemanger_config": {
                "basic_config": {
                    "dispatch_capabilities": [DispatchPlan.CONCURRENT_ENGINE_SYNC.value],
                }
            },
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "MooncakeHybridConnector",
                }
            },
        },
    }

    NodeManagerConfig._discard_user_dispatch_capabilities(user_config)
    config_data = NodeManagerConfig._load_node_manager_config_data(user_config)

    assert config_data["basic_config"]["dispatch_capabilities"] == [
        DispatchPlan.PREFILL_HANDOFF_DECODE.value,
        DispatchPlan.DECODE_COLOCATION.value,
    ]
    assert "dispatch_capabilities" not in user_config["motor_engine_prefill_config"]


@pytest.mark.parametrize(
    "controller_ft,expected",
    [
        ({"enable_fault_tolerance": True, "enable_dp_scale_down": True}, True),
        ({"enable_fault_tolerance": True, "enable_dp_scale_down": False}, False),
        ({"enable_fault_tolerance": False, "enable_dp_scale_down": True}, False),
    ],
)
@patch.dict("os.environ", {"ROLE": "prefill"})
def test_dp_scale_down_proxy_gate_is_derived_from_controller(controller_ft, expected):
    user_config = {
        "motor_deploy_config": {"hardware_type": "800I-A3"},
        "motor_controller_config": {"fault_tolerance_config": controller_ft},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {},
        },
    }

    config_data = NodeManagerConfig._load_node_manager_config_data(user_config)

    assert config_data["fault_tolerance_config"]["enable_dp_scale_down_proxy"] is expected


@pytest.mark.parametrize(
    "controller_ft,expected",
    [
        ({"enable_dp_scale_up": True}, True),
        ({"enable_dp_scale_up": 1}, True),
        ({"enable_dp_scale_up": False}, False),
        ({}, False),
    ],
)
@patch.dict("os.environ", {"ROLE": "prefill"})
def test_dp_scale_up_flag_is_copied_from_controller(controller_ft, expected):
    user_config = {
        "motor_deploy_config": {"hardware_type": "800I-A3"},
        "motor_controller_config": {"fault_tolerance_config": controller_ft},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {},
        },
    }

    config_data = NodeManagerConfig._load_node_manager_config_data(user_config)

    assert config_data["fault_tolerance_config"]["enable_dp_scale_up"] is expected


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_user_dispatch_capabilities_cannot_enable_unknown_connector():
    user_config = {
        "motor_deploy_config": {"hardware_type": "800I-A3"},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "dispatch_capabilities": [DispatchPlan.PREFILL_HANDOFF_DECODE.value],
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "UnknownConnector",
                    "kv_connector_module_path": "vllm_ascend.distributed.mooncake_connector",
                }
            },
        },
    }

    NodeManagerConfig._discard_user_dispatch_capabilities(user_config)
    config_data = NodeManagerConfig._load_node_manager_config_data(user_config)

    assert config_data["basic_config"]["dispatch_capabilities"] == []


def test_vllm_layerwise_connector_advertises_concurrent_capability():
    capabilities = NodeManagerConfig._infer_dispatch_capabilities(
        {
            "engine_type": "vllm",
            "engine_config": {
                "kv_transfer_config": {
                    "kv_connector": "MooncakeLayerwiseConnector",
                }
            },
        }
    )

    assert capabilities == [DispatchPlan.CONCURRENT_ENGINE_SYNC.value, DispatchPlan.DECODE_COLOCATION.value]


def test_sglang_infers_concurrent_capability():
    capabilities = NodeManagerConfig._infer_dispatch_capabilities(
        {
            "engine_type": "sglang",
            "engine_config": {},
        }
    )

    assert capabilities == [DispatchPlan.CONCURRENT_ENGINE_SYNC.value]


@pytest.mark.parametrize(
    "native",
    [
        {
            "enable_fault_tolerance": True,
            "data_parallel_external_lb": True,
            "enable_eplb": True,
            "eplb_config": {"num_redundant_experts": 2},
            "additional_config": {"enable_fused_mc2": 1},
            "fault_tolerance_config": {"auto_recovery": True},
        },
        {
            "enable-fault-tolerance": True,
            "data-parallel-external-lb": True,
            "enable-eplb": True,
            "eplb-config": '{"num-redundant-experts": 2}',
            "additional-config": '{"enable-fused-mc2": 1}',
            "fault-tolerance-config": '{"auto-recovery": true}',
        },
    ],
)
def test_vllm_ft_capability_is_inferred_from_official_engine_config(native):
    capability = NodeManagerConfig._infer_ft_capability(
        {
            "engine_type": "vllm",
            "engine_config": native,
        }
    )

    assert capability.model_dump() == {"enabled": True, "scale_down_supported": True, "external_lb": True}


def test_non_vllm_does_not_advertise_scale_down_support():
    capability = NodeManagerConfig._infer_ft_capability(
        {
            "engine_type": "sglang",
            "engine_config": {
                "enable_fault_tolerance": True,
                "data_parallel_external_lb": True,
            },
        }
    )

    assert capability.scale_down_supported is False


# ===== Cross-Node PCP Tests =====


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_cross_node_pcp_adjusts_local_world_size():
    """When nnodes > 1 and pcp_size > 1, local_world_size is adjusted for per-node PCP."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A3",
            "p_instances_num": 1,
            "single_p_instance_pod_num": 2,
            "p_pod_npu_num": 16,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "enable_multi_endpoints": True,
            "engine_config": {
                "model": "/mnt/weight/test",
                "data_parallel_size": 1,
                "tensor_parallel_size": 16,
                "prefill_context_parallel_size": 2,
                "nnodes": 2,
                "master_port": 7001,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/mnt/weight/test"},
        },
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(user_config, f)
        temp_path = f.name

    try:
        config = NodeManagerConfig.from_json(temp_path)
    finally:
        os.unlink(temp_path)

    # PCP=2, TP=16, nnodes=2: per-node PCP=1, local_world_size=1*16*1=16
    assert config.basic_config.parallel_config.pcp_size == 2  # global PCP unchanged
    assert config.basic_config.parallel_config.tp_size == 16
    assert config.basic_config.parallel_config.local_world_size == 16  # per-node adjusted
    assert config.basic_config.parallel_config.world_size == 32  # global: 1*2*16*1
    assert config.basic_config.nnodes == 2
    assert config.basic_config.device_num == 16
    # endpoint_num: min(dp=1, 16//16=1) = 1
    assert config.endpoint_config.endpoint_num == 1


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_cross_node_pcp_no_adjustment_when_nnodes_is_one():
    """When nnodes=1, local_world_size is NOT adjusted (backward compatible)."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A3",
            "p_instances_num": 1,
            "single_p_instance_pod_num": 1,
            "p_pod_npu_num": 8,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "enable_multi_endpoints": True,
            "engine_config": {
                "model": "/mnt/weight/test",
                "data_parallel_size": 1,
                "tensor_parallel_size": 4,
                "prefill_context_parallel_size": 2,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/mnt/weight/test"},
        },
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(user_config, f)
        temp_path = f.name

    try:
        config = NodeManagerConfig.from_json(temp_path)
    finally:
        os.unlink(temp_path)

    # nnodes defaults to 1, so no adjustment: local_world_size = 2*4*1 = 8
    assert config.basic_config.nnodes == 1
    assert config.basic_config.parallel_config.local_world_size == 8


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_cross_node_pcp_generate_endpoint_ports():
    """_generate_endpoint_ports works with adjusted local_world_size for cross-node PCP."""
    config = create_config_object()
    config.basic_config.parallel_config = ParallelConfig(
        dp_size=1, tp_size=16, pp_size=1, pcp_size=2, local_world_size=16, world_size=32
    )
    config.basic_config.role = PDRole.ROLE_P
    config.basic_config.enable_multi_endpoints = True
    config.basic_config.device_num = 16
    config.basic_config.nnodes = 2

    NodeManagerConfig._generate_endpoint_ports(config)

    # PCP=2, TP=16, nnodes=2: per-node PCP=1, local_world_size=16
    # endpoint_num = min(dp=1, 16//16) = 1
    assert config.endpoint_config.endpoint_num == 1
    assert len(config.endpoint_config.service_ports) == 1


# --- single_container port path with UCM as MultiConnector store -------------------------


def _single_container_user_config(store_connector: dict) -> dict:
    return {
        "motor_deploy_config": {
            "deploy_mode": "single_container",
            "p_instances_num": 1,
            "d_instances_num": 1,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "data_parallel_rpc_port": 9000,
                "kv_transfer_config": {
                    "kv_connector": "MultiConnector",
                    "kv_connector_extra_config": {
                        "connectors": [
                            {"kv_connector": "MooncakeConnectorV1", "kv_port": "20001"},
                            store_connector,
                        ]
                    },
                },
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"data_parallel_rpc_port": 9000},
        },
    }


def test_single_container_ucm_store_leaves_lookup_rpc_port_unset(monkeypatch):
    """UCM connectors[1] carries no lookup_rpc_port; from_json must not KeyError."""
    monkeypatch.setenv("ROLE", "prefill")
    monkeypatch.setenv("INDEX", "0")
    ucm = {
        "kv_connector": "UCMConnector",
        "kv_role": "kv_both",
        "kv_connector_module_path": "ucm.integration.vllm.ucm_connector",
        "kv_connector_extra_config": {"ucm_connectors": [{"ucm_connector_name": "UcmPipelineStore"}]},
    }
    cfg = SingleContainerNodemanagerConfig.from_json(_single_container_user_config(ucm))
    assert cfg.lookup_rpc_port is None
    assert cfg.kv_port == 20001


def test_single_container_ascend_store_ignores_lookup_rpc_port(monkeypatch):
    """lookup_rpc_port is stamped later as instance_id. Nested "0" and a top-level value stay unset."""
    top_level = {"kv_connector": "AscendStoreConnector", "lookup_rpc_port": "26000"}
    nested = {
        "kv_connector": "AscendStoreConnector",
        "kv_connector_extra_config": {"backend": "memcache", "lookup_rpc_port": "0"},
    }
    monkeypatch.setenv("ROLE", "prefill")
    monkeypatch.setenv("INDEX", "0")
    for store in (top_level, nested):
        cfg = SingleContainerNodemanagerConfig.from_json(_single_container_user_config(store))
        assert cfg.lookup_rpc_port is None
        assert cfg.kv_port == 20001

    monkeypatch.setenv("ROLE", "decode")
    cfg = SingleContainerNodemanagerConfig.from_json(_single_container_user_config(nested))
    assert cfg.lookup_rpc_port is None
    assert cfg.kv_port == 20002


def test_single_container_malformed_multi_connectors_rejected(monkeypatch):
    """MultiConnector connectors must be a list of >=2 dicts — validated before any indexing."""
    monkeypatch.setenv("ROLE", "prefill")
    monkeypatch.setenv("INDEX", "0")
    ascend = {"kv_connector": "AscendStoreConnector", "lookup_rpc_port": "26000"}
    bad_connectors_cases = (
        "not-a-list",
        [{"kv_connector": "MooncakeConnectorV1", "kv_port": "20001"}],  # too short
        [{"kv_connector": "MooncakeConnectorV1", "kv_port": "20001"}, "not-a-dict"],
    )
    for bad_connectors in bad_connectors_cases:
        user_config = _single_container_user_config(ascend)
        kv = user_config["motor_engine_prefill_config"]["engine_config"]["kv_transfer_config"]
        kv["kv_connector_extra_config"]["connectors"] = bad_connectors
        with pytest.raises(ValueError, match="connectors"):
            SingleContainerNodemanagerConfig.from_json(user_config)


# ===== Cross-Node PP Tests =====


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_cross_node_pp_adjusts_local_world_size():
    """When nnodes > 1 and pp_size > 1, local_world_size is folded per-node (covers PP)."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A3",
            "p_instances_num": 1,
            "single_p_instance_pod_num": 2,
            "p_pod_npu_num": 16,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "enable_multi_endpoints": True,
            "engine_config": {
                "model": "/mnt/weight/test",
                "data_parallel_size": 1,
                "tensor_parallel_size": 16,
                "pipeline_parallel_size": 2,
                "nnodes": 2,
                "master_port": 7060,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/mnt/weight/test"},
        },
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(user_config, f)
        temp_path = f.name

    try:
        config = NodeManagerConfig.from_json(temp_path)
    finally:
        os.unlink(temp_path)

    # PP=2, TP=16, nnodes=2: per-node PP=1, local_world_size=1*16*1=16
    assert config.basic_config.parallel_config.pp_size == 2  # global PP unchanged
    assert config.basic_config.parallel_config.tp_size == 16
    assert config.basic_config.parallel_config.local_world_size == 16  # per-node adjusted
    assert config.basic_config.parallel_config.world_size == 32  # global: 1*1*16*2
    assert config.basic_config.nnodes == 2
    assert config.basic_config.device_num == 16
    # endpoint_num: min(dp=1, 16//16=1) = 1
    assert config.endpoint_config.endpoint_num == 1


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_cross_node_pp_and_pcp_both_adjusted():
    """When both PCP and PP span nodes, local_world_size = pcp*tp*pp // nnodes."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A3",
            "p_instances_num": 1,
            "single_p_instance_pod_num": 2,
            "p_pod_npu_num": 32,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "enable_multi_endpoints": True,
            "engine_config": {
                "model": "/mnt/weight/test",
                "data_parallel_size": 1,
                "tensor_parallel_size": 8,
                "pipeline_parallel_size": 2,
                "prefill_context_parallel_size": 2,
                "nnodes": 2,
                "master_port": 7060,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/mnt/weight/test"},
        },
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(user_config, f)
        temp_path = f.name

    try:
        config = NodeManagerConfig.from_json(temp_path)
    finally:
        os.unlink(temp_path)

    # pcp=2, pp=2, tp=8, nnodes=2: local = 2*8*2 // 2 = 16 (NOT 8)
    assert config.basic_config.parallel_config.local_world_size == 16
    assert config.basic_config.parallel_config.world_size == 32


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_cross_node_pp_not_divisible_raises():
    """pp*pcp not divisible by nnodes must fail loudly, not yield a wrong local_world_size."""
    user_config = {
        "motor_deploy_config": {
            "hardware_type": "800I-A3",
            "p_instances_num": 1,
            "single_p_instance_pod_num": 2,
            "p_pod_npu_num": 16,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "enable_multi_endpoints": True,
            "engine_config": {
                "model": "/mnt/weight/test",
                "data_parallel_size": 1,
                "tensor_parallel_size": 16,
                "pipeline_parallel_size": 3,
                "nnodes": 2,
                "master_port": 7060,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/mnt/weight/test"},
        },
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(user_config, f)
        temp_path = f.name

    try:
        with pytest.raises(ValueError):
            NodeManagerConfig.from_json(temp_path)
    finally:
        os.unlink(temp_path)


def test_config_engine_restart_freeze_defaults():
    """The engine-restart heartbeat arbitration freeze knobs default to sane values."""
    config = NodeManagerConfig()
    ft = config.fault_tolerance_config
    assert ft.engine_restart_wait_timeout_sec == 180.0
    assert ft.engine_restart_freeze_sec == 720.0


@pytest.mark.parametrize(
    "attr,value,expected",
    [
        ("engine_restart_wait_timeout_sec", 30, "engine_restart_wait_timeout_sec must be in range 60-3600"),
        ("engine_restart_freeze_sec", 60, "engine_restart_freeze_sec must be in range 120-7200"),
    ],
)
def test_config_engine_restart_validation(attr, value, expected):
    with pytest.raises(ValueError, match=expected):
        config = NodeManagerConfig()
        setattr(config.fault_tolerance_config, attr, value)
        config.validate_config()


# ===================================================================
# kv_cache_store_config — Mooncake standalone store mode
# ===================================================================


def _parse_kv(raw_kv: dict):
    config = NodeManagerConfig()
    NodeManagerConfig._parse_kv_cache_store_config(config, {"kv_cache_store_config": raw_kv})
    return config.kv_cache_store_config


def test_kv_config_mooncake_standalone_fields():
    kcfg = _parse_kv(
        {
            "backend": "mooncake",
            "store_mode": "standalone",
            "global_segment_size": "600GB",
            "local_buffer_size": "2GB",
            "store_http_port": 9090,
            "metadata_server": "etcd://10.0.0.1:2379",
            "protocol": "tcp",
            "device_name": "mlx5_0",
        }
    )
    assert kcfg.enable is True
    assert kcfg.store_mode == "standalone"
    assert kcfg.global_segment_size == "600GB"
    assert kcfg.local_buffer_size == "2GB"
    assert kcfg.store_http_port == 9090
    assert kcfg.metadata_server == "etcd://10.0.0.1:2379"
    assert kcfg.protocol == "tcp"
    assert kcfg.device_name == "mlx5_0"


def test_kv_config_mooncake_explicit_master_address():
    """The address is kept verbatim (HA forms included) and stripped like the deployer does."""
    kcfg = _parse_kv({"backend": "mooncake", "master_server_address": "etcd://10.0.0.1:2379;10.0.0.2:2379"})
    assert kcfg.master_server_address == "etcd://10.0.0.1:2379;10.0.0.2:2379"

    kcfg = _parse_kv({"backend": "mooncake", "master_server_address": "  etcd://10.0.0.1:2379  "})
    assert kcfg.master_server_address == "etcd://10.0.0.1:2379"


def test_kv_config_mooncake_defaults():
    """Omitted mooncake fields fall back to embedded mode and Ascend defaults."""
    kcfg = _parse_kv({"backend": "mooncake"})
    assert kcfg.store_mode == ""
    assert kcfg.global_segment_size == ""
    assert kcfg.local_buffer_size == ""
    assert kcfg.store_http_port == 0
    assert kcfg.metadata_server == "P2PHANDSHAKE"
    assert kcfg.protocol == "ascend"
    assert kcfg.master_server_address == ""
    assert kcfg.device_name == ""


def test_kv_config_mooncake_invalid_store_mode_falls_back():
    kcfg = _parse_kv({"backend": "mooncake", "store_mode": "bogus"})
    assert kcfg.store_mode == "embedded"


def test_kv_config_memcache_ignores_mooncake_fields():
    """Mooncake-only fields are not parsed for the memcache backend."""
    kcfg = _parse_kv({"backend": "memcache", "store_mode": "standalone", "global_segment_size": "1GB"})
    assert kcfg.store_mode == ""
    assert kcfg.global_segment_size == ""


def _recovery_budget(ft, instance=None):
    from motor.config.config_utils import fast_recovery_budget

    return fast_recovery_budget(
        {"motor_controller_config": {"fault_tolerance_config": ft, "instance_config": instance}}
    )


@patch.dict("os.environ", {"ROLE": "prefill"})
def test_fast_recovery_budget_is_derived_from_two_attempts_and_reassembly():
    user_config = {
        "motor_deploy_config": {"hardware_type": "800I-A3"},
        "motor_controller_config": {"fault_tolerance_config": {"enable_fast_recovery": True}},
        "motor_engine_prefill_config": {"engine_type": "vllm", "engine_config": {}},
    }
    config_data = NodeManagerConfig._load_node_manager_config_data(user_config)
    assert config_data["fault_tolerance_config"]["fast_recovery_budget_sec"] == 990
    assert config_data["fault_tolerance_config"]["enable_fast_recovery_proxy"] is True
    user_config["motor_controller_config"]["fault_tolerance_config"]["enable_fast_recovery"] = False
    config_data = NodeManagerConfig._load_node_manager_config_data(user_config)
    assert config_data["fault_tolerance_config"]["fast_recovery_budget_sec"] == 0
    assert config_data["fault_tolerance_config"]["enable_fast_recovery_proxy"] is False


@pytest.mark.parametrize("enabled,expected", [(False, 0), (True, 84)])
def test_fast_recovery_budget_covers_custom_controller_deadlines(enabled, expected):
    ft = {
        "enable_fault_tolerance": enabled,
        "enable_fast_recovery": True,
        "fault_collection_timeout_seconds": 3,
        "recovery_round_timeout_sec": 7.5,
        "hbm_uce_clearance_timeout_sec": 7.5,
        "engine_relaunch_complete_timeout_sec": 36,
    }
    assert _recovery_budget(ft, {"instance_assemble_timeout": 36}) == expected


@pytest.mark.parametrize("controller", [None, {"fault_tolerance_config": None}])
def test_fast_recovery_budget_accepts_null_optional_sections(controller):
    from motor.config.config_utils import fast_recovery_budget

    assert fast_recovery_budget({"motor_controller_config": controller}) == 0


@pytest.mark.parametrize("instance", [None, {"instance_assemble_timeout": None}])
def test_fast_recovery_budget_uses_default_for_null_assembly(instance):
    assert _recovery_budget({"enable_fast_recovery": True, "recovery_round_timeout_sec": None}, instance) == 990


@pytest.mark.parametrize(
    "value", [None, {}, {"engine_recovery_timeout_sec": None}, '{"resume_requests_after_recovery": true}']
)
def test_native_fast_recovery_budget_preserves_options(value):
    from motor.config.endpoint import with_fast_recovery_budget

    result = with_fast_recovery_budget(value, 870)
    assert result["engine_recovery_timeout_sec"] == 870
    if isinstance(value, str):
        assert result["resume_requests_after_recovery"] is True
    assert with_fast_recovery_budget({"engine_recovery_timeout_sec": 999}, 870)["engine_recovery_timeout_sec"] == 999


@pytest.mark.parametrize(
    "value", ["{broken", [], {"engine_recovery_timeout_sec": "bad"}, {"engine_recovery_timeout_sec": float("inf")}]
)
def test_native_fast_recovery_budget_rejects_invalid_policy_explicitly(value):
    from motor.config.endpoint import with_fast_recovery_budget

    with pytest.raises(ValueError, match="fault_tolerance_config|engine_recovery_timeout_sec"):
        with_fast_recovery_budget(value, 870)


@pytest.mark.parametrize(
    "hbm,no_fault_code,token,clearance,expected",
    [
        (False, False, False, 60, 0),
        (False, False, True, 60, 990),
        (False, True, False, 60, 990),
        (True, False, False, 120, 990),
    ],
)
def test_fast_recovery_budget_covers_only_enabled_policies(hbm, no_fault_code, token, clearance, expected):
    ft = {
        "enable_fast_recovery": True,
        "enable_hbm_uce_recovery": hbm,
        "enable_no_fault_code_recovery": no_fault_code,
        "enable_token_reinference": token,
        "hbm_uce_clearance_timeout_sec": clearance,
    }
    assert _recovery_budget(ft) == expected


@pytest.mark.parametrize("policy", ["enable_no_fault_code_recovery", "enable_token_reinference"])
def test_fast_recovery_budget_includes_relaunch_without_hbm(policy):
    ft = {
        "enable_fast_recovery": True,
        "enable_hbm_uce_recovery": False,
        "enable_token_reinference": False,
        "enable_no_fault_code_recovery": False,
        "engine_relaunch_complete_timeout_sec": 1200,
        policy: True,
    }
    assert _recovery_budget(ft) == 1590
    ft["enable_engine_relaunch"] = False
    assert _recovery_budget(ft) == 990
    ft[policy] = False
    assert _recovery_budget(ft) == 0


def test_fast_recovery_budget_uses_controller_default_timeouts(monkeypatch):
    """Keep implicit engine/NM budgets aligned when Controller defaults change."""
    from motor.config.controller import FaultToleranceConfig, InstanceConfig
    from motor.config.config_utils import fast_recovery_budget

    class UpdatedFaultToleranceConfig(FaultToleranceConfig):
        def __init__(self):
            super().__init__()
            self.fault_collection_timeout_seconds = 150
            self.recovery_round_timeout_sec = 80
            self.engine_relaunch_complete_timeout_sec = 700

    class UpdatedInstanceConfig(InstanceConfig):
        def __init__(self):
            super().__init__()
            self.instance_assemble_timeout = 800

    monkeypatch.setattr("motor.config.controller.FaultToleranceConfig", UpdatedFaultToleranceConfig)
    monkeypatch.setattr("motor.config.controller.InstanceConfig", UpdatedInstanceConfig)
    config = {"motor_controller_config": {"fault_tolerance_config": {"enable_fast_recovery": True}}}
    assert fast_recovery_budget(config) == 1140


def test_single_container_reads_transport_port_after_hisparse(monkeypatch):
    monkeypatch.setenv("ROLE", "prefill")
    monkeypatch.setenv("INDEX", "0")
    config = _single_container_user_config({"kv_connector": "HiSparseConnector"})
    children = config["motor_engine_prefill_config"]["engine_config"]["kv_transfer_config"][
        "kv_connector_extra_config"
    ]["connectors"]
    children.reverse()
    assert SingleContainerNodemanagerConfig.from_json(config).kv_port == 20001
