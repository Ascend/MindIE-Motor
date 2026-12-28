# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Protocol checks for the standalone CCAE Reporter; HTTP is replaced by a recorder."""

from __future__ import annotations

import importlib
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _reporter(monkeypatch: pytest.MonkeyPatch, identity: str = "Controller"):
    monkeypatch.setenv("MODEL_NAME", "model-1")
    root = Path(__file__).resolve().parents[3] / "examples" / "features" / "observability"
    monkeypatch.syspath_prepend(str(root))
    mod = importlib.import_module("ccae_reporter.reporters.ccae_reporter")
    reporter = mod.CCAEReporter.__new__(mod.CCAEReporter)
    reporter.identity, reporter.component_type = identity, int(identity == "Coordinator")
    reporter.version, reporter.model_id_period = "test-version", {"model-1": [False, 1, 0.0]}
    reporter.logger, reporter.alarm_cache = MagicMock(), {}
    reporter.heart_beat_ready = threading.Event()
    calls = []
    entry = {"modelID": "model-1", "inventories": {"forceUpdate": False}, "metrics": {"metricPeriod": 1}}
    entry["logsServer"] = {"topic": "topic-1", "servicePort": 1027}
    register = {"retCode": 0, "reqList": [entry]}

    class Client:
        def do_post(self, path, data=None):
            calls.append(("POST", path, data))
            payload = register if path.endswith("/register") else {"retCode": 0}
            return SimpleNamespace(status_code=200, json=lambda: payload, text=str(payload))

        def do_get(self, path, params=None):
            calls.append(("GET", path, params))
            return SimpleNamespace(status_code=200, json=lambda: {"data": {}}, text="{}")

    reporter.http_client = Client()
    return reporter, calls


def test_heartbeat_register_and_event_paths(monkeypatch):
    controller, calls = _reporter(monkeypatch)
    controller.send_heart_beat()
    assert calls[0][:2] == ("POST", "/rest/ccaeommgmt/v1/managers/mindie/register")
    payload = calls[0][2]
    assert payload["componentType"] == 0 and payload["version"] == "test-version"
    assert payload["modelServiceInfo"] == [{"modelID": "model-1", "modelName": "model-1"}]
    assert controller.heart_beat_ready.is_set() and controller.log_topic == "topic-1"

    coordinator, coordinator_calls = _reporter(monkeypatch, "Coordinator")
    coordinator.send_heart_beat()
    assert coordinator_calls[0][2]["componentType"] == 1

    alarm = {"category": 1, "alarmId": "alarm-1", "detail": "x"}
    inventory = {"componentType": 0, "modelServiceInfo": []}
    assert controller.upload_alarm([alarm]) is True
    controller.upload_inventory(inventory)
    assert calls[-2:] == [
        ("POST", "/rest/ccaeommgmt/v1/managers/mindie/events", [alarm]),
        ("POST", "/rest/ccaeommgmt/v1/managers/mindie/inventory", inventory),
    ]
