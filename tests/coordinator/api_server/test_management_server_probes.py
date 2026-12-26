# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Management-plane probe endpoints and the precision alarm-clear route.

These tests pin the HTTP contract of the endpoints that Kubernetes (and the
Controller) poll, plus ``POST /precision/alarm_cleared``:

* ``GET /startup`` and the three-state ``GET /liveness`` mapping
  (OK -> 200, daemon-exited / heartbeat-stale -> 503 with a stable detail);
* ``GET /readiness`` maps ``ReadinessResult`` to 200/503 via ``_READINESS_503``,
  remembers readiness across calls (``_readiness_was_ready``), lets probe
  ``HTTPException``s pass through untouched, and converts unexpected probe
  failures into a 500;
* ``GET /`` advertises the management endpoint list;
* ``POST /precision/alarm_cleared`` validates its body structurally (empty /
  non-JSON / non-object / missing or non-integer ``d_instance_id`` -> 400),
  normalizes a non-positive ``p_instance_id`` to ``None``, and answers 503
  when the control plane is unavailable or rejects the dismissal.

The probe / scheduler collaborators are stubbed at the seam the routes call;
the instance-pool routes are covered separately in
``test_management_server_instances.py``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from motor.config.coordinator import CoordinatorConfig
from motor.coordinator import domain as domain_pkg
from motor.coordinator.api_server.management_server import ManagementServer
from motor.coordinator.domain.probe import LivenessResult, ReadinessProbeOutput, ReadinessResult


@pytest.fixture(name="client_and_mgmt")
def fixture_client_and_mgmt(monkeypatch):
    """A management client without the KV conductor (constructor side effect)."""
    monkeypatch.setattr(
        domain_pkg.instance_manager.ConductorApiClient, "register_kv_instance", staticmethod(lambda *a, **k: None)
    )
    monkeypatch.setattr(
        domain_pkg.instance_manager.ConductorApiClient, "unregister_kv_instance", staticmethod(lambda *a, **k: None)
    )
    mgmt = ManagementServer(CoordinatorConfig())
    test_client = TestClient(mgmt.management_app)
    yield test_client, mgmt
    test_client.close()


def _stub_readiness(mgmt, monkeypatch, result: ReadinessResult, is_ready: bool) -> AsyncMock:
    out = ReadinessProbeOutput(result=result, is_ready=is_ready, instance_readiness=None)
    probe = AsyncMock(return_value=out)
    monkeypatch.setattr(mgmt._readiness_probe, "check", probe)
    return probe


class TestStartupProbe:
    def test_startup_returns_ok(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.get("/startup")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "message": "Coordinator is starting up"}


class TestLiveness:
    def test_liveness_ok(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        monkeypatch.setattr(mgmt._liveness_probe, "check", lambda: LivenessResult.OK)
        response = client.get("/liveness")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "message": "Coordinator is alive"}

    @pytest.mark.parametrize(
        ("result", "detail_fragment"),
        [
            (LivenessResult.DAEMON_EXITED, "daemon has exited"),
            (LivenessResult.HEARTBEAT_STALE, "heartbeat stale"),
        ],
    )
    def test_liveness_failures_answer_503(self, client_and_mgmt, monkeypatch, result, detail_fragment):
        client, mgmt = client_and_mgmt
        monkeypatch.setattr(mgmt._liveness_probe, "check", lambda: result)
        response = client.get("/liveness")
        assert response.status_code == 503
        assert detail_fragment in response.json()["detail"]


class TestReadiness:
    def test_ready_master(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        _stub_readiness(mgmt, monkeypatch, ReadinessResult.OK_MASTER, is_ready=True)
        response = client.get("/readiness")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["ready"] is True
        assert body["message"] == "Coordinator is master"

    def test_ready_standby(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        _stub_readiness(mgmt, monkeypatch, ReadinessResult.OK_STANDBY, is_ready=True)
        response = client.get("/readiness")
        assert response.status_code == 200
        assert response.json()["message"] == "Coordinator is ok"

    @pytest.mark.parametrize(
        ("result", "detail"),
        [
            (ReadinessResult.NOT_MASTER, "Coordinator is not master"),
            (ReadinessResult.HEARTBEAT_STALE, "Coordinator daemon heartbeat stale; not ready"),
            (ReadinessResult.DAEMON_EXITED, "Coordinator daemon has exited; not ready"),
        ],
    )
    def test_readiness_503_results(self, client_and_mgmt, monkeypatch, result, detail):
        client, mgmt = client_and_mgmt
        _stub_readiness(mgmt, monkeypatch, result, is_ready=False)
        response = client.get("/readiness")
        assert response.status_code == 503
        assert response.json()["detail"] == detail

    def test_readiness_reports_unready_without_routable_topology(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        _stub_readiness(mgmt, monkeypatch, ReadinessResult.OK_STANDBY, is_ready=False)

        response = client.get("/readiness")
        assert response.status_code == 200
        assert response.json()["ready"] is False

    def test_readiness_remembers_state_across_calls(self, client_and_mgmt, monkeypatch):
        """503 then 200 must flip ``_readiness_was_ready`` (drives ready-transition logging)."""
        client, mgmt = client_and_mgmt
        assert mgmt._readiness_was_ready is None

        _stub_readiness(mgmt, monkeypatch, ReadinessResult.NOT_MASTER, is_ready=False)
        assert client.get("/readiness").status_code == 503
        assert mgmt._readiness_was_ready is False

        _stub_readiness(mgmt, monkeypatch, ReadinessResult.OK_MASTER, is_ready=True)
        assert client.get("/readiness").status_code == 200
        assert mgmt._readiness_was_ready is True

    def test_probe_http_exception_passes_through(self, client_and_mgmt, monkeypatch):
        """Probe-raised HTTPExceptions keep their status and detail verbatim."""
        client, mgmt = client_and_mgmt
        probe = AsyncMock(side_effect=HTTPException(status_code=418, detail="custom probe failure"))
        monkeypatch.setattr(mgmt._readiness_probe, "check", probe)
        response = client.get("/readiness")
        assert response.status_code == 418
        assert response.json()["detail"] == "custom probe failure"

    def test_unexpected_probe_error_is_500(self, client_and_mgmt, monkeypatch):
        _, mgmt = client_and_mgmt
        strict_client = TestClient(mgmt.management_app, raise_server_exceptions=False)
        try:
            probe = AsyncMock(side_effect=RuntimeError("shm gone"))
            monkeypatch.setattr(mgmt._readiness_probe, "check", probe)
            response = strict_client.get("/readiness")
        finally:
            # Same style as the client_and_mgmt teardown: TestClient is used
            # without entering its context manager (that would run the real
            # app lifespan), so close must be explicit - finally keeps it
            # closed even if an assertion above fails.
            strict_client.close()
        assert response.status_code == 500


class TestRootEndpoint:
    def test_root_lists_endpoints(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.get("/")
        assert response.status_code == 200
        body = response.json()
        assert body["service"] == "Motor Coordinator Management Server"
        endpoints = body["endpoints"]
        for path in ("/liveness", "/startup", "/readiness", "/instances", "/instances/refresh"):
            assert any(key.endswith(path) for key in endpoints), f"{path} not advertised: {list(endpoints)}"


class TestPrecisionAlarmCleared:
    @staticmethod
    def _patch_scheduler(mgmt, monkeypatch, dismissed=True) -> AsyncMock:
        dismiss = AsyncMock(return_value=dismissed)
        monkeypatch.setattr(
            mgmt._control_plane,
            "scheduler",
            SimpleNamespace(dismiss_precision_alarm_state=dismiss),
        )
        return dismiss

    def test_empty_body_is_400(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.post("/precision/alarm_cleared")
        assert response.status_code == 400
        assert response.json()["detail"] == "Request body cannot be empty"

    def test_malformed_json_is_400(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.post(
            "/precision/alarm_cleared",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert "Invalid JSON format" in response.json()["detail"]

    def test_non_object_body_is_400(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.post("/precision/alarm_cleared", json=[1, 2])
        assert response.status_code == 400
        assert response.json()["detail"] == "Request body must be a JSON object"

    def test_missing_d_instance_id_is_400(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.post("/precision/alarm_cleared", json={})
        assert response.status_code == 400
        assert response.json()["detail"] == "Missing required field: d_instance_id"

    def test_non_integer_d_instance_id_is_400(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.post("/precision/alarm_cleared", json={"d_instance_id": "abc"})
        assert response.status_code == 400
        assert "Invalid d_instance_id" in response.json()["detail"]

    def test_non_integer_p_instance_id_is_400(self, client_and_mgmt):
        client, _ = client_and_mgmt
        response = client.post("/precision/alarm_cleared", json={"d_instance_id": 1, "p_instance_id": "abc"})
        assert response.status_code == 400
        assert "Invalid p_instance_id" in response.json()["detail"]

    def test_control_plane_unavailable_is_503(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        monkeypatch.setattr(mgmt._control_plane, "scheduler", None)
        response = client.post("/precision/alarm_cleared", json={"d_instance_id": 42})
        assert response.status_code == 503
        assert response.json()["detail"] == "Control plane unavailable"

    def test_rejected_dismissal_is_503(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        self._patch_scheduler(mgmt, monkeypatch, dismissed=False)
        response = client.post("/precision/alarm_cleared", json={"d_instance_id": 42})
        assert response.status_code == 503
        assert response.json()["detail"] == "Failed to clear precision alarm scheduler state"

    def test_successful_dismissal(self, client_and_mgmt, monkeypatch):
        client, mgmt = client_and_mgmt
        dismiss = self._patch_scheduler(mgmt, monkeypatch, dismissed=True)
        response = client.post(
            "/precision/alarm_cleared",
            json={"d_instance_id": 42, "p_instance_id": 7},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "success"
        dismiss.assert_awaited_once_with(p_instance_id=7, d_instance_id=42)

    def test_non_positive_p_instance_id_normalized_to_none(self, client_and_mgmt, monkeypatch):
        """A non-positive ``p_instance_id`` (e.g. -1) is treated as "no prefill side"."""
        client, mgmt = client_and_mgmt
        dismiss = self._patch_scheduler(mgmt, monkeypatch, dismissed=True)
        response = client.post(
            "/precision/alarm_cleared",
            json={"d_instance_id": 42, "p_instance_id": -1},
        )
        assert response.status_code == 200, response.text
        dismiss.assert_awaited_once_with(p_instance_id=None, d_instance_id=42)
