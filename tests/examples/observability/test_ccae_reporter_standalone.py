# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from __future__ import annotations

import importlib
import os
import threading
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
CCAE_ROOT = REPO_ROOT / "examples" / "features" / "observability"
os.environ.setdefault("CCAE_REPORTER_LOG_LEVEL", "NULL")


@pytest.fixture
def run_mod(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(CCAE_ROOT))
    return importlib.import_module("ccae_reporter.run")


class _Runner:
    instances = []

    def __init__(self, identity: str):
        self.identity = identity
        self.thread_name: str | None = None
        _Runner.instances.append(self)

    def run(self):
        self.thread_name = threading.current_thread().name

    def stop(self):
        pass


def test_main_starts_both_identities_on_worker_threads(run_mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    _Runner.instances = []
    monkeypatch.delenv("CCAE_REPORTER_IDENTITY", raising=False)
    monkeypatch.setattr(run_mod, "_wait_for_reporter_enabled", MagicMock())
    monkeypatch.setattr(run_mod, "Runner", _Runner)

    run_mod.main(["run.py"])

    assert [runner.identity for runner in _Runner.instances] == ["Controller", "Coordinator"]
    assert {runner.thread_name for runner in _Runner.instances} == {
        "ccae-reporter-Controller",
        "ccae-reporter-Coordinator",
    }
