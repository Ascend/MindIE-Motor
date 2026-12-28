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
import json
from pathlib import Path

import pytest


def _add_ccae_path(monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo_root / "examples" / "features" / "observability"))


@pytest.fixture
def run_mod(monkeypatch: pytest.MonkeyPatch):
    _add_ccae_path(monkeypatch)
    config_mod = importlib.import_module("ccae_reporter.config")
    run_module = importlib.import_module("ccae_reporter.run")
    original_config = config_mod.ConfigUtil.config
    yield config_mod, run_module
    config_mod.ConfigUtil.config = original_config


def _config(north: dict | None, tls: dict | None) -> dict:
    deploy = {"tls_config": {}} if tls is None else {"tls_config": {"north_tls_config": tls}}
    return {"north_config": north, "motor_deploy_config": deploy}


def test_reporter_disabled_without_north_config(run_mod) -> None:
    config_mod, run_module = run_mod
    config_mod.ConfigUtil.config = _config(None, {"enable_tls": False})

    assert run_module.reporter_enabled() is False


def test_reporter_disabled_without_north_tls_section(run_mod) -> None:
    config_mod, run_module = run_mod
    config_mod.ConfigUtil.config = _config({"name": "ccae_reporter"}, None)

    assert run_module.reporter_enabled() is False


def test_reporter_enabled_with_ccae_reporter_and_north_tls(run_mod) -> None:
    config_mod, run_module = run_mod
    config_mod.ConfigUtil.config = _config({"name": "ccae_reporter"}, {"enable_tls": False})

    assert run_module.reporter_enabled() is True


def test_reporter_ignores_other_north_config_names(run_mod) -> None:
    config_mod, run_module = run_mod
    config_mod.ConfigUtil.config = _config({"name": "mindie_motor"}, {"enable_tls": False})

    assert run_module.reporter_enabled() is False


def test_resolve_identities_always_serves_both_control_planes(run_mod, monkeypatch) -> None:
    _, run_module = run_mod

    assert run_module.resolve_identities() == ["Controller", "Coordinator"]
    monkeypatch.setenv("CCAE_REPORTER_IDENTITY", "Controller")
    assert run_module.resolve_identities(["run.py", "Coordinator"]) == ["Controller", "Coordinator"]


def test_reporter_enabled_reads_user_config_file(run_mod, monkeypatch, tmp_path) -> None:
    config_mod, run_module = run_mod
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "user_config.json").write_text(
        json.dumps(_config({"name": "ccae_reporter"}, {"enable_tls": False})), encoding="utf-8"
    )
    monkeypatch.setenv("CONFIG_PATH", str(config_dir))
    config_mod.ConfigUtil.config = None

    assert run_module.reporter_enabled() is True
