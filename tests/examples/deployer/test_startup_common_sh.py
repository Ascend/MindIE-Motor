# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Script-level checks for ``startup/common.sh``.

The single-container Pod runs the engine and ``mooncake_master`` together, so the legacy
path must rewrite ``KVS_MASTER_SERVICE`` to ``POD_IP``; with an external master
(``KV_STORE_EXTERNAL=1``) that rewrite must not happen.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_COMMON_SH = Path(__file__).resolve().parents[3] / "examples" / "deployer" / "startup" / "common.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required to exercise the shell function")


def _function_text(name: str) -> str:
    lines = _COMMON_SH.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{name}()"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "}")
    return "".join(lines[start : end + 1])


@pytest.mark.parametrize(
    ("master_env", "external", "expected"),
    [("mindie-motor-kvs-master", "0", "10.0.0.1"), ("", "1", "")],
)
def test_gen_kv_store_config_master_env(tmp_path, master_env, external, expected):
    """Single-container rewrites to POD_IP; an external master keeps the env untouched."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    record = tmp_path / "record.txt"
    fake_python = fake_bin / "python3"
    fake_python.write_text('#!/bin/bash\nprintf "%s" "${KVS_MASTER_SERVICE:-}" > "$RECORD"\n', encoding="utf-8")
    fake_python.chmod(0o755)

    script = tmp_path / "run.sh"
    script.write_text(
        "set -e\n"
        f"{_function_text('gen_kv_store_config')}\n"
        "export ROLE=SINGLE_CONTAINER POD_IP=10.0.0.1 LD_LIBRARY_PATH=''\n"
        f'export KVS_MASTER_SERVICE="{master_env}" KV_STORE_EXTERNAL={external}\n'
        f'export CONFIG_PATH="{tmp_path}" CONFIGMAP_PATH="{tmp_path}" USER_CONFIG_PATH="{tmp_path}/user_config.json"\n'
        "gen_kv_store_config\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["RECORD"] = str(record)
    subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True)

    assert record.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize(
    ("visible", "runtime", "docker_ids", "expected"),
    [
        ("7,4,2,3,5,6,1,0", None, "", "0,1,2,3,4,5,6,7"),
        ("10,2,12", "", "", "2,10,12"),
        ("7, 4", None, "", "4,7"),
        ("10, 2, ", None, "", "2,10"),
        (",7,, 4", None, "", "4,7"),
        ("4,2,4,04", None, "", "2,4"),
        ("   ", None, "", "unset"),
        (",,,", None, "", "unset"),
        (" , ", None, "", "unset"),
        ("all", None, "", "unset"),
        ("0-3,5", None, "", "unset"),
        ("1 0,2", None, "", "unset"),
        ("7,2", "1", "", "1"),
        ("7,2", None, "7,2", "unset"),
        ("", None, "", "unset"),
    ],
)
def test_a5_runtime_visible_devices_fallback(visible, runtime, docker_ids, expected):
    env = {
        **os.environ,
        "ASCEND_VISIBLE_DEVICES": visible,
        "MOTOR_A5_DOCKER_PHYSICAL_IDS": docker_ids,
    }
    if runtime is None:
        env.pop("ASCEND_RT_VISIBLE_DEVICES", None)
    else:
        env["ASCEND_RT_VISIBLE_DEVICES"] = runtime
    script = (
        _function_text("set_a5_engine_env")
        + "\nset_a5_engine_env >&2 || exit 1\n"
        + """bash -c 'printf "%s\\n" "$ASCEND_VISIBLE_DEVICES" "${ASCEND_RT_VISIBLE_DEVICES-unset}"'"""
    )
    result = subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, text=True)
    assert result.stdout.splitlines() == [visible, expected]
