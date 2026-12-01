# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Observability-plane HTTP contract: /health, /metrics, /instance/metrics, /instances.

* ``GET /health`` reports ``ok`` plus an ISO-8601 UTC timestamp;
* ``GET /instance/metrics`` is a deprecated-endpoint notice (410 Gone) pointing
  at ``GET /metrics?type=instance``;
* ``GET /metrics`` forwards ``type`` / ``role`` / ``format`` into
  ``MetricsCollector.get_metrics`` with stable defaults (``full`` / None /
  ``prometheus``), answers ``str`` results as Prometheus plain text and
  ``dict`` results as JSON, and maps a ``ValueError`` (unsupported format) to
  400. A standby coordinator (role shm says non-master) serves only the
  standby banner text;
* ``GET /instances`` requires a live scheduler client: no client, a failing
  status fetch, or a ``None`` status all answer 503; a payload is passed
  through verbatim. The management API key gates it when enabled.

The scheduler connection is stubbed at ``get_client()``; the app is built
without a lifespan, so no background threads are started.
"""

import json as jsonlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from motor.common.utils.singleton import ThreadSafeSingleton
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.api_server.app_builder import AppBuilder
from motor.coordinator.api_server.observability_server import ObservabilityServer
from motor.coordinator.metrics.metrics_collector import MetricsCollector

MGMT_KEY_HEADER = "X-Motor-Management-Key"


def _build_server() -> ObservabilityServer:
    """Assemble an ObservabilityServer without connecting to a scheduler.

    ``_central_lifecycle`` mirrors ``__init__``: it must exist (even as
    ``None``) before ``_register_routes()``, which guards its new
    agent-status route registration on it. When master adds further
    ``__init__`` attributes touched by ``_register_routes``, extend this
    builder accordingly.
    """
    config = CoordinatorConfig()
    server = ObservabilityServer.__new__(ObservabilityServer)
    server.coordinator_config = config
    server._mgmt_api_key_config = config.mgmt_api_key_config
    server._mgmt_api_key = ""
    server._central_lifecycle = None
    server._scheduler_connection = SimpleNamespace(get_client=lambda: None)
    server.observability_app = AppBuilder(config).create_observability_app()
    server._register_routes()
    return server


@pytest.fixture(name="client")
def fixture_client():
    server = _build_server()
    test_client = TestClient(server.observability_app)
    yield test_client, server
    test_client.close()


@pytest.fixture(autouse=True)
def _cleanup_metrics_singleton():
    """Keep the process-wide MetricsCollector singleton from leaking state
    between modules (mirrors the cleanup in tests/coordinator/core/test_metrics.py).
    """
    yield
    ThreadSafeSingleton._instances.pop(MetricsCollector, None)


class TestHealth:
    def test_health_reports_ok_and_utc_timestamp(self, client):
        test_client, _ = client
        response = test_client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        # The timestamp must be ISO-8601 and end in UTC.
        assert body["timestamp"].endswith("+00:00")
        datetime.fromisoformat(body["timestamp"])  # must not raise


class TestInstanceMetricsDeprecation:
    def test_instance_metrics_answers_410(self, client):
        test_client, _ = client
        response = test_client.get("/instance/metrics")
        assert response.status_code == 410
        assert "deprecated" in response.text
        assert "GET /metrics?type=instance" in response.text


class TestMetrics:
    def test_default_params_forwarded(self, client, monkeypatch):
        test_client, _ = client
        captured = {}

        def fake_get_metrics(self, metrics_type="full", role=None, metrics_format="prometheus"):
            captured.update(metrics_type=metrics_type, role=role, metrics_format=metrics_format)
            return "# HELP some metric\n"

        monkeypatch.setattr(MetricsCollector, "get_metrics", fake_get_metrics)
        response = test_client.get("/metrics")
        assert response.status_code == 200
        assert captured == {"metrics_type": "full", "role": None, "metrics_format": "prometheus"}

    def test_query_params_forwarded(self, client, monkeypatch):
        test_client, _ = client
        captured = {}

        def fake_get_metrics(self, metrics_type="full", role=None, metrics_format="prometheus"):
            captured.update(metrics_type=metrics_type, role=role, metrics_format=metrics_format)
            return ""

        monkeypatch.setattr(MetricsCollector, "get_metrics", fake_get_metrics)
        test_client.get("/metrics?type=role&role=prefill&format=otel")
        assert captured == {"metrics_type": "role", "role": "prefill", "metrics_format": "otel"}

    def test_string_result_is_plain_text(self, client, monkeypatch):
        test_client, _ = client
        monkeypatch.setattr(MetricsCollector, "get_metrics", lambda self, **k: "# TYPE motor:x counter\n")
        response = test_client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert response.text.startswith("# TYPE motor:x")

    def test_dict_result_is_json(self, client, monkeypatch):
        test_client, _ = client
        monkeypatch.setattr(MetricsCollector, "get_metrics", lambda self, **k: {"resourceMetrics": []})
        response = test_client.get("/metrics?format=otel")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {"resourceMetrics": []}

    def test_value_error_maps_to_400(self, client, monkeypatch):
        test_client, _ = client

        def fake_get_metrics(self, **k):
            # An unrelated collector-side ValueError: the route must not
            # special-case the format message, any ValueError maps to 400.
            raise ValueError("collector is not initialized")

        monkeypatch.setattr(MetricsCollector, "get_metrics", fake_get_metrics)
        response = test_client.get("/metrics?format=xml")
        assert response.status_code == 400
        assert response.json()["detail"] == "collector is not initialized"

    def test_unsupported_format_is_400_without_mocks(self, client):
        """The route delegates to the real collector, whose ValueError becomes 400.

        Validation lives inside MetricsCollector.get_metrics() (not in the
        route), so this case exercises the real error path without mocks.
        """
        test_client, _ = client
        response = test_client.get("/metrics?format=xml")
        assert response.status_code == 400
        assert "Unsupported metrics format: xml" in response.json()["detail"]

    def test_standby_serves_banner_text(self, client, monkeypatch):
        """A standby coordinator must not republish engine metrics (only the banner)."""
        test_client, _ = client
        # Pre-seed the singleton with a bare instance (``_initialized`` set so
        # the route-level ``MetricsCollector()`` constructor is a no-op): no
        # background thread, no CoordinatorConfig side effects, and this
        # module's autouse cleanup removes it afterwards. The collector's
        # standby logic itself belongs to the core metrics tests; this route
        # test pins the banner passthrough contract.
        bare = MetricsCollector.__new__(MetricsCollector)
        bare._initialized = True
        ThreadSafeSingleton._instances[MetricsCollector] = bare
        monkeypatch.setattr(MetricsCollector, "_should_serve_metrics", lambda self: False)
        response = test_client.get("/metrics")
        assert response.status_code == 200
        assert response.text == "# coordinator standby; metrics are served by the master\n"


class TestInstances:
    def test_no_scheduler_client_is_503(self, client):
        test_client, _ = client
        response = test_client.get("/instances")
        assert response.status_code == 503
        assert response.json()["detail"] == "Coordinator control plane is unavailable"

    def test_failing_status_fetch_is_503(self, client):
        test_client, server = client
        client_stub = SimpleNamespace(get_instance_status=AsyncMock(side_effect=RuntimeError("zmq down")))
        server._scheduler_connection = SimpleNamespace(get_client=lambda: client_stub)
        response = test_client.get("/instances")
        assert response.status_code == 503
        assert response.json()["detail"] == "Coordinator instance status is unavailable"

    def test_none_status_is_503(self, client):
        test_client, server = client
        client_stub = SimpleNamespace(get_instance_status=AsyncMock(return_value=None))
        server._scheduler_connection = SimpleNamespace(get_client=lambda: client_stub)
        response = test_client.get("/instances")
        assert response.status_code == 503
        assert response.json()["detail"] == "Coordinator instance status is unavailable"

    def test_status_payload_passes_through(self, client):
        test_client, server = client
        payload = {"instances": [{"id": 4097, "role": "prefill"}], "count": 1}
        client_stub = SimpleNamespace(get_instance_status=AsyncMock(return_value=payload))
        server._scheduler_connection = SimpleNamespace(get_client=lambda: client_stub)
        response = test_client.get("/instances")
        assert response.status_code == 200
        assert response.json() == payload

    def test_management_api_key_gates_instances(self, client, monkeypatch):
        test_client, server = client
        monkeypatch.setattr(server._mgmt_api_key_config, "enable_api_key", True)
        monkeypatch.setattr(server, "_mgmt_api_key", "obs-secret")
        payload = {"instances": [], "count": 0}
        client_stub = SimpleNamespace(get_instance_status=AsyncMock(return_value=payload))
        server._scheduler_connection = SimpleNamespace(get_client=lambda: client_stub)

        assert test_client.get("/instances").status_code == 401
        assert test_client.get("/instances", headers={MGMT_KEY_HEADER: "wrong"}).status_code == 403
        response = test_client.get("/instances", headers={MGMT_KEY_HEADER: "obs-secret"})
        assert response.status_code == 200
        assert jsonlib.loads(response.text) == payload
