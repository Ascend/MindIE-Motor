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
from pathlib import Path

import pytest

from motor.common.resources.http_msg_spec import RegisterMsg
from motor.common.resources.instance import ParallelConfig
from motor.config.node_manager import NodeManagerConfig


@pytest.mark.parametrize(
    "env_path, expected",
    [
        (None, "/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf"),
        ("/mounted/memcache/mmc-local-inprocess.conf", "/mounted/memcache/mmc-local-inprocess.conf"),
    ],
)
def test_memcache_config_path_ignores_legacy_json_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_path: str | None, expected: str
) -> None:
    monkeypatch.setenv("ROLE", "decode")
    if env_path is None:
        monkeypatch.delenv("MMC_LOCAL_CONFIG_PATH", raising=False)
    else:
        monkeypatch.setenv("MMC_LOCAL_CONFIG_PATH", env_path)
    path = tmp_path / "user_config.json"
    kv_config = {"backend": "memcache", "local_config_path": "/legacy/mmc-local-inprocess.conf"}
    path.write_text(json.dumps({"kv_cache_store_config": kv_config}), encoding="utf-8")

    config = NodeManagerConfig.from_json(str(path))

    assert config.kv_cache_store_config.local_config_path == expected


@pytest.mark.parametrize("role", ["prefill", "decode"])
def test_registration_serializes_primary_model_name(tmp_path, monkeypatch, role):
    monkeypatch.setenv("ROLE", role)
    section = {"engine_type": "vllm", "engine_config": {"served_model_name": ["glm", "glm-pro"]}}
    path = tmp_path / "user_config.json"
    data = {
        "motor_deploy_config": {"hardware_type": "800I_A3"},
        "motor_engine_prefill_config": section,
        "motor_engine_decode_config": section,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    config = NodeManagerConfig.from_json(str(path))
    msg = RegisterMsg(
        job_name="alias-check",
        model_name=config.basic_config.model_name,
        role=role,
        pod_ip="127.0.0.1",
        business_port=["10000"],
        nm_port="1026",
        parallel_config=ParallelConfig(),
        device_num=8,
    )
    assert RegisterMsg.model_validate_json(msg.model_dump_json()).model_name == "glm"


def test_node_manager_rejects_reordered_decode_aliases(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLE", "decode")
    data = {
        "motor_engine_prefill_config": {"engine_config": {"served_model_name": ["glm", "glm-pro"]}},
        "motor_engine_decode_config": {"engine_config": {"served-model-name": ["glm-pro", "glm"]}},
    }
    path = tmp_path / "user_config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="decode served_model_name"):
        NodeManagerConfig.from_json(str(path))
