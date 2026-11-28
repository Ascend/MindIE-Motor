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
