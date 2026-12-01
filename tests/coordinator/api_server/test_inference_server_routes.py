# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Inference-plane routing contract: OpenAI/Anthropic endpoints, /v1/models, /v1/metaserver.

Scope: **route wiring contract only**. The route handlers delegate into the
router/dispatch layer, whose business behavior is covered by its own tests
(real handlers: ``tests/coordinator/test_http_server.py``); here we pin the
HTTP surface itself:

* the five inference endpoints exist and forward to the right handler with
  the right arguments (``RequestType`` per endpoint, ``require_max_tokens``
  True for ``/v1/messages`` and False for ``/v1/messages/count_tokens``),
  injecting the app-state ``RequestManager`` via ``Depends``;
* handler exceptions surface verbatim (a 400 ``HTTPException`` stays a 400);
* the API key gate: disabled by default, and when enabled a missing
  ``Authorization`` header answers 401 with ``WWW-Authenticate: Bearer``;
* ``GET /v1/models`` answers 503 when no AIGW model is configured and 200
  with the enriched model metadata otherwise;
* ``create_metaserver_app`` exposes ``POST /v1/metaserver`` which forwards to
  ``handle_metaserver_request`` with the config / scheduler / request manager.

The server is assembled via ``__new__`` (no scheduler connection, no
lifespan); handlers are stubbed at the instance seam the routes call.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import motor.coordinator.api_server.inference_server as inference_module
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.api_server.inference_server import InferenceServer
from motor.coordinator.models.request import RequestType

INFERENCE_PATHS = {
    "/v1/completions",
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/models",
}


def _build_server() -> InferenceServer:
    server = InferenceServer.__new__(InferenceServer)
    server.coordinator_config = CoordinatorConfig()
    server._api_key_config = server.coordinator_config.api_key_config
    server._agent_status_machine = None
    server._request_manager = SimpleNamespace(name="request-manager")
    app = FastAPI()
    app.state.request_manager = server._request_manager
    server._inference_app = app
    server._register_routes()
    return server


@pytest.fixture(name="client_and_server")
def fixture_client_and_server():
    server = _build_server()
    test_client = TestClient(server._inference_app)
    yield test_client, server
    test_client.close()


class TestRouteRegistration:
    def test_all_inference_paths_registered(self, client_and_server):
        _, server = client_and_server
        paths = {route.path for route in server._inference_app.routes if hasattr(route, "methods")}
        assert INFERENCE_PATHS <= paths

    def test_app_property_returns_registered_app(self, client_and_server):
        _, server = client_and_server
        assert server.app is server._inference_app


class TestOpenAIRoutes:
    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/v1/completions", {"model": "qwen", "prompt": "hi"}),
            ("/v1/chat/completions", {"model": "qwen", "messages": [{"role": "user", "content": "hi"}]}),
        ],
    )
    def test_completions_forward_to_openai_handler(self, client_and_server, monkeypatch, path, body):
        client, server = client_and_server
        handler = AsyncMock(return_value={"status": "ok"})
        monkeypatch.setattr(server, "_handle_openai_request", handler)
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "ok"}
        assert handler.await_count == 1
        _request_payload, request_type, request_manager = handler.await_args.args
        assert isinstance(request_type, RequestType) and request_type == RequestType.OPENAI
        assert request_manager is server._request_manager

    def test_handler_http_exception_surfaces_verbatim(self, client_and_server, monkeypatch):
        client, server = client_and_server
        monkeypatch.setattr(
            server,
            "_handle_openai_request",
            AsyncMock(side_effect=HTTPException(status_code=400, detail="prompt too long")),
        )
        response = client.post("/v1/completions", json={})
        assert response.status_code == 400
        assert response.json()["detail"] == "prompt too long"


class TestResponsesAndAnthropicRoutes:
    def test_responses_forwards_to_responses_handler(self, client_and_server, monkeypatch):
        client, server = client_and_server
        handler = AsyncMock(return_value={"id": "resp_1"})
        monkeypatch.setattr(server, "_handle_responses_request", handler)
        response = client.post("/v1/responses", json={"model": "qwen", "input": "hi"})
        assert response.status_code == 200
        assert response.json() == {"id": "resp_1"}
        assert handler.await_count == 1

    @pytest.mark.parametrize(
        ("path", "expected_require_max_tokens"),
        [
            ("/v1/messages", True),
            ("/v1/messages/count_tokens", False),
        ],
    )
    def test_anthropic_forwards_with_max_tokens_flag(
        self, client_and_server, monkeypatch, path, expected_require_max_tokens
    ):
        client, server = client_and_server
        handler = AsyncMock(return_value={"ok": True})
        monkeypatch.setattr(server, "_handle_anthropic_request", handler)
        response = client.post(path, json={"model": "qwen", "messages": []})
        assert response.status_code == 200, response.text
        _, request_type, request_manager = handler.await_args.args
        assert request_type == RequestType.ANTHROPIC
        assert request_manager is server._request_manager
        assert handler.await_args.kwargs["require_max_tokens"] is expected_require_max_tokens


class TestApiKeyGate:
    def test_disabled_by_default(self, client_and_server, monkeypatch):
        client, server = client_and_server
        monkeypatch.setattr(server, "_handle_openai_request", AsyncMock(return_value={}))
        assert client.post("/v1/completions", json={}).status_code == 200

    def test_missing_authorization_is_401(self, client_and_server, monkeypatch):
        client, server = client_and_server
        monkeypatch.setattr(server._api_key_config, "enable_api_key", True)
        response = client.post("/v1/completions", json={})
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert "Missing Authorization header" in response.json()["detail"]


class TestModelsEndpoint:
    def test_no_models_configured_is_503(self, client_and_server):
        """Unmocked: default CoordinatorConfig has no aigw model, so the real
        handler must answer 503 (covers the production default-config branch).
        """
        client, _ = client_and_server
        response = client.get("/v1/models")
        assert response.status_code == 503
        assert "AIGW model configuration is not available" in response.json()["detail"]

    def test_models_enriched_response(self, client_and_server, monkeypatch):
        client, server = client_and_server
        models = [{"id": "qwen", "object": "model", "p_instances_num": 1, "d_instances_num": 2}]
        monkeypatch.setattr(server, "_build_models_metadata", AsyncMock(return_value=models))
        response = client.get("/v1/models")
        assert response.status_code == 200
        body = response.json()
        assert body["object"] == "list"
        assert body["data"] == models


class TestMetaserverApp:
    def test_metaserver_forwards_to_dispatch(self, monkeypatch):
        server = _build_server()
        handler = AsyncMock(return_value={"ok": True})
        monkeypatch.setattr(inference_module, "handle_metaserver_request", handler)
        scheduler_sentinel = SimpleNamespace(name="scheduler-client")
        monkeypatch.setattr(server, "_get_scheduler_client", lambda: scheduler_sentinel)

        app = server.create_metaserver_app()
        with TestClient(app) as metaserver_client:
            response = metaserver_client.post("/v1/metaserver", json={"action": "health"})
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
        kwargs = handler.await_args.kwargs
        assert kwargs["scheduler"] is scheduler_sentinel
        assert kwargs["request_manager"] is server._request_manager
