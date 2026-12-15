# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Backport vLLM PR #50265 to 0.34.0 before starting the engine."""

import importlib.metadata as md
import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def main() -> int:
    """Skip other versions and already-applied patches; fail on incompatible sources."""
    version = md.version("vllm")
    if version.split("+")[0] != "0.34.0":
        logger.info("Skip request recompute patch: vLLM %s is not 0.34.0", version)
        return 0

    spec = importlib.util.find_spec("vllm")
    patch_tool = shutil.which("patch")
    git_tool = shutil.which("git")
    if spec is None or spec.origin is None or (patch_tool is None and git_tool is None):
        logger.error("Request recompute patch requires vLLM source files and either patch or git")
        return 1
    root = Path(spec.origin).resolve().parent.parent
    patch = Path(__file__).resolve().parent / "0.34.0" / "vllm_recompute.patch"
    if not patch.is_file():
        logger.error("Request recompute patch not found: %s", patch)
        return 1

    def run_apply(*options: str) -> subprocess.CompletedProcess:
        env = None
        if patch_tool is not None:
            command = [patch_tool, "-p1", "--batch", "--fuzz=0", *options, "-i", str(patch)]
        else:
            # A parent repository can make git apply silently skip every path in a Git diff.
            env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.parent))
            env.pop("GIT_DIR", None)
            env.pop("GIT_WORK_TREE", None)
            command = [git_tool, "apply", "-p1"]
            if "--reverse" in options:
                command.append("--reverse")
            if "--dry-run" in options:
                command.append("--check")
            command.append(str(patch))
        return subprocess.run(
            command,
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    if run_apply("--reverse", "--force", "--dry-run").returncode == 0:
        logger.info("vLLM request recompute patch already applied")
        return 0
    result = run_apply("--forward", "--dry-run")
    if result.returncode == 0:
        result = run_apply("--forward")
    if result.returncode != 0:
        logger.error("Failed to apply vLLM request recompute patch: %s", (result.stdout + result.stderr).strip())
        return 1
    logger.info("Applied vLLM PR #50265; set request_failure_policy=recompute to preserve requests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
