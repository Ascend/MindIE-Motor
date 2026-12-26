# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.

"""Unit tests for the Coordinator connection drain hook."""

from fastapi.testclient import TestClient

from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.api_server.management_server import ManagementServer


def test_connection_drain_creates_worker_marker_for_local_request(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_IP", "10.0.0.1")
    monkeypatch.setenv("MOTOR_COORDINATOR_DRAIN_DIR", str(tmp_path))
    mgmt = ManagementServer(CoordinatorConfig())
    local = TestClient(mgmt.management_app, client=("10.0.0.1", 12345))
    remote = TestClient(mgmt.management_app, client=("10.0.0.2", 12345))

    assert remote.get("/connection-drain").status_code == 403
    assert remote.post("/connection-drain").status_code == 403
    assert local.get("/connection-drain").json()["requested"] is False
    assert not (tmp_path / "requested").exists()
    assert local.post("/connection-drain").json() == {"requested": True}
    assert local.post("/connection-drain").status_code == 202
    assert (tmp_path / "requested").is_file()
    status = local.get("/connection-drain").json()
    assert status["requested"] is True
    assert status["expected_workers"] == mgmt.coordinator_config.inference_workers_config.num_workers
    assert status["drained"] is False


def test_prestop_returns_after_first_complete_worker_report(monkeypatch):
    from unittest.mock import Mock

    from motor.coordinator.process import connection_drain

    monkeypatch.setattr(connection_drain.time, "monotonic", lambda: 0)
    monkeypatch.setattr(connection_drain.time, "sleep", lambda _: None)
    sample = Mock(side_effect=[RuntimeError("GET failed"), {"drained": False}, {"drained": True}])

    assert connection_drain.wait_for_prestop_drain(sample, 10)
    assert sample.call_count == 3


def test_prestop_allows_route_propagation_within_budget(monkeypatch):
    from unittest.mock import Mock

    from motor.coordinator.process import connection_drain

    monkeypatch.setenv("POD_IP", "10.0.0.1")
    monkeypatch.setattr(CoordinatorConfig, "from_json", lambda _: CoordinatorConfig())
    monkeypatch.setattr(connection_drain.time, "monotonic", lambda: 100)
    sleep = Mock()
    monkeypatch.setattr(connection_drain.time, "sleep", sleep)

    def verify(_sample, deadline):
        sleep.assert_called_once_with(10)
        assert deadline == 670

    monkeypatch.setattr(connection_drain, "wait_for_prestop_drain", verify)
    connection_drain.main()
