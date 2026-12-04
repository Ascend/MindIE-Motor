# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Coordinator config validation for the KV affinity remote weights."""

import pytest

from motor.config.coordinator import CoordinatorConfig, _migrate_legacy_kv_affinity_flat_keys


def test_global_hit_defaults_off():
    config = CoordinatorConfig()
    assert config.scheduler_config.kv_conductor_config.global_hit is False


def test_global_hit_must_be_boolean():
    config = CoordinatorConfig()
    config.scheduler_config.kv_conductor_config.global_hit = "false"
    with pytest.raises(ValueError, match="kv_conductor_config.global_hit must be a boolean"):
        config.validate_config()


def test_remote_weights_are_validated():
    config = CoordinatorConfig()
    config.scheduler_config.kv_affinity.w_cpu_remote = None
    config.scheduler_config.kv_affinity.w_disk_remote = -1
    with pytest.raises(ValueError) as exc:
        config.validate_config()
    assert "kv_affinity.w_cpu_remote must be a number" in str(exc.value)
    assert "kv_affinity.w_disk_remote cannot be negative" in str(exc.value)


def test_global_hit_false_conflicts_with_remote_weights():
    config = CoordinatorConfig()
    config.scheduler_config.kv_conductor_config.global_hit = False
    config.scheduler_config.kv_affinity.w_cpu_remote = 0.5
    with pytest.raises(ValueError, match="global_hit=false conflicts"):
        config.validate_config()


def test_legacy_remote_weights_migrate_to_nested_kv_affinity():
    scheduler = {
        "kv_affinity_w_cpu_remote": 0.5,
        "kv_affinity_w_disk_remote": 0.25,
    }
    _migrate_legacy_kv_affinity_flat_keys(scheduler)
    assert scheduler["kv_affinity"] == {"w_cpu_remote": 0.5, "w_disk_remote": 0.25}
    assert "kv_affinity_w_cpu_remote" not in scheduler
    assert "kv_affinity_w_disk_remote" not in scheduler
