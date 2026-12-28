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
from pathlib import Path
from unittest.mock import MagicMock

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
CCAE_ROOT = REPO_ROOT / "examples" / "features" / "observability"
LOG_UPLOAD_ENV = "CCAE_REPORTER_LOG_UPLOAD"
os.environ.setdefault("CCAE_REPORTER_LOG_LEVEL", "NULL")


@pytest.fixture
def modules(monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.syspath_prepend(str(CCAE_ROOT))
    config_mod = importlib.import_module("ccae_reporter.config")
    original_config = config_mod.ConfigUtil.config
    mods = {
        "config": config_mod,
        "util": importlib.import_module("ccae_reporter.common.util"),
        "base": importlib.import_module("ccae_reporter.backends.base_backend"),
        "motor": importlib.import_module("ccae_reporter.backends.motor_backend"),
    }
    yield mods
    config_mod.ConfigUtil.config = original_config


@pytest.mark.parametrize(
    "value, expected",
    [(None, True), ("1", True), ("ON", True), ("0", False), ("no", False), (" 0 ", False)],
)
def test_log_upload_enabled_switch(
    modules: dict, monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool
) -> None:
    if value is None:
        monkeypatch.delenv(LOG_UPLOAD_ENV, raising=False)
    else:
        monkeypatch.setenv(LOG_UPLOAD_ENV, value)
    assert modules["util"].log_upload_enabled() is expected


@pytest.mark.parametrize("enabled", [False, True])
def test_motor_backend_toggles_log_collector(modules: dict, monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    modules["config"].ConfigUtil.config = {
        "motor_controller_config": {"api_config": {"controller_api_port": 1026, "observability_api_port": 1027}},
        "motor_coordinator_config": {"api_config": {"coordinator_obs_port": 1027}},
    }
    collector = MagicMock()
    monkeypatch.setattr(modules["base"], "Collector", collector)
    monkeypatch.setattr(modules["motor"], "SafeHTTPSClient", MagicMock())
    monkeypatch.setattr(modules["base"], "Log", MagicMock())
    monkeypatch.setattr(modules["motor"], "Log", MagicMock())
    monkeypatch.setenv("POD_IP", "10.0.0.1")
    monkeypatch.setenv(LOG_UPLOAD_ENV, "1" if enabled else "0")

    backend = modules["motor"].MotorBackend("Controller")

    if enabled:
        collector.assert_called_once_with(identity="Controller")
        assert backend.log_collector is collector.return_value
    else:
        collector.assert_not_called()
        assert backend.log_collector is None
        assert backend.fetch_log_messages() is None
