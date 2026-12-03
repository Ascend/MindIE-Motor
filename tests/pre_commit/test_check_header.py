# Copyright (c) 2026 ZhengDe. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Protect contributor attribution through the public header checker and fixer."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def header_hook() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "pre-commit" / "check_header.py"
    spec = importlib.util.spec_from_file_location("header_regression", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def contributor_source(header_hook: ModuleType) -> str:
    return "# Copyright (c) Example Contributor.\n" + "".join(header_hook.LICENSE_LINES[1:]) + "\nVALUE = 1\n"


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_complete_contributor_header_passes_without_duplicate_attribution(
    header_hook: ModuleType, contributor_source: str, tmp_path: Path, line_ending: str
) -> None:
    path = tmp_path / "contributor.py"
    original = contributor_source.replace("\n", line_ending).encode("utf-8")
    path.write_bytes(original)
    assert header_hook.main(["--check", str(path)]) == 0
    assert path.read_bytes() == original
    assert header_hook.process_file(path) is False
    assert header_hook.process_file(path) is False
    assert path.read_bytes() == original
    assert path.read_bytes().count(b"# Copyright (c) ") == 1


@pytest.mark.parametrize("damage", ["missing-line", "changed-line", "empty-author", "blank-author"])
def test_invalid_contributor_license_is_rejected_without_editing(
    header_hook: ModuleType, contributor_source: str, tmp_path: Path, damage: str
) -> None:
    lines = contributor_source.splitlines(keepends=True)
    if damage == "missing-line":
        del lines[3]
    elif damage == "changed-line":
        lines = [line.replace("NON-INFRINGEMENT", "CHANGED") for line in lines]
    else:
        lines[0] = "# Copyright (c) " + (" \t " if damage == "blank-author" else "") + "\n"
    original = "".join(lines).encode("utf-8")
    path = tmp_path / "invalid.py"
    path.write_bytes(original)
    assert header_hook.main(["--check", str(path)]) == 1
    assert path.read_bytes() == original


@pytest.mark.parametrize("complete", [False, True])
def test_existing_huawei_header_acceptance_is_unchanged(
    header_hook: ModuleType, tmp_path: Path, complete: bool
) -> None:
    original = (
        "".join(header_hook.LICENSE_LINES if complete else header_hook.LICENSE_LINES[:1]) + "\nVALUE = 1\n"
    ).encode()
    path = tmp_path / "existing.py"
    path.write_bytes(original)
    assert header_hook.main(["--check", str(path)]) == 0
    assert path.read_bytes() == original
