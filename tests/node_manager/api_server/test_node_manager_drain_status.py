# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.

"""Unit tests for GET /node-manager/drain-status (engine drain counters)."""

import os
from unittest.mock import MagicMock

# tests/node_manager/conftest.py sets CONFIG_PATH='tests/jsons'; on Windows that
# becomes a backslash path that patch_check rejects.  These tests never read it.
os.environ["CONFIG_PATH"] = ""

from fastapi import FastAPI
from fastapi.testclient import TestClient

import motor.node_manager.api_server.node_manager_api as node_manager_api


def _client(monkeypatch, engines):
    daemon = MagicMock()
    daemon.get_engine_drain_status.return_value = engines
    monkeypatch.setattr(node_manager_api, "Daemon", lambda: daemon)
    app = FastAPI()
    app.include_router(node_manager_api.routes)
    return TestClient(app)


def test_drain_status_sums_engines_and_flags_drained(monkeypatch):
    client = _client(monkeypatch, [{"waiting": 0, "running": 0}, {"waiting": 0, "running": 0}])
    body = client.get("/node-manager/drain-status").json()
    assert (body["waiting"], body["running"], body["drained"]) == (0, 0, True)

    body = (
        _client(monkeypatch, [{"waiting": 2, "running": 3}, {"waiting": 1, "running": 4}])
        .get("/node-manager/drain-status")
        .json()
    )
    assert (body["waiting"], body["running"], body["drained"]) == (3, 7, False)


def test_drain_status_fails_closed_when_the_probe_breaks(monkeypatch):
    daemon = MagicMock()
    daemon.get_engine_drain_status.side_effect = RuntimeError("engine unreachable")
    monkeypatch.setattr(node_manager_api, "Daemon", lambda: daemon)
    app = FastAPI()
    app.include_router(node_manager_api.routes)

    assert TestClient(app).get("/node-manager/drain-status").status_code == 502


def test_drain_status_is_not_drained_when_a_single_counter_is_non_zero(monkeypatch):
    waiting = _client(monkeypatch, [{"waiting": 1, "running": 0}]).get("/node-manager/drain-status").json()
    running = _client(monkeypatch, [{"waiting": 0, "running": 2}]).get("/node-manager/drain-status").json()

    assert waiting["drained"] is False and running["drained"] is False


def test_drain_status_lists_every_engine_verbatim(monkeypatch):
    engines = [{"waiting": 1, "running": 2}, {"waiting": 3, "running": 4}]

    body = _client(monkeypatch, engines).get("/node-manager/drain-status").json()

    assert body["engines"] == engines and body["metrics_available"] is True
