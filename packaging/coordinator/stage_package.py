# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Prepare an isolated copy of Motor's Coordinator sources for the standalone wheel."""

import re
import shutil
import sys
from pathlib import Path


def stage_package(stage: Path) -> None:
    source = Path(__file__).resolve().parents[2] / "motor"
    package = stage / "coord"
    ignored = shutil.ignore_patterns("__pycache__", "target", "*.so", "*_pb2.py", "*_pb2_grpc.py")
    shutil.copytree(source / "coord", package, ignore=ignored)
    for name in ("common", "config", "coordinator"):
        shutil.copytree(source / name, package / name, ignore=ignored)

    conductor = package / "kv_conductor"
    conductor.mkdir()
    for name in ("__init__.py", "__main__.py"):
        shutil.copy2(source / "kv_conductor" / name, conductor / name)

    # Imports also occur in the command passed to the scheduler plugin subprocess.
    # Fold motor.coord into the root; keep the layout of the other components.
    imports = re.compile(r"\b(from|import) motor(?:\.coord\b)?\b")
    for path in package.rglob("*.py"):
        code = path.read_text(encoding="utf-8")
        updated = imports.sub(r"\1 coord", code)
        # CLI help and the module passed to python -m for initial registration.
        updated = re.sub(r"\bmotor\.coord\b", "coord", updated)
        # Fully qualified module names used by lazy domain exports.
        updated = updated.replace('"motor.coordinator.domain.', '"coord.coordinator.domain.')
        if path.is_relative_to(package / "common" / "logger"):
            updated = re.sub(r'"motor(?=[."])', '"coord', updated)
        if updated != code:
            path.write_text(updated, encoding="utf-8")

    with (package / "__init__.py").open("a", encoding="utf-8") as init:
        init.write('\nfrom importlib.metadata import version\n\n__version__ = version("mindie-motor-coord")\n')


if __name__ == "__main__":
    stage_package(Path(sys.argv[1]))
