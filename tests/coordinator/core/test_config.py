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
import tempfile
import time

import pytest

from motor.config.coordinator import CoordinatorConfig, SchedulerConfig, SchedulerType, _merge_kv_store_metrics_config
from motor.config.config_utils import resolve_render_enabled


@pytest.mark.parametrize(
    ("detectors", "expected"),
    [
        ({}, False),
        ({"token_repeat": {"enabled": False}}, False),
        ({"token_repeat": {"enabled": True}}, True),
        ({"future_detector": {"enabled": True}}, True),
    ],
)
def test_runtime_guard_is_derived_from_decode_config(tmp_path, detectors, expected):
    config_path = tmp_path / "user_config.json"
    config_path.write_text(
        json.dumps(
            {
                "motor_coordinator_config": {},
                "motor_engine_prefill_config": {
                    "engine_config": {
                        "additional_config": {"runtime_config": {"detector": {"token_repeat": {"enabled": True}}}}
                    }
                },
                "motor_engine_decode_config": {
                    "engine_config": {"additional_config": {"runtime_config": {"detector": detectors}}}
                },
            }
        ),
        encoding="utf-8",
    )
    config = CoordinatorConfig.from_json(str(config_path))
    assert config.runtime_guard_enabled is expected
    assert "runtime_guard_enabled" not in config.to_dict()


def test_runtime_guard_accepts_json_encoded_additional_config_and_requires_restart(tmp_path):
    config_path = tmp_path / "user_config.json"
    additional = {"runtime_config": {"detector": {"logits_finite": {"enabled": True}}}}
    data = {
        "motor_coordinator_config": {},
        "motor_engine_decode_config": {"engine_config": {"additional-config": json.dumps(additional)}},
    }
    config_path.write_text(json.dumps(data), encoding="utf-8")
    config = CoordinatorConfig.from_json(str(config_path))
    assert config.runtime_guard_enabled is True
    additional["runtime_config"]["detector"]["logits_finite"]["enabled"] = False
    data["motor_engine_decode_config"]["engine_config"]["additional-config"] = json.dumps(additional)
    config_path.write_text(json.dumps(data), encoding="utf-8")
    config.last_modified = 0
    assert config.reload()
    assert config.runtime_guard_enabled is True
    assert CoordinatorConfig.from_json(str(config_path)).runtime_guard_enabled is False


def test_standalone_coordinator_config_needs_no_engine_or_controller_sections(tmp_path):
    """A single-model standalone file loads without control-plane sections."""
    config_path = tmp_path / "standalone.json"
    config_path.write_text(
        json.dumps(
            {
                "motor_coordinator_config": {
                    "aigw": {"id": "test-model", "p_max_seqlen": 4096, "d_max_seqlen": 4096},
                    "scheduler_config": {"scheduler_type": "load_balance"},
                }
            }
        ),
        encoding="utf-8",
    )

    config = CoordinatorConfig.from_json(str(config_path))

    assert config.get_aigw_models()["id"] == "test-model"


def test_native_count_limits_load_from_user_config(tmp_path):
    path = tmp_path / "user_config.json"
    limits = {"max_inflight": 3, "timeout_seconds": 1.5}
    path.write_text(json.dumps({"motor_coordinator_config": {"count_tokens_config": limits}}), encoding="utf-8")
    config = CoordinatorConfig.from_json(str(path))
    assert config.count_tokens_config.max_inflight == 3
    assert config.count_tokens_config.timeout_seconds == 1.5


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_inflight", 0),
        ("max_inflight", True),
        ("max_inflight", 1.5),
        ("timeout_seconds", 0),
        ("timeout_seconds", float("nan")),
        ("timeout_seconds", float("inf")),
    ],
)
def test_reject_invalid_native_count_limits(key, value):
    config = CoordinatorConfig()
    setattr(config.count_tokens_config, key, value)
    with pytest.raises(ValueError, match=f"count_tokens_config[.]{key}"):
        config.validate_config()


def test_controller_integration_enabled_is_ignored_when_present(tmp_path):
    """Legacy standalone configs may still carry the removed key; it is ignored."""
    config_path = tmp_path / "legacy-standalone.json"
    config_path.write_text(
        json.dumps({"motor_coordinator_config": {"controller_integration_enabled": False}}),
        encoding="utf-8",
    )

    config = CoordinatorConfig.from_json(str(config_path))

    assert not hasattr(config, "controller_integration_enabled")


@pytest.fixture
def _temp_json_file():
    """Fixture for temporary JSON file that gets cleaned up."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".coordinator.json", delete=False) as f:
        _fpath = f.name

    yield _fpath

    try:
        os.remove(_fpath)
    except FileNotFoundError:
        pass


@pytest.fixture
def sample_config_data():
    """Sample configuration data for testing"""
    return {
        "logging_config": {"log_level": "DEBUG", "log_max_line_length": 4096},
        "exception_config": {"max_retry": 10},
        "scheduler_config": {"deploy_mode": "single_node"},
        "api_key_config": {"enable_api_key": True},
    }


# Complete configuration template for testing
COMPLETE_CONFIG = {
    "logging_config": {
        "log_level": "DEBUG",
        "log_max_line_length": 4096,
        "log_file": "/tmp/test.log",
        "log_format": "%(levelname)s [%(filename)s:%(lineno)d] %(message)s",
        "log_date_format": "%Y-%m-%d %H:%M:%S",
    },
    "prometheus_metrics_config": {"reuse_time": 3},
    "exception_config": {
        "max_retry": 5,
        "retry_delay": 0.2,
        "first_token_timeout": 600,
        "decode_first_token_timeout": 480,
        "infer_timeout": 3600,
    },
    "tls_config": {},
    "scheduler_config": {"deploy_mode": "single_node", "scheduler_type": "load_balance"},
    "timeout_config": {
        "request_timeout": 30,
        "connection_timeout": 10,
        "read_timeout": 15,
        "write_timeout": 15,
        "keep_alive_timeout": 60,
        "engine_client_keepalive_expiry": 3.0,
    },
    "api_key_config": {
        "enable_api_key": True,
        "valid_keys": ["key1", "key2"],
        "header_name": "X-API-Key",
        "key_prefix": "Bearer ",
        "skip_paths": ["/liveness", "/metrics"],
    },
    "rate_limit_config": {
        "enable_rate_limit": True,
        "max_requests": 100,
        "window_size": 60,
        "scope": "global",
        "skip_paths": ["/liveness"],
        "error_message": "Rate limit exceeded",
        "error_status_code": 429,
    },
    "standby_config": {
        "enable_master_standby": True,
        "master_standby_check_interval": 5,
        "master_lock_ttl": 60,
        "master_lock_retry_interval": 5,
        "master_lock_max_failures": 3,
        "master_lock_key": "/master/lock",
    },
    "etcd_config": {"etcd_host": "localhost", "etcd_port": 2379, "etcd_timeout": 5, "enable_etcd_persistence": True},
    "api_config": {
        "coordinator_api_host": "127.0.0.1",
        "coordinator_api_infer_port": 1026,
        "coordinator_api_mgmt_port": 1025,
    },
}


def test_default_config_initialization():
    """Test default configuration initialization"""
    config = CoordinatorConfig()

    # Verify default values
    assert config.logging_config.log_level == "INFO"
    assert config.logging_config.log_max_line_length == 8192
    assert config.prometheus_metrics_config.reuse_time == 3
    assert config.exception_config.max_retry == 5
    assert config.exception_config.reschedule_enabled is False
    assert not hasattr(config.exception_config, "recompute_enabled")
    assert config.exception_config.first_token_timeout == 600
    assert config.exception_config.decode_first_token_timeout == 480
    assert not hasattr(config.scheduler_config, "deploy_mode")
    assert config.scheduler_config.prefill_scheduler_type.value == "load_balance"
    assert config.scheduler_config.decode_scheduler_type.value == "load_balance"
    assert config.timeout_config.request_timeout == 30
    assert config.timeout_config.engine_client_keepalive_expiry == 3.0
    assert config.api_key_config.enable_api_key is False
    assert config.mgmt_api_key_config.enable_api_key is False
    assert config.rate_limit_config.enable_rate_limit is False
    assert config.api_config.coordinator_api_infer_port == 1025
    assert config.api_config.coordinator_api_mgmt_port == 1026
    assert config.render_config.enable_token_only_decode is False
    assert config.render_config.backend == "rust"
    assert config.render_config.launch_args == {}
    assert config.token_obfuscation_config.enable is False
    assert config.token_obfuscation_config.vocab_size == 0
    assert config.token_obfuscation_config.seed_content == ""
    assert config.token_obfuscation_config.token_white_list == []
    assert config.dual_active_enabled is False


@pytest.fixture
def dual_coordinator(monkeypatch):
    monkeypatch.setenv("ROLE", "controller")
    config = CoordinatorConfig()
    config.dual_active_config.enable_dual_active = True
    return config


@pytest.mark.parametrize(
    "settings,error",
    [
        ({key: "false"}, f"{key} must be a bool")
        for key in ("enable_dual_active", "enable_incremental_sync", "enable_staggered_scheduling")
    ]
    + [
        ({key: value}, rf"dual_active_config\.{key}")
        for key in ("sync_window_ms", "sync_change_threshold", "quiet_window_ms")
        for value in (True, 0, -1, 1.5, "10", None)
    ]
    + [({"quiet_window_ms": 9}, "quiet_window_ms must be >= sync_window_ms")]
    + [
        ({"full_sync_interval_ms": full, "peer_discovery_interval_seconds": discovery}, "dual_active_config")
        for full, discovery in ((49, 5), (True, 1), (50, 0.99), (500, float("inf")), (500, True))
    ],
)
def test_invalid_dual_setting(dual_coordinator, settings, error):
    for field, value in settings.items():
        setattr(dual_coordinator.dual_active_config, field, value)
    with pytest.raises(ValueError, match=error):
        dual_coordinator.validate_config()


def test_only_coordinator_requires_explicit_peer_identity(monkeypatch, dual_coordinator):
    dual = dual_coordinator.dual_active_config
    dual.peer_service = dual.cluster_id = dual.pod_ip = dual.pod_uid = ""
    monkeypatch.setenv("ROLE", "coordinator")
    with pytest.raises(ValueError, match="dual_active_config.peer_service is required"):
        dual_coordinator.validate_config()
    monkeypatch.setenv("ROLE", "controller")
    dual_coordinator.validate_config()


def test_standby_takes_precedence_over_dual(monkeypatch, dual_coordinator):
    monkeypatch.setenv("ROLE", "coordinator")
    dual = dual_coordinator.dual_active_config
    dual.peer_service = "coordinator-peer.ns.svc.cluster.local"
    dual.cluster_id = "infer-service-a"
    dual.pod_ip = "10.0.0.1"
    dual.pod_uid = "pod-a"
    dual_coordinator.validate_config()
    assert dual_coordinator.dual_active_enabled
    dual_coordinator.standby_config.enable_master_standby = True
    dual.peer_service = ""
    dual_coordinator.validate_config()
    assert not dual_coordinator.dual_active_enabled


def test_token_obfuscation_requires_vocab_size_or_model_dir() -> None:
    """Unset vocab_size is read from config.json; without a model directory it must be given."""
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.token_white_list = [151643]

    with pytest.raises(ValueError, match="vocab_size must be explicitly configured or resolvable"):
        config.validate_config()


def test_token_obfuscation_vocab_size_optional_with_model_dir() -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.token_white_list = [151643]
    config.engine_model_paths = ["/data/weights/model-obf"]

    config.validate_config()


def test_token_obfuscation_vocab_size_rejects_multiple_model_dirs() -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.token_white_list = [151643]
    config.engine_model_paths = ["/data/weights/a-obf", "/data/weights/b-obf"]

    with pytest.raises(ValueError, match="vocab_size must be explicitly configured or resolvable"):
        config.validate_config()

    config.token_obfuscation_config.model_path = "/data/weights/a-obf"
    config.validate_config()


def test_token_obfuscation_requires_explicit_white_list() -> None:
    """The white list is model-specific, so it must not be preset in code."""
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.vocab_size = 151936

    with pytest.raises(ValueError, match="token_white_list must be explicitly configured"):
        config.validate_config()

    config.token_obfuscation_config.token_white_list = [151643, 198]
    config.validate_config()


def test_token_obfuscation_rejects_white_list_out_of_vocab() -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.vocab_size = 100
    config.token_obfuscation_config.token_white_list = [99]
    config.validate_config()

    config.token_obfuscation_config.token_white_list = [100]
    with pytest.raises(ValueError, match="integer token ids within vocab_size"):
        config.validate_config()


def test_token_obfuscation_requires_render() -> None:
    config = CoordinatorConfig()
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True

    with pytest.raises(ValueError, match="requires render_config.enable=true"):
        config.validate_config()


@pytest.mark.parametrize("image_obfuscation", [False, True])
def test_obfuscation_requires_token_only_decode(image_obfuscation: bool) -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    if image_obfuscation:
        config.token_obfuscation_config.image_config.enable = True

    with pytest.raises(ValueError, match="requires render_config.enable_token_only_decode=true"):
        config.validate_config()


def test_token_obfuscation_requires_explicit_seed() -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.enable = True

    with pytest.raises(ValueError, match="seed_content must be explicitly configured"):
        config.validate_config()


def test_image_obfuscation_ignored_when_master_switch_off() -> None:
    """image_config is nested under token_obfuscation_config; outer enable=false skips it."""
    config = CoordinatorConfig()
    config.token_obfuscation_config.enable = False
    config.token_obfuscation_config.image_config.enable = True

    config.validate_config()


def test_image_obfuscation_requires_render() -> None:
    """Image permutation runs on the Render payload, so Render must be enabled."""
    config = CoordinatorConfig()
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.image_config.enable = True

    with pytest.raises(ValueError, match="image_config requires render_config.enable=true"):
        config.validate_config()


def test_image_obfuscation_requires_explicit_seed() -> None:
    """Image client permutes the same seed, so an empty seed must be rejected too."""
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.image_config.enable = True

    with pytest.raises(ValueError, match="seed_content must be explicitly configured"):
        config.validate_config()


def test_image_obfuscation_requires_geometry_or_model_dir() -> None:
    """Unset geometry is read from the served weights directory; without one it must be given."""
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.image_config.enable = True

    with pytest.raises(ValueError, match=r"image_config requires explicit geometry \(patch_size"):
        config.validate_config()


def test_image_obfuscation_geometry_optional_with_model_dir() -> None:
    """A served model directory makes the geometry optional (resolved from the model files)."""
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.vocab_size = 151936
    config.token_obfuscation_config.token_white_list = [151643]
    config.token_obfuscation_config.image_config.enable = True
    config.engine_model_paths = ["/data/weights/model-obf"]

    config.validate_config()


def test_image_obfuscation_model_path_makes_geometry_optional() -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.vocab_size = 151936
    config.token_obfuscation_config.token_white_list = [151643]
    config.token_obfuscation_config.image_config.enable = True
    config.token_obfuscation_config.image_config.model_path = "/data/weights/model-obf"

    config.validate_config()


def test_image_obfuscation_explicit_geometry_wins_over_model_dir() -> None:
    """Explicitly configured fields stay untouched, so no model directory is required."""
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.vocab_size = 151936
    config.token_obfuscation_config.token_white_list = [151643]
    image_config = config.token_obfuscation_config.image_config
    image_config.enable = True
    image_config.patch_size = 16
    image_config.merge_size = 2
    image_config.temporal_patch_size = 2
    image_config.longest_edge = 16777216
    image_config.shortest_edge = 65536

    config.validate_config()


def test_image_obfuscation_rejects_inverted_edge_range() -> None:
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.token_obfuscation_config.enable = True
    config.render_config.backend = "python"
    config.render_config.enable_token_only_decode = True
    config.token_obfuscation_config.seed_content = "seed"
    config.token_obfuscation_config.vocab_size = 151936
    config.token_obfuscation_config.token_white_list = [151643]
    image_config = config.token_obfuscation_config.image_config
    image_config.enable = True
    image_config.patch_size = 16
    image_config.merge_size = 2
    image_config.temporal_patch_size = 2
    image_config.shortest_edge = 16777216
    image_config.longest_edge = 65536

    with pytest.raises(ValueError, match="longest_edge must be greater than or equal to shortest_edge"):
        config.validate_config()


def test_from_json_collects_engine_model_paths(_temp_json_file) -> None:
    """Engine sections expose the served weights directory for data-obfuscation auto-reading."""
    raw = {
        "motor_coordinator_config": {"scheduler_config": {"deploy_mode": "single_node"}},
        "motor_engine_prefill_config": {"engine_config": {"model": "/data/weights/shared-obf"}},
        "motor_engine_decode_config": {"engine_config": {"model": "/data/weights/shared-obf"}},
        "motor_engine_union_config": {"model_config": {"model_path": "/data/weights/legacy-obf"}},
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(raw, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.engine_model_paths == ["/data/weights/shared-obf", "/data/weights/legacy-obf"]


def test_from_json_success(_temp_json_file):
    """Test loading configuration from valid JSON file"""
    test_config = {
        "logging_config": {"log_level": "DEBUG", "log_max_line_length": 4096},
        "exception_config": {"max_retry": 10},
        "scheduler_config": {"deploy_mode": "single_node"},
        "api_key_config": {
            "enable_api_key": True,
            "valid_keys": ["test-key"],
            "header_name": "X-API-Key",
            "key_prefix": "Bearer ",
        },
        "mgmt_api_key_config": {
            "enable_api_key": True,
            "api_key_file": "/run/secrets/motor-mgmt-api-key",
        },
        "rate_limit_config": {
            "enable_rate_limit": True,
            "max_requests": 100,
            "window_size": 60,
            "error_status_code": 429,
        },
    }

    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.logging_config.log_level == "DEBUG"
    assert config.logging_config.log_max_line_length == 4096
    assert config.exception_config.max_retry == 10
    assert not hasattr(config.scheduler_config, "deploy_mode")
    assert config.api_key_config.enable_api_key is True
    assert config.mgmt_api_key_config.enable_api_key is True
    assert config.mgmt_api_key_config.api_key_file == "/run/secrets/motor-mgmt-api-key"
    assert config.rate_limit_config.enable_rate_limit is True
    assert config.config_path == _temp_json_file


def test_from_json_migrates_deprecated_recompute_config(_temp_json_file, caplog):
    test_config = {
        "exception_config": {
            "recompute_enabled": False,
            "recompute_max_retry": 9,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.exception_config.reschedule_enabled is False
    assert not hasattr(config.exception_config, "recompute_max_retry")
    assert "recompute_enabled is deprecated" in caplog.text
    assert "recompute_max_retry is no longer supported" in caplog.text


def test_from_json_warns_and_ignores_removed_agent_hint_config(_temp_json_file, caplog):
    """Removed lifecycle and status knobs stay rejected by schema but warn explicitly."""
    test_config = {
        "agent_status_config": {"require_infer_auth": True},
        "kvc_lifecycle_config": {
            "pin_ttl_s": 60,
            "idle_offload_s": 30,
            "idle_evict_s": 45,
            "offload_kv_usage_high_water": 0.8,
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    with caplog.at_level("WARNING"):
        config = CoordinatorConfig.from_json(_temp_json_file)

    assert not hasattr(config.agent_status_config, "require_infer_auth")
    assert not hasattr(config.kvc_lifecycle_config, "pin_ttl_s")
    assert not hasattr(config.kvc_lifecycle_config, "idle_offload_s")
    assert not hasattr(config.kvc_lifecycle_config, "idle_evict_s")
    assert not hasattr(config.kvc_lifecycle_config, "offload_kv_usage_high_water")
    assert "agent_status_config.require_infer_auth is deprecated and ignored" in caplog.text
    assert "kvc_lifecycle_config.pin_ttl_s is deprecated and ignored" in caplog.text
    assert "kvc_lifecycle_config.idle_offload_s is deprecated and ignored" in caplog.text
    assert "kvc_lifecycle_config.idle_evict_s is deprecated and ignored" in caplog.text
    assert "kvc_lifecycle_config.offload_kv_usage_high_water is deprecated and ignored" in caplog.text


def test_new_reschedule_config_takes_precedence_over_deprecated_alias(_temp_json_file):
    test_config = {
        "exception_config": {
            "recompute_enabled": False,
            "reschedule_config": {"enable": True},
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.exception_config.reschedule_enabled is True


def test_from_json_maps_hybrid_instances(_temp_json_file):
    """Test PD hybrid deploy config maps hybrid instances for runtime compatibility"""
    user_config = {
        "motor_deploy_config": {
            "hybrid_instances_num": 3,
            "single_hybrid_instance_pod_num": 1,
            "hybrid_pod_npu_num": 4,
        },
        "motor_coordinator_config": {
            "scheduler_config": {
                "deploy_mode": "single_node",
            }
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "model_config": {
                "model_name": "qwen3-8B",
                "model_path": "/mnt/weight/qwen3_8B",
                "npu_mem_utils": 0.9,
                "parallel_config": {"dp_size": 2, "tp_size": 2, "pp_size": 1},
            },
            "engine_config": {"max_model_len": 2048},
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert not hasattr(config.scheduler_config, "deploy_mode")
    assert config.deploy_config.hybrid_instances_num == 3
    assert config.deploy_config.single_hybrid_instance_pod_num == 1
    assert config.deploy_config.hybrid_pod_npu_num == 4
    assert config.deploy_config.p_instances_num == 3
    assert config.deploy_config.d_instances_num == 3


def test_from_json_builds_aigw_from_union_config(_temp_json_file):
    """PD hybrid: auto-build aigw metadata from motor_engine_union_config."""
    user_config = {
        "motor_coordinator_config": {},
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "qwen3-8B",
                "max_model_len": 4096,
            },
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.aigw_model is not None
    assert config.aigw_model["id"] == "qwen3-8B"
    assert config.aigw_model["object"] == "model"
    assert config.aigw_model["owned_by"] == "motor"
    assert config.aigw_model["p_max_seqlen"] == 4096
    assert config.aigw_model["d_max_seqlen"] == 4096
    assert config.aigw_model["slo_ttft"] == 1000
    assert config.aigw_model["slo_tpot"] == 50


def test_from_json_builds_aigw_from_pd_over_union(_temp_json_file):
    """When both PD and union exist, prefer prefill/decode for aigw (same as historical PD path)."""
    user_config = {
        "motor_coordinator_config": {},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "pd-model",
                "max_model_len": 8192,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "pd-model",
                "max_model_len": 4096,
            },
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "union-model",
                "max_model_len": 2048,
            },
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.aigw_model["id"] == "pd-model"
    assert config.aigw_model["p_max_seqlen"] == 8192
    assert config.aigw_model["d_max_seqlen"] == 4096


def test_from_json_explicit_aigw_merges_with_union_defaults(_temp_json_file):
    """Explicit aigw fields are kept; missing fields still filled from union path."""
    user_config = {
        "motor_coordinator_config": {
            "aigw": {
                "id": "custom-id",
                "slo_ttft": 2000,
            }
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "qwen3-8B",
                "max_model_len": 2048,
            },
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.aigw_model["id"] == "custom-id"
    assert config.aigw_model["p_max_seqlen"] == 2048
    assert config.aigw_model["d_max_seqlen"] == 2048
    assert config.aigw_model["slo_ttft"] == 2000
    assert config.aigw_model["slo_tpot"] == 50


def test_from_json_union_missing_engine_config_logs_available_keys(_temp_json_file, caplog):
    """Union without engine_config should warn with available section keys."""
    user_config = {
        "motor_coordinator_config": {},
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "model_config": {"model_name": "qwen3-8B"},
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    with caplog.at_level("WARNING"):
        config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.aigw_model is None
    assert any("Failed to build aigw model metadata" in record.message for record in caplog.records)
    assert any("engine_config" in record.message and "Available keys" in record.message for record in caplog.records)


def test_from_json_maps_pd_fallback_switch_from_scheduler_config(_temp_json_file):
    user_config = {
        "motor_deploy_config": {
            "p_instances_num": 1,
            "d_instances_num": 1,
        },
        "motor_coordinator_config": {
            "scheduler_config": {
                "enable_pd_separation_fallback_to_hybrid": False,
            }
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.scheduler_config.enable_pd_separation_fallback_to_hybrid is False


@pytest.mark.parametrize(
    ("role", "section", "expected"),
    [
        ("prefill", {"engine_config": {"pipeline_parallel_size": 2}}, False),
        ("decode", {"engine_config": {"pipeline-parallel-size": 2}}, False),
        ("prefill", {"model_config": {"parallel_config": {"pp_size": 2}}}, False),
        ("decode", {"engine_config": {"additional_config": {"recompute_scheduler_enable": True}}}, False),
        (
            "decode",
            {"engine_config": {"additional-config": {"scheduler_config": {"recompute_scheduler_enable": "True"}}}},
            False,
        ),
        (
            "decode",
            {"engine_config": {"additional_config": '{"scheduler_config": {"recompute_scheduler_enable": true}}'}},
            False,
        ),
        ("decode", {"engine_config": {"additional_config": {"recompute_scheduler_enable": "False"}}}, True),
        (
            "decode",
            {"engine_config": {"additional_config": {"scheduler_config": {"recompute_scheduler_enable": False}}}},
            True,
        ),
        ("prefill", {"engine_config": {"additional_config": {"recompute_scheduler_enable": True}}}, True),
        ("union", {"engine_config": {"pipeline_parallel_size": 2}}, True),
        ("decode", {"engine_config": {"pipeline_parallel_size": 1}}, True),
        ("decode", {}, True),
    ],
)
def test_pd_fallback_is_disabled_for_incompatible_engine_features(tmp_path, role, section, expected):
    """PP on either PD leg or Decode recompute must override even an explicit opt-in."""
    scheduler = {"enable_pd_separation_fallback_to_hybrid": True}
    data = {"motor_coordinator_config": {"scheduler_config": scheduler}, f"motor_engine_{role}_config": section}
    path = tmp_path / "user_config.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    config = CoordinatorConfig.from_json(str(path))

    assert config.scheduler_config.enable_pd_separation_fallback_to_hybrid is expected
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_pd_fallback_guard_is_reapplied_on_reload(tmp_path):
    path = tmp_path / "user_config.json"
    data = {"motor_coordinator_config": {}, "motor_engine_prefill_config": {"engine_config": {}}}
    path.write_text(json.dumps(data), encoding="utf-8")
    config = CoordinatorConfig.from_json(str(path))
    assert config.scheduler_config.enable_pd_separation_fallback_to_hybrid

    for pp_size in (2, 1):
        data["motor_engine_prefill_config"]["engine_config"]["pipeline_parallel_size"] = pp_size
        path.write_text(json.dumps(data), encoding="utf-8")
        config.last_modified = 0
        assert config.reload()
        assert config.scheduler_config.enable_pd_separation_fallback_to_hybrid is (pp_size == 1)


def test_from_json_with_invalid_json(_temp_json_file):
    """Test loading configuration from invalid JSON file"""
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        f.write("invalid json content")

    # Should use default configuration instead of raising exception
    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config is not None
    assert config.api_config.coordinator_api_infer_port == 1025  # default value


def test_from_json_file_not_found():
    """Test loading configuration from non-existent file"""
    # Should use default configuration instead of raising exception
    config = CoordinatorConfig.from_json("/non/existent/file.json")
    assert config is not None
    assert config.api_config.coordinator_api_infer_port == 1025  # default value


def test_from_json_loads_precision_detection_config_top_level(_temp_json_file):
    """``precision_detection_config`` merges from flat coordinator JSON."""
    test_config = {
        "precision_detection_config": {
            "precision_check_enabled": True,
            "interval_seconds": 45.5,
            "logprobs_count": 3,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.precision_detection_config.precision_check_enabled is True
    assert config.precision_detection_config.interval_seconds == 45.5
    assert config.precision_detection_config.logprobs_count == 3


def test_from_json_loads_precision_detection_config_motor_coordinator_wrapper(_temp_json_file):
    """``precision_detection_config`` loads from ``motor_coordinator_config`` user config shape."""
    wrapped = {
        "motor_coordinator_config": {
            "precision_detection_config": {
                "precision_check_enabled": True,
                "interval_seconds": 60.0,
                "logprobs_count": 2,
            }
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(wrapped, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.precision_detection_config.precision_check_enabled is True
    assert config.precision_detection_config.interval_seconds == 60.0
    assert config.precision_detection_config.logprobs_count == 2


def test_from_json_loads_deprecated_token_sampling_config(_temp_json_file):
    """``token_sampling_config`` remains accepted for old user config files."""
    test_config = {
        "token_sampling_config": {
            "precision_check_enabled": True,
            "interval_seconds": 45.5,
            "logprobs_count": 3,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.precision_detection_config.precision_check_enabled is True
    assert config.precision_detection_config.interval_seconds == 45.5
    assert config.precision_detection_config.logprobs_count == 3


def test_from_json_precision_detection_config_precedes_deprecated_token_sampling_config(_temp_json_file):
    """New user-facing config wins when both old and new names are present."""
    test_config = {
        "precision_detection_config": {
            "precision_check_enabled": True,
            "interval_seconds": 60.0,
            "logprobs_count": 5,
        },
        "token_sampling_config": {
            "precision_check_enabled": False,
            "interval_seconds": 10.0,
            "logprobs_count": 1,
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.precision_detection_config.precision_check_enabled is True
    assert config.precision_detection_config.interval_seconds == 60.0
    assert config.precision_detection_config.logprobs_count == 5


def test_to_dict_uses_precision_detection_config_name():
    config_dict = CoordinatorConfig().to_dict()

    assert "precision_detection_config" in config_dict
    assert "token_sampling_config" not in config_dict


def test_precision_detection_config_validation_non_positive_interval():
    with pytest.raises(ValueError, match="precision_detection_config.interval_seconds"):
        c = CoordinatorConfig()
        c.precision_detection_config.interval_seconds = 0
        c.validate_config()


def test_precision_detection_config_validation_non_positive_logprobs():
    with pytest.raises(ValueError, match="precision_detection_config.logprobs_count"):
        c = CoordinatorConfig()
        c.precision_detection_config.logprobs_count = 0
        c.validate_config()


def test_precision_detection_config_validation_non_positive_precision_threshold():
    with pytest.raises(ValueError, match="precision_detection_config.precision_issue_threshold"):
        c = CoordinatorConfig()
        c.precision_detection_config.precision_issue_threshold = 0
        c.validate_config()


def test_precision_detection_config_validation_non_positive_probe_attempts():
    with pytest.raises(ValueError, match="precision_detection_config.probe_max_attempts"):
        c = CoordinatorConfig()
        c.precision_detection_config.probe_max_attempts = 0
        c.validate_config()


def test_precision_detection_config_validation_non_positive_probe_timeout():
    with pytest.raises(ValueError, match="precision_detection_config.probe_timeout_seconds"):
        c = CoordinatorConfig()
        c.precision_detection_config.probe_timeout_seconds = 0
        c.validate_config()


def test_circuit_config_defaults():
    """Absent ``circuit_config`` keeps default enable/3/30s probe interval."""
    config = CoordinatorConfig()
    assert config.circuit_config.enable is True
    assert config.circuit_config.failure_threshold == 3
    assert config.circuit_config.probe_interval_s == 30.0
    assert config.circuit_config.probe_timeout_s == 20.0


def test_from_json_warns_removed_circuit_timeouts(_temp_json_file, caplog):
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump({"circuit_config": {"base_timeout_s": 5, "max_timeout_s": 60}}, f)
    assert CoordinatorConfig.from_json(_temp_json_file).circuit_config.probe_interval_s == 30.0
    for key in ("base_timeout_s", "max_timeout_s"):
        assert f"circuit_config.{key} is deprecated and ignored, use probe_interval_s" in caplog.text


def test_from_json_loads_circuit_config_top_level(_temp_json_file):
    """``circuit_config`` merges from flat coordinator JSON."""
    test_config = {
        "circuit_config": {
            "enable": False,
            "failure_threshold": 5,
            "probe_interval_s": 10.0,
            "probe_timeout_s": 4.5,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.circuit_config.enable is False
    assert config.circuit_config.failure_threshold == 5
    assert config.circuit_config.probe_interval_s == 10.0
    assert config.circuit_config.probe_timeout_s == 4.5


def test_from_json_loads_circuit_config_motor_coordinator_wrapper(_temp_json_file):
    """``circuit_config`` loads from ``motor_coordinator_config`` user config shape."""
    wrapped = {
        "motor_coordinator_config": {
            "circuit_config": {
                "enable": False,
                "failure_threshold": 5,
                "probe_interval_s": 10.0,
                "probe_timeout_s": 4.5,
            }
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(wrapped, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.circuit_config.enable is False
    assert config.circuit_config.failure_threshold == 5
    assert config.circuit_config.probe_interval_s == 10.0
    assert config.circuit_config.probe_timeout_s == 4.5


def test_from_json_absent_circuit_config_keeps_defaults(_temp_json_file):
    """A user config without ``circuit_config`` leaves defaults untouched."""
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump({"motor_coordinator_config": {"exception_config": {"max_retry": 2}}}, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.circuit_config.enable is True
    assert config.circuit_config.failure_threshold == 3
    assert config.circuit_config.probe_interval_s == 30.0
    assert config.circuit_config.probe_timeout_s == 20.0


def test_circuit_config_validation_non_positive_failure_threshold():
    with pytest.raises(ValueError, match="circuit_config.failure_threshold"):
        c = CoordinatorConfig()
        c.circuit_config.failure_threshold = 0
        c.validate_config()


@pytest.mark.parametrize("field", ["probe_interval_s", "probe_timeout_s"])
def test_circuit_config_validation_non_positive_probe_time(field):
    with pytest.raises(ValueError, match=f"circuit_config.{field}"):
        c = CoordinatorConfig()
        setattr(c.circuit_config, field, 0)
        c.validate_config()


def test_config_validation_success():
    """Test successful configuration validation"""
    config = CoordinatorConfig()
    # Should not raise any exception
    config.validate_config()


def test_config_validation_rejects_enabled_management_auth_without_key_file():
    config = CoordinatorConfig()
    config.mgmt_api_key_config.enable_api_key = True

    with pytest.raises(ValueError, match="api_key_file cannot be empty"):
        config.validate_config()


@pytest.mark.parametrize(
    "param,value,expected_error",
    [
        ("log_max_line_length", -1, "log_max_line_length must be greater than 0"),
        ("max_retry", -1, "max_retry cannot be negative"),
        ("max_retry", "abc", "max_retry must be a number, got str"),
        ("max_retry", True, "max_retry must be a number, got bool"),
        ("retry_delay", -0.1, "retry_delay must be greater than 0"),
        ("first_token_timeout", -1, "first_token_timeout must be greater than 0"),
        ("decode_first_token_timeout", 0, "decode_first_token_timeout must be greater than 0"),
        ("infer_timeout", 0, "infer_timeout must be greater than 0"),
        ("request_timeout", -1, "request_timeout must be greater than 0"),
        ("connection_timeout", 0, "connection_timeout must be greater than 0"),
        ("read_timeout", -1, "read_timeout must be greater than 0"),
        ("write_timeout", 0, "write_timeout must be greater than 0"),
        ("keep_alive_timeout", -1, "keep_alive_timeout must be greater than 0"),
        ("engine_client_keepalive_expiry", 0, "engine_client_keepalive_expiry must be greater than 0"),
        ("coordinator_api_infer_port", 0, "coordinator_api_infer_port must be in range 1-65535"),
        ("coordinator_api_mgmt_port", 65536, "coordinator_api_mgmt_port must be in range 1-65535"),
        ("max_requests", -1, "max_requests must be greater than 0"),
        ("window_size", 0, "window_size must be greater than 0"),
        ("error_status_code", 99, "error_status_code must be in range 100-599"),
        ("error_status_code", 600, "error_status_code must be in range 100-599"),
        ("reuse_time", 0, "reuse_time must be greater than 0"),
        ("master_standby_check_interval", -1, "master_standby_check_interval must be greater than 0"),
        ("etcd_port", 0, "etcd_port must be in range 1-65535"),
        ("etcd_timeout", 0, "etcd_timeout must be greater than 0"),
    ],
)
def test_config_validation_errors(param, value, expected_error):
    """Test various configuration validation errors"""
    with pytest.raises(ValueError, match=expected_error):
        config = CoordinatorConfig()
        if param in ["log_max_line_length"]:
            setattr(config.logging_config, param, value)
        elif param in [
            "max_retry",
            "retry_delay",
            "first_token_timeout",
            "decode_first_token_timeout",
            "infer_timeout",
        ]:
            setattr(config.exception_config, param, value)
        elif param in [
            "request_timeout",
            "connection_timeout",
            "read_timeout",
            "write_timeout",
            "keep_alive_timeout",
            "engine_client_keepalive_expiry",
        ]:
            setattr(config.timeout_config, param, value)
        elif param in ["coordinator_api_infer_port", "coordinator_api_mgmt_port"]:
            setattr(config.api_config, param, value)
        elif param in ["max_requests", "window_size", "error_status_code"]:
            setattr(config.rate_limit_config, param, value)
        elif param in ["reuse_time"]:
            setattr(config.prometheus_metrics_config, param, value)
        elif param in ["master_standby_check_interval"]:
            setattr(config.standby_config, param, value)
        elif param in ["etcd_port", "etcd_timeout"]:
            setattr(config.etcd_config, param, value)
        elif param in ["query_encoding"]:
            setattr(config.scheduler_config.kv_conductor_config, param, value)
        config.validate_config()


@pytest.mark.parametrize("port", [1025, 1026, 1027, 12000, 12003])
def test_dual_peer_port_conflict(dual_coordinator, port):
    dual_coordinator.dual_active_config.peer_port = port
    with pytest.raises(ValueError, match="peer_port conflicts"):
        dual_coordinator.validate_config()
    dual_coordinator.standby_config.enable_master_standby = True
    dual_coordinator.validate_config()


def test_worker_metaserver_base_port_defaults_to_12000():
    config = CoordinatorConfig()
    assert config.inference_workers_config.worker_metaserver_base_port == 12000
    config.validate_config()


def test_worker_metaserver_base_port_zero_is_disabled():
    config = CoordinatorConfig()
    config.inference_workers_config.worker_metaserver_base_port = 0
    config.validate_config()


def test_worker_metaserver_base_port_overflow_is_rejected():
    config = CoordinatorConfig()
    config.inference_workers_config.num_workers = 4
    config.inference_workers_config.worker_metaserver_base_port = 65534
    with pytest.raises(ValueError, match="worker_metaserver_base_port \\+ num_workers - 1"):
        config.validate_config()


def test_worker_metaserver_startup_allows_unspecified_listen_host_without_pod_ip(monkeypatch):
    """Listen 0.0.0.0 is valid; unreachable callback host is checked only on Trigger."""
    monkeypatch.delenv("POD_IP", raising=False)
    config = CoordinatorConfig()
    config.api_config.coordinator_api_host = "0.0.0.0"

    config.validate_config()


def test_worker_metaserver_accepts_pod_ip_with_unspecified_listen_host(monkeypatch):
    monkeypatch.setenv("POD_IP", "10.0.0.8")
    config = CoordinatorConfig()
    config.api_config.coordinator_api_host = "0.0.0.0"

    config.validate_config()


def test_config_validation_query_encoding_defaults_ok():
    """Default query_encoding (msgpack) and json both validate."""
    config = CoordinatorConfig()
    config.validate_config()  # default msgpack
    config.scheduler_config.kv_conductor_config.query_encoding = "json"
    config.validate_config()


def test_config_validation_query_encoding_invalid():
    """Invalid query_encoding fails at startup validation."""
    with pytest.raises(ValueError, match="query_encoding must be one of"):
        config = CoordinatorConfig()
        config.scheduler_config.kv_conductor_config.query_encoding = "MsgPack"
        config.validate_config()


def test_config_validation_multiple_errors():
    """Test multiple configuration errors"""
    with pytest.raises(ValueError) as exc_info:
        config = CoordinatorConfig()
        config.exception_config.max_retry = -1
        config.rate_limit_config.max_requests = -1
        config.validate_config()
    error_msg = str(exc_info.value)
    assert "max_retry cannot be negative" in error_msg
    assert "max_requests must be greater than 0" in error_msg


def test_to_dict():
    """Test configuration serialization to dict"""
    config = CoordinatorConfig()
    config.engine_model_paths = ["/data/weights/model-obf"]
    config_dict = config.to_dict()

    # Internal fields derived from the engine sections stay out of the public configuration
    assert "engine_model_paths" not in config_dict
    assert "config_path" not in config_dict

    # Check that all config sections are present
    expected_keys = [
        "logging_config",
        "prometheus_metrics_config",
        "exception_config",
        "scheduler_config",
        "inference_workers_config",
        "infer_tls_config",
        "mgmt_tls_config",
        "etcd_tls_config",
        "timeout_config",
        "api_key_config",
        "mgmt_api_key_config",
        "rate_limit_config",
        "standby_config",
        "etcd_config",
        "aigw_model",
        "api_config",
    ]

    for key in expected_keys:
        assert key in config_dict

    # Check that internal fields are not present
    assert "config_path" not in config_dict
    assert "last_modified" not in config_dict

    # Check enum serialization
    assert "deploy_mode" not in config_dict["scheduler_config"]
    assert "scheduler_type" not in config_dict["scheduler_config"]
    assert config_dict["scheduler_config"]["prefill_scheduler_type"] == "load_balance"
    assert config_dict["scheduler_config"]["decode_scheduler_type"] == "load_balance"
    assert config_dict["exception_config"]["reschedule_config"]["enable"] is False
    assert "recompute_enabled" not in config_dict["exception_config"]
    assert "recompute_max_retry" not in config_dict["exception_config"]


def test_save_to_json(_temp_json_file):
    """Test saving configuration to JSON file"""
    config = CoordinatorConfig()
    config.logging_config.log_level = "DEBUG"
    config.exception_config.max_retry = 10

    success = config.save_to_json(_temp_json_file)
    assert success is True

    # Verify saved content
    with open(_temp_json_file, "r", encoding="utf-8") as f:
        saved_data = json.load(f)

    assert saved_data["logging_config"]["log_level"] == "DEBUG"
    assert saved_data["exception_config"]["max_retry"] == 10
    assert "deploy_mode" not in saved_data["scheduler_config"]


def test_save_to_json_invalid_path():
    """Test saving configuration to invalid path"""
    config = CoordinatorConfig()
    success = config.save_to_json("/invalid/path/config.json")
    assert success is False


def test_config_summary():
    """Test configuration summary generation."""
    config = CoordinatorConfig()
    summary = config.get_config_summary()

    assert "Coordinator Configuration Summary" in summary
    assert "Log Level" in summary
    assert "Log Max Line Length" in summary
    assert "HTTP Pod IP" in summary
    assert "HTTP Pod DNS" in summary
    assert "Inference Port" in summary
    assert "Management Port" in summary
    assert "Deploy Mode" not in summary
    assert "Scheduler Type" in summary
    assert "API Key Auth" in summary
    assert "Rate Limiting" in summary
    assert "Dual Active:" not in summary
    assert "Master/Standby" in summary
    assert "Config Path" in summary


def test_config_summary_includes_hybrid_fields(_temp_json_file):
    """Test configuration summary includes PD hybrid deploy fields."""
    user_config = {
        "motor_deploy_config": {
            "hybrid_instances_num": 3,
            "single_hybrid_instance_pod_num": 1,
            "hybrid_pod_npu_num": 4,
        },
        "motor_coordinator_config": {
            "scheduler_config": {
                "deploy_mode": "single_node",
            }
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "model_config": {
                "model_name": "qwen3-8B",
                "model_path": "/mnt/weight/qwen3_8B",
                "npu_mem_utils": 0.9,
                "parallel_config": {"dp_size": 2, "tp_size": 2, "pp_size": 1},
            },
            "engine_config": {"max_model_len": 2048},
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    summary = config.get_config_summary()

    assert "hybrid_instances_num:   3" in summary
    assert "single_hybrid_instance_pod_num: 1" in summary
    assert "hybrid_pod_npu_num:     4" in summary
    assert "??" not in summary


def test_config_summary_pd_disaggregation_fields(_temp_json_file):
    """Test configuration summary shows P/D fields for disaggregated deploy."""
    user_config = {
        "motor_deploy_config": {
            "p_instances_num": 2,
            "d_instances_num": 3,
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "model_config": {
                "model_name": "qwen3-8B",
                "model_path": "/mnt/weight/qwen3_8B",
                "npu_mem_utils": 0.9,
                "parallel_config": {"dp_size": 1, "tp_size": 2, "pp_size": 1},
            },
            "engine_config": {"max_model_len": 2048},
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "model_config": {
                "model_name": "qwen3-8B",
                "model_path": "/mnt/weight/qwen3_8B",
                "npu_mem_utils": 0.9,
                "parallel_config": {"dp_size": 1, "tp_size": 2, "pp_size": 1},
            },
            "engine_config": {"max_model_len": 2048},
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    summary = config.get_config_summary()

    assert "p_instances_num:" in summary
    assert "d_instances_num:" in summary
    assert "p_instances_num:     2" in summary
    assert "d_instances_num:     3" in summary
    assert "hybrid_instances_num" not in summary
    assert "??" not in summary


def test_multiple_instances():
    """Test that multiple instances can be created independently"""
    config1 = CoordinatorConfig()
    config2 = CoordinatorConfig()
    assert config1 is not config2

    # Modify one instance and verify the other is not affected
    original_value = config1.exception_config.max_retry
    config1.exception_config.max_retry = 999
    assert config2.exception_config.max_retry == original_value


def test_reload_config(_temp_json_file):
    """Test configuration reload functionality"""
    # Create initial config
    initial_config = {"exception_config": {"max_retry": 5}}
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(initial_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.exception_config.max_retry == 5

    # Modify config file
    updated_config = {"exception_config": {"max_retry": 10}}
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(updated_config, f)

    # Force update file modification time
    current_time = time.time()
    os.utime(_temp_json_file, (current_time, current_time))

    # Reload config
    success = config.reload()
    assert success is True
    assert config.exception_config.max_retry == 10


def test_reload_config_file_not_modified(_temp_json_file):
    """Test reload when config file is not modified"""
    initial_config = {"exception_config": {"max_retry": 5}}
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(initial_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    # Reload without modifying file
    success = config.reload()
    assert success is True  # Should return True because no change needed


def test_reload_config_file_not_found():
    """Test reload when config file doesn't exist"""
    config = CoordinatorConfig()
    config.config_path = "/non/existent/file.json"
    success = config.reload()
    assert success is False


def test_from_json_maps_union_kv_events_to_prefill_kv_event_config(_temp_json_file):
    """PD hybrid: auto-merge prefill_kv_event_config from motor_engine_union_config."""
    user_config = {
        "motor_deploy_config": {"hybrid_instances_num": 1},
        "motor_coordinator_config": {
            "scheduler_config": {
                "scheduler_type": "kv_cache_affinity",
            }
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/mnt/weight/qwen3_8B",
                "block-size": 64,
                "kv-events-config": {
                    "endpoint": "tcp://*:5557",
                    "replay_endpoint": "tcp://*:6667",
                },
            },
        },
        "kv_conductor_config": {"http_server_port": 14444},
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    kr = config.scheduler_config.kv_conductor_config

    assert config.scheduler_config.scheduler_type.value == "kv_cache_affinity"
    assert kr.endpoint == "tcp://*:5557"
    assert kr.replay_endpoint == "tcp://*:6667"
    assert kr.model_path == "/mnt/weight/qwen3_8B"
    assert kr.http_server_port == 14444
    assert kr.block_size == 64


def test_from_json_prefill_kv_event_prefers_prefill_over_union(_temp_json_file):
    """When both prefill and union exist, prefill engine section wins."""
    user_config = {
        "motor_coordinator_config": {},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/prefill/model",
                "kv-events-config": {
                    "endpoint": "tcp://*:1111",
                    "replay_endpoint": "tcp://*:2222",
                },
            },
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/union/model",
                "kv-events-config": {
                    "endpoint": "tcp://*:5557",
                    "replay_endpoint": "tcp://*:6667",
                },
            },
        },
        "kv_conductor_config": {"http_server_port": 13333},
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    kr = config.scheduler_config.kv_conductor_config

    assert kr.endpoint == "tcp://*:1111"
    assert kr.replay_endpoint == "tcp://*:2222"
    assert kr.model_path == "/prefill/model"


def test_from_json_union_without_kv_events_skips_auto_merge(_temp_json_file):
    """Union without kv-events-config does not populate prefill_kv_event_config."""
    user_config = {
        "motor_coordinator_config": {},
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/mnt/weight/qwen3_8B",
                "max_model_len": 2048,
            },
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.scheduler_config.kv_conductor_config.endpoint == ""
    assert config.scheduler_config.kv_conductor_config.model_path == ""


def test_from_json_maps_prefill_kv_events_regression(_temp_json_file):
    """PD separate: auto-merge prefill_kv_event_config from motor_engine_prefill_config."""
    user_config = {
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "model": "/mnt/weight/qwen3_8B",
                "block-size": 32,
                "kv-events-config": {
                    "endpoint": "tcp://*:5557",
                    "replay_endpoint": "tcp://*:6667",
                },
            },
        },
        "kv_conductor_config": {"http_server_port": 15555},
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    kr = config.scheduler_config.kv_conductor_config

    assert kr.endpoint == "tcp://*:5557"
    assert kr.replay_endpoint == "tcp://*:6667"
    assert kr.model_path == "/mnt/weight/qwen3_8B"
    assert kr.http_server_port == 15555
    assert kr.block_size == 32


def test_from_json_loads_nested_kv_affinity(_temp_json_file):
    test_config = {
        "scheduler_config": {
            "scheduler_type": "kv_cache_affinity",
            "kv_affinity": {
                "mode": "load_gated",
                "load_weight": 2.0,
                "overlap_credit": 0.5,
                "prefill_load_scale": 1.5,
                "load_gate_topn": 3,
                "w_npu": 1.0,
                "w_cpu": 0.5,
                "w_disk": 0.25,
                "hit_rate_threshold": 0.3,
            },
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    affinity = config.scheduler_config.kv_affinity
    assert affinity.mode == "load_gated"
    assert affinity.load_weight == 2.0
    assert affinity.overlap_credit == 0.5
    assert affinity.prefill_load_scale == 1.5
    assert affinity.load_gate_topn == 3
    assert affinity.w_npu == 1.0
    assert affinity.w_cpu == 0.5
    assert affinity.w_disk == 0.25
    assert affinity.hit_rate_threshold == 0.3


def test_from_json_migrates_legacy_flat_kv_affinity_keys(_temp_json_file, caplog):
    test_config = {
        "scheduler_config": {
            "scheduler_type": "kv_cache_affinity",
            "kv_affinity_mode": "load_gated",
            "kv_affinity_load_weight": 2.0,
            "kv_affinity_w_cpu": 0.5,
            "kv_affinity_w_disk": 0.1,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    affinity = config.scheduler_config.kv_affinity
    assert affinity.mode == "load_gated"
    assert affinity.load_weight == 2.0
    assert affinity.w_cpu == 0.5
    assert affinity.w_disk == 0.1
    assert "kv_affinity_* flat keys are deprecated" in caplog.text


def test_from_json_nested_kv_affinity_wins_over_legacy_flat(_temp_json_file):
    test_config = {
        "scheduler_config": {
            "kv_affinity_mode": "load_gated",
            "kv_affinity_load_weight": 9.0,
            "kv_affinity": {
                "mode": "unified",
                "load_weight": 1.5,
            },
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    affinity = config.scheduler_config.kv_affinity
    assert affinity.mode == "unified"
    assert affinity.load_weight == 1.5


def test_from_json_migrates_legacy_dynamic_bucket_keys(_temp_json_file, caplog):
    test_config = {
        "scheduler_config": {
            "dynamic_bucket_short_median": 2048,
            "dynamic_bucket_long_median": 8192,
            "dynamic_bucket_border": 4096,
            "dynamic_bucket_length_scale": 2.0,
            "dynamic_bucket_load_scale": 8.0,
            "dynamic_bucket_short_bucket_count": 1,
            "dynamic_bucket_long_bucket_count": 2,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    scheduler = config.scheduler_config
    assert scheduler.dynamic_bucket_boundaries == [4096]
    assert scheduler.dynamic_bucket_medians == [2048, 8192]
    assert scheduler.dynamic_bucket_counts == [1, 2]
    assert scheduler.dynamic_bucket_legacy_layout is True
    assert scheduler.dynamic_bucket_length_scales == [2.0, 2.0]
    assert scheduler.dynamic_bucket_load_scales == [8.0, 8.0]
    assert "dynamic_bucket_* flat keys are deprecated" in caplog.text


def test_from_json_new_dynamic_bucket_layout_wins_over_legacy_keys(_temp_json_file, caplog):
    test_config = {
        "scheduler_config": {
            "dynamic_bucket_boundaries": [1024, 2048],
            "dynamic_bucket_medians": [512, 1536, 4096],
            "dynamic_bucket_border": 4096,
            "dynamic_bucket_short_median": 2048,
            "dynamic_bucket_long_median": 8192,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    scheduler = config.scheduler_config
    assert scheduler.dynamic_bucket_boundaries == [1024, 2048]
    assert scheduler.dynamic_bucket_medians == [512, 1536, 4096]
    assert scheduler.dynamic_bucket_legacy_layout is False
    assert "legacy dynamic_bucket keys" in caplog.text
    assert "are ignored" in caplog.text


def test_kv_affinity_hit_rate_threshold_default_and_validation():
    """hit_rate_threshold defaults to 0 and must stay in [0, 1]."""
    config = CoordinatorConfig()
    assert config.scheduler_config.kv_affinity.hit_rate_threshold == 0.0
    config.validate_config()

    config.scheduler_config.kv_affinity.hit_rate_threshold = 1.0
    config.validate_config()

    config.scheduler_config.kv_affinity.hit_rate_threshold = -0.1
    with pytest.raises(ValueError, match="kv_affinity.hit_rate_threshold cannot be negative"):
        config.validate_config()

    config.scheduler_config.kv_affinity.hit_rate_threshold = 1.1
    with pytest.raises(ValueError, match="kv_affinity.hit_rate_threshold must be in \\[0, 1\\]"):
        config.validate_config()


def test_invalid_context_budget_mode_is_rejected():
    config = CoordinatorConfig()
    config.context_budget_mode = "truncate"

    with pytest.raises(ValueError, match="context_budget_mode"):
        config.validate_config()


def test_context_budget_on_requires_model_metadata():
    config = CoordinatorConfig()
    config.context_budget_mode = "on"

    with pytest.raises(ValueError, match="kv_conductor_config.model_path"):
        config.validate_config()


def test_context_budget_reuses_engine_model_config_without_kv_events(_temp_json_file):
    """All schedulers can reuse engine sections for tokenizer path and context limits."""
    user_config = {
        "motor_coordinator_config": {
            "context_budget_mode": "on",
            "scheduler_config": {
                "scheduler_type": "load_balance",
                "kv_conductor_config": {
                    "conductor_service": "manual-conductor",
                },
            },
        },
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "glm-5.2",
                "model": "/mnt/weight/glm-5.2",
                "max_model_len": 8192,
            },
        },
        "motor_engine_decode_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "glm-5.2",
                "model": "/mnt/weight/glm-5.2",
                "max_model_len": 4096,
            },
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.scheduler_config.scheduler_type.value == "load_balance"
    assert config.context_budget_mode == "on"
    assert config.scheduler_config.kv_conductor_config.model_path == "/mnt/weight/glm-5.2"
    assert config.scheduler_config.kv_conductor_config.conductor_service == "manual-conductor"
    assert config.aigw_model["p_max_seqlen"] == 8192
    assert config.aigw_model["d_max_seqlen"] == 4096


def test_render_config_reuses_engine_model_metadata_without_kv_events(_temp_json_file):
    user_config = {
        "motor_coordinator_config": {
            "render_config": {
                "enable": True,
                "enable_token_only_decode": True,
                "backend": "python",
                "endpoint": {"host": "127.0.0.1", "port": 8200},
                "timeout_ms": 1500,
                "image_name": "vllm-render-cpu:test",
                "launch_args": {"renderer_num_workers": 7, "tool_call_parser": "hermes"},
            },
        },
        "motor_engine_union_config": {
            "engine_type": "vllm",
            "engine_config": {
                "served_model_name": "qwen",
                "model": "/mnt/weight/qwen",
                "max_model_len": 4096,
            },
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.render_config.enable is True
    assert config.render_config.enable_token_only_decode is True
    assert config.render_config.launch_args == {"renderer_num_workers": 7, "tool_call_parser": "hermes"}
    assert config.scheduler_config.kv_conductor_config.model_path == "/mnt/weight/qwen"


@pytest.mark.parametrize(
    ("render_config", "scheduler_config", "engines", "expected"),
    [
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"prefill": "vllm"}, True),
        ({"enable": False}, {"prefill_scheduler_type": "kv_cache_affinity"}, {"union": "vllm"}, False),
        (None, {"prefill_scheduler_type": "load_balance"}, {"union": "vllm"}, False),
        (None, {"scheduler_type": "KV_CACHE_AFFINITY"}, {"union": "vllm"}, True),
        (None, {"prefill_scheduler_type": "Kv_Cache_Affinity"}, {"prefill": "vllm", "decode": "vllm"}, True),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"prefill": "sglang"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"union": "mindie-llm"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"union": "mindie-server"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {"prefill": "vllm", "decode": "sglang"}, False),
        (None, {"prefill_scheduler_type": "kv_cache_affinity"}, {}, False),
        ({"enable": True}, {"prefill_scheduler_type": "load_balance"}, {}, True),
    ],
)
def test_render_enable_defaults_to_prefill_kv_affinity(
    _temp_json_file,
    render_config,
    scheduler_config,
    engines,
    expected,
):
    coordinator_config = {"scheduler_config": scheduler_config}
    if render_config is not None:
        coordinator_config["render_config"] = render_config
    user_config = {"motor_coordinator_config": coordinator_config}
    user_config.update({f"motor_engine_{role}_config": {"engine_type": engine} for role, engine in engines.items()})
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.render_config.enable is expected
    assert resolve_render_enabled(user_config) is expected


def test_invalid_render_timeout_is_rejected():
    config = CoordinatorConfig()
    config.render_config.timeout_ms = 0

    with pytest.raises(ValueError, match="render_config.timeout_ms"):
        config.validate_config()


@pytest.mark.parametrize(
    ("field_name", "error"),
    [
        ("enable", "render_config.enable must be a bool"),
        ("enable_token_only_decode", "render_config.enable_token_only_decode must be a bool"),
    ],
)
def test_invalid_render_boolean_is_rejected(field_name, error):
    config = CoordinatorConfig()
    setattr(config.render_config, field_name, "true")

    with pytest.raises(ValueError, match=error):
        config.validate_config()


def test_invalid_render_launch_args_are_rejected():
    config = CoordinatorConfig()
    config.render_config.launch_args = []

    with pytest.raises(ValueError, match="render_config.launch_args"):
        config.validate_config()


def test_from_json_loads_dp_stats_window(_temp_json_file):
    test_config = {
        "scheduler_config": {
            "scheduler_type": "load_balance",
            "dp_stats_window": 120,
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.scheduler_config.dp_stats_window == 120


def test_coordinator_config_accepts_nested_scheduler_config_kwargs():
    """Kwargs construction must work; a leaked object.__new__ on the class breaks it."""
    assert CoordinatorConfig.__dict__.get("__new__") is not object.__new__
    config = CoordinatorConfig(
        scheduler_config=SchedulerConfig(
            prefill_scheduler_type=SchedulerType.LOAD_BALANCE,
            decode_scheduler_type=SchedulerType.LOAD_BALANCE,
            dp_stats_window=30,
        )
    )
    assert config.scheduler_config.scheduler_type == SchedulerType.LOAD_BALANCE
    assert config.scheduler_config.dp_stats_window == 30


def test_capacity_planning_validation_default_passes():
    config = CoordinatorConfig()
    config.validate_config()


def test_capacity_planning_validation_fraction_fields():
    for field in ("target_utilization", "kv_target_utilization", "ema_alpha", "pd_ratio_smooth_alpha"):
        config = CoordinatorConfig()
        setattr(config.prometheus_metrics_config.capacity_planning, field, 1.5)
        with pytest.raises(ValueError, match=f"capacity_planning.{field}"):
            config.validate_config()


def test_capacity_planning_validation_decay_range():
    config = CoordinatorConfig()
    config.prometheus_metrics_config.capacity_planning.capacity_decay = 1.0
    with pytest.raises(ValueError, match="capacity_planning.capacity_decay"):
        config.validate_config()


def test_capacity_planning_validation_negative_prior():
    config = CoordinatorConfig()
    config.prometheus_metrics_config.capacity_planning.decode_tps_capacity_prior = -1.0
    with pytest.raises(ValueError, match="capacity_planning.decode_tps_capacity_prior"):
        config.validate_config()


def test_capacity_planning_validation_window_cycles():
    config = CoordinatorConfig()
    config.prometheus_metrics_config.capacity_planning.capacity_window_cycles = 0
    with pytest.raises(ValueError, match="capacity_planning.capacity_window_cycles"):
        config.validate_config()


def test_capacity_planning_validation_pd_ratio_bounds():
    config = CoordinatorConfig()
    config.prometheus_metrics_config.capacity_planning.pd_ratio_min = 5.0
    config.prometheus_metrics_config.capacity_planning.pd_ratio_max = 2.0
    with pytest.raises(ValueError, match="pd_ratio_min <= pd_ratio_max"):
        config.validate_config()


def test_from_json_loads_distinct_prefill_and_decode_scheduler_types(_temp_json_file):
    test_config = {
        "scheduler_config": {
            "prefill_scheduler_type": "kv_cache_affinity",
            "decode_scheduler_type": "round_robin",
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.scheduler_config.prefill_scheduler_type.value == "kv_cache_affinity"
    assert config.scheduler_config.decode_scheduler_type.value == "round_robin"
    assert config.scheduler_config.type_for_role("prefill").value == "kv_cache_affinity"
    assert config.scheduler_config.type_for_role("decode").value == "round_robin"
    assert config.scheduler_config.type_for_role("union").value == "kv_cache_affinity"
    assert config.scheduler_config.uses_kv_cache_affinity() is True


def test_from_json_loads_prefill_dynamic_bucket(_temp_json_file):
    test_config = {
        "scheduler_config": {
            "prefill_scheduler_type": "dynamic_bucket",
            "decode_scheduler_type": "round_robin",
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    assert config.scheduler_config.prefill_scheduler_type.value == "dynamic_bucket"
    assert config.scheduler_config.decode_scheduler_type.value == "round_robin"
    assert config.scheduler_config.type_for_role("prefill").value == "dynamic_bucket"
    assert config.scheduler_config.uses_dynamic_bucket() is True


def test_from_json_loads_multi_bucket_layout(_temp_json_file):
    test_config = {
        "scheduler_config": {
            "decode_scheduler_type": "dynamic_bucket",
            "dynamic_bucket_boundaries": [32768, 65536, 131072],
            "dynamic_bucket_medians": [16384, 49152, 98304, 163840],
            "dynamic_bucket_counts": [2, 2, 4, 8],
            "dynamic_bucket_length_scales": [1.0, 0.5, 1.5, 1.0],
            "dynamic_bucket_load_scales": [4.0, 3.0, 2.0, 1.0],
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)
    scheduler_config = config.scheduler_config
    assert scheduler_config.dynamic_bucket_boundaries == [32768, 65536, 131072]
    assert scheduler_config.dynamic_bucket_medians == [16384, 49152, 98304, 163840]
    assert scheduler_config.dynamic_bucket_counts == [2, 2, 4, 8]
    assert scheduler_config.dynamic_bucket_length_scales == [1.0, 0.5, 1.5, 1.0]
    assert scheduler_config.dynamic_bucket_load_scales == [4.0, 3.0, 2.0, 1.0]
    assert scheduler_config.uses_dynamic_bucket() is True


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"dynamic_bucket_boundaries": [32768, 32768]}, "greater than the previous boundary"),
        ({"dynamic_bucket_boundaries": [0]}, "greater than the previous boundary"),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_medians": [16384]},
            "one integer per bucket",
        ),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_medians": [16384, 32768]},
            "greater than the bucket lower bound",
        ),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_counts": [1]},
            "one integer per bucket",
        ),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_counts": [1, -1]},
            "non-negative integer",
        ),
        ({"dynamic_bucket_boundaries": [], "dynamic_bucket_counts": [1, 1]}, "must not be empty"),
        ({"dynamic_bucket_boundaries": [], "dynamic_bucket_medians": [16384, 98304]}, "must not be empty"),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_length_scales": [1.0]},
            "one number per bucket",
        ),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_load_scales": [4.0, 0.0]},
            "finite and greater than 0",
        ),
        (
            {"dynamic_bucket_boundaries": [32768], "dynamic_bucket_load_scales": "4.0"},
            "must be a list of numbers",
        ),
    ],
)
def test_multi_bucket_config_validation(overrides, match):
    config = CoordinatorConfig()
    for name, value in overrides.items():
        setattr(config.scheduler_config, name, value)

    with pytest.raises(ValueError, match=match):
        config.validate_config()


def test_legacy_dynamic_bucket_derives_tokenizer_model_path(_temp_json_file):
    user_config = {
        "motor_coordinator_config": {"scheduler_config": {"scheduler_type": "dynamic_bucket"}},
        "motor_engine_prefill_config": {
            "engine_type": "vllm",
            "engine_config": {"model": "/mnt/weight/qwen3_8B"},
        },
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(user_config, f)

    config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.scheduler_config.prefill_scheduler_type.value == "dynamic_bucket"
    assert config.scheduler_config.decode_scheduler_type.value == "dynamic_bucket"
    assert config.scheduler_config.kv_conductor_config.model_path == "/mnt/weight/qwen3_8B"


def test_from_json_migrates_legacy_scheduler_type(_temp_json_file, caplog):
    test_config = {"scheduler_config": {"scheduler_type": "round_robin"}}
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    with caplog.at_level("WARNING"):
        config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.scheduler_config.prefill_scheduler_type.value == "round_robin"
    assert config.scheduler_config.decode_scheduler_type.value == "round_robin"
    assert "scheduler_config.scheduler_type is deprecated" in caplog.text


def test_from_json_decode_kv_cache_affinity_is_ignored_for_decode(_temp_json_file, caplog):
    test_config = {
        "scheduler_config": {
            "prefill_scheduler_type": "load_balance",
            "decode_scheduler_type": "kv_cache_affinity",
        }
    }
    with open(_temp_json_file, "w", encoding="utf-8") as f:
        json.dump(test_config, f)

    with caplog.at_level("WARNING"):
        config = CoordinatorConfig.from_json(_temp_json_file)

    assert config.scheduler_config.decode_scheduler_type.value == "kv_cache_affinity"
    assert config.scheduler_config.uses_kv_cache_affinity() is False
    assert "decode_scheduler_type=kv_cache_affinity" in caplog.text


def test_agent_status_config_defaults_off() -> None:
    """In-band lifecycle tracking is disabled by default: zero baseline behavior change."""
    config = CoordinatorConfig()
    assert config.agent_status_config.enabled is False
    assert config.agent_status_config.session_ttl_s == 3600
    assert config.agent_status_config.max_sessions == 65536
    assert config.agent_status_config.central_lifecycle is False


def test_agent_status_config_rejects_non_positive_limits() -> None:
    config = CoordinatorConfig()
    config.agent_status_config.session_ttl_s = 0
    with pytest.raises(ValueError, match="agent_status_config.session_ttl_s must be positive"):
        config.validate_config()

    config = CoordinatorConfig()
    config.agent_status_config.max_sessions = -1
    with pytest.raises(ValueError, match="agent_status_config.max_sessions must be positive"):
        config.validate_config()


def test_kvc_lifecycle_config_defaults_off() -> None:
    """KVC-L0 is opt-in: default config must not change baseline behavior."""
    config = CoordinatorConfig()
    assert config.kvc_lifecycle_config.enabled is False
    assert config.kvc_lifecycle_config.manage_timeout_s == 5.0
    assert config.kvc_lifecycle_config.queue_size == 1024
    assert not hasattr(config.kvc_lifecycle_config, "idle_offload_s")
    assert not hasattr(config.kvc_lifecycle_config, "idle_evict_s")
    assert not hasattr(config.kvc_lifecycle_config, "offload_kv_usage_high_water")
    assert config.kvc_lifecycle_config.prefetch_enabled is True
    assert config.kvc_lifecycle_config.metrics_shm_name == "motor_kvc_metrics"


def test_kvc_lifecycle_config_rejects_invalid_values() -> None:
    config = CoordinatorConfig()
    config.kvc_lifecycle_config.manage_timeout_s = -1
    with pytest.raises(ValueError, match="kvc_lifecycle_config.manage_timeout_s must be positive"):
        config.validate_config()

    config = CoordinatorConfig()
    config.kvc_lifecycle_config.queue_size = 0
    with pytest.raises(ValueError, match="kvc_lifecycle_config.queue_size must be positive"):
        config.validate_config()


# ===================================================================
# kv-store metrics auto-enable: only when a scrape target exists
# ===================================================================


def test_kv_metrics_auto_disabled_without_scrape_target(monkeypatch):
    """An HA master address has no single host; do not enable metrics without an endpoint."""
    monkeypatch.delenv("KVS_MASTER_SERVICE", raising=False)
    monkeypatch.delenv("KV_STORE_METRICS_URL", raising=False)
    monkeypatch.delenv("KV_STORE_METRICS_PORT", raising=False)
    cfg = {}
    _merge_kv_store_metrics_config(
        cfg,
        {"kv_cache_store_config": {"backend": "mooncake", "master_server_address": "etcd://a:2379;b:2379"}},
    )
    assert cfg["prometheus_metrics_config"]["enable_kv_store_metrics"] is False


def test_kv_metrics_auto_enabled_with_scrape_target(monkeypatch):
    """Either the service host or an explicit metrics endpoint is enough to auto-enable."""
    monkeypatch.setenv("KVS_MASTER_SERVICE", "kvs-master")
    cfg = {}
    _merge_kv_store_metrics_config(cfg, {"kv_cache_store_config": {"backend": "mooncake"}})
    assert cfg["prometheus_metrics_config"]["enable_kv_store_metrics"] is True

    monkeypatch.delenv("KVS_MASTER_SERVICE")
    cfg = {"prometheus_metrics_config": {"kv_store_metrics_endpoint": "http://vip:50090/metrics"}}
    _merge_kv_store_metrics_config(
        cfg,
        {"kv_cache_store_config": {"backend": "mooncake", "master_server_address": "etcd://a:2379;b:2379"}},
    )
    assert cfg["prometheus_metrics_config"]["enable_kv_store_metrics"] is True


@pytest.mark.parametrize("wrapped", [True, False])
def test_render_local_model_fields_roundtrip(tmp_path, wrapped):
    render = {"enable": True, "launch_args": {"model": str(tmp_path), "served_model_name": ["qwen", "alias"]}}
    data = {"render_config": render}
    if wrapped:
        data = {"motor_coordinator_config": data}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    config = CoordinatorConfig.from_json(str(path))
    assert config.render_config.launch_args["model"] == str(tmp_path)
    assert config.to_dict()["render_config"]["launch_args"]["served_model_name"] == ["qwen", "alias"]


@pytest.mark.parametrize(("field", "value"), [("model", []), ("served_model_name", [1])])
def test_render_preserves_model_launch_args_without_interpreting(field, value):
    config = CoordinatorConfig()
    config.render_config.launch_args = {field: value}
    config.validate_config()
    assert config.render_config.launch_args == {field: value}


@pytest.mark.parametrize("backend", ["rust", "python"])
def test_render_backend_roundtrip(tmp_path, backend):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"render_config": {"enable": True, "backend": backend}}), encoding="utf-8")
    config = CoordinatorConfig.from_json(str(path))
    assert config.render_config.backend == backend
    assert config.to_dict()["render_config"]["backend"] == backend


@pytest.mark.parametrize("backend", ["other", None, True, []])
def test_render_rejects_invalid_backend(backend):
    config = CoordinatorConfig()
    config.render_config.backend = backend
    with pytest.raises(ValueError, match="render_config.backend"):
        config.validate_config()


def test_rust_render_rejects_token_only_decode():
    config = CoordinatorConfig()
    config.render_config.enable = True
    config.render_config.enable_token_only_decode = True
    with pytest.raises(ValueError, match="Rust Render has no Derender"):
        config.validate_config()
    config.render_config.backend = "python"
    config.validate_config()


def test_dual_config_export_preserves_settings_without_pod_identity(monkeypatch):
    monkeypatch.setenv("POD_UID", "pod-a")
    config = CoordinatorConfig()
    assert "dual_active_config" not in config.to_dict()
    defaults = config.to_dict(include_dual_defaults=True)["dual_active_config"]
    assert defaults["enable_dual_active"] is False
    assert defaults["enable_incremental_sync"] is True
    assert (defaults["sync_window_ms"], defaults["sync_change_threshold"], defaults["quiet_window_ms"]) == (10, 8, 40)
    assert defaults["enable_staggered_scheduling"] is True
    assert not {"peer_workload_ttl_seconds", "pod_uid"}.intersection(defaults)
    config.dual_active_config.peer_port = 2048
    assert config.to_dict()["dual_active_config"]["peer_port"] == 2048
    config.dual_active_config.enable_dual_active = True
    assert "Dual Active:        True" in config.get_config_summary()
    config.standby_config.enable_master_standby = True
    assert "Dual Active:" not in config.get_config_summary()
    config.dual_active_config.peer_service = "explicit-peer"
    exported = config.to_dict()["dual_active_config"]
    assert exported["enable_dual_active"] is True
    assert exported["peer_service"] == "explicit-peer"
    assert "pod_uid" not in exported


def test_sync_floor_is_inclusive(dual_coordinator):
    dual_coordinator.dual_active_config.full_sync_interval_ms = 50
    dual_coordinator.dual_active_config.peer_discovery_interval_seconds = 1
    dual_coordinator.validate_config()


def test_sync_window_json_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLE", "controller")
    options = {"enable_dual_active": True, "sync_window_ms": 5, "sync_change_threshold": 2, "quiet_window_ms": 17}
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"motor_coordinator_config": {"dual_active_config": options}}), encoding="utf-8")
    config = CoordinatorConfig.from_json(str(path))
    config.validate_config()
    exported = config.to_dict()["dual_active_config"]
    assert {key: exported[key] for key in options} == options
    config.dual_active_config.quiet_window_ms = 5
    config.validate_config()
