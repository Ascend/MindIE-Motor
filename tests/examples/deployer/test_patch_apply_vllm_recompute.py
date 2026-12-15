# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("version", ["0.34.0", "0.34.0+empty"])
@pytest.mark.parametrize("tool_env", ["default", "git_only", "git_parent"])
def test_patch_applies_inside_parent_repository_and_is_idempotent(tmp_path, monkeypatch, version, tool_env):
    script = Path(__file__).resolve().parents[3] / "examples/deployer/patch/patch_apply_vllm_recompute.py"
    spec = importlib.util.spec_from_file_location("recompute_applier", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if tool_env != "default":
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        monkeypatch.setenv("PATH", str(tools))
    if tool_env == "git_parent":
        monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    package = tmp_path / "site-packages/vllm"
    package.mkdir(parents=True)
    target = package / "__init__.py"
    target.write_text("old\n")
    patches = tmp_path / "0.34.0"
    patches.mkdir()
    (patches / "vllm_recompute.patch").write_text(
        "diff --git a/vllm/__init__.py b/vllm/__init__.py\n"
        "--- a/vllm/__init__.py\n+++ b/vllm/__init__.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    monkeypatch.setattr(module, "__file__", str(tmp_path / "applier.py"))
    monkeypatch.setattr(module.md, "version", lambda _: version)
    monkeypatch.setattr(module.importlib.util, "find_spec", lambda _: SimpleNamespace(origin=str(target)))
    assert module.main() == 0
    assert target.read_text() == "new\n"
    assert module.main() == 0
    assert target.read_text() == "new\n"
    target.write_text("incompatible\n")
    assert module.main() == 1
    assert target.read_text() == "incompatible\n"
    monkeypatch.setattr(module.md, "version", lambda _: "0.35.0")
    assert module.main() == 0
    assert target.read_text() == "incompatible\n"
