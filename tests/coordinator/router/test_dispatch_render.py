# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

# Keep the same package initialization order as existing router tests.
from motor.coordinator.domain import InstanceReadiness  # noqa: F401
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.render.models import TokenizedRequest, TokenizerSource
from motor.coordinator.render.tokenization_service import TokenizationService
from motor.coordinator.router import dispatch
from motor.coordinator.router.stream_response import CommitAwareStreamingResponse, StreamCommitController
from motor.coordinator.router.upstream_error import UpstreamHTTPError


def _tokenized(token_ids, source=TokenizerSource.RENDER, **kwargs):
    return TokenizedRequest(prompt_token_ids=token_ids, tokenizer_source=source, **kwargs)


@pytest.fixture
def dispatch_request(monkeypatch):
    captured = {}

    class CapturingRouter:
        def __init__(self, req_info, config, **kwargs):
            captured["routed"] = req_info

        def set_render_client(self, client):
            captured["render_client"] = client

        async def handle_request(self):
            on_route = captured.get("on_route")
            if on_route is not None:
                on_route()
            router_error = captured.get("router_error")
            if router_error is not None:
                raise router_error
            return_response = captured.get("return_response")
            if return_response is not None:
                return return_response
            return JSONResponse({"ok": True}, status_code=captured.get("response_status", HTTPStatus.OK))

    async def select_router(_scheduler, req_info=None, config=None):
        captured["selected"] = req_info
        return CapturingRouter

    monkeypatch.setattr(dispatch, "select_router_class", select_router)

    def send(
        results,
        body=None,
        config=None,
        render_client=None,
        obfuscation_service=None,
        image_obfuscation_service=None,
        path="/v1/completions",
        expect_status=HTTPStatus.OK,
        hook=None,
        router_error=None,
        response_status=HTTPStatus.OK,
        on_route=None,
        return_response=None,
    ):
        config = config or CoordinatorConfig()
        sync_owner = TokenizationService(
            config.render_config,
            local_tokenizer=MagicMock(),
            obfuscation_service=obfuscation_service,
        )
        service = MagicMock()
        service.tokenize = AsyncMock(return_value=results)
        service.sync_sampling_params = MagicMock(wraps=sync_owner.sync_sampling_params)
        service.render_client = render_client
        app = FastAPI()
        app.state.tokenization_service = service
        app.state.token_obfuscation_service = obfuscation_service
        app.state.image_obfuscation_service = image_obfuscation_service
        app.state.agent_hint_lifecycle_hook = hook
        captured["router_error"] = router_error
        captured["response_status"] = response_status
        captured["on_route"] = on_route
        captured["return_response"] = return_response
        request_manager = RequestManager(config)

        @app.post(path)
        async def entry(request: Request):
            return await dispatch.handle_request(
                request, config, scheduler=AsyncMock(), request_manager=request_manager
            )

        response = TestClient(app).post(path, json=body or {"model": "model", "prompt": "hello"})
        captured["response"] = response
        assert response.status_code == expect_status
        captured["service"] = service
        return captured

    return send


@pytest.mark.parametrize("source", [TokenizerSource.RENDER, TokenizerSource.LOCAL])
def test_dispatch_populates_token_ids_before_router_selection(dispatch_request, source):
    result = _tokenized([10, 20, 30], source)
    captured = dispatch_request([result])

    req_info = captured["selected"]
    assert req_info.token_ids == [10, 20, 30]
    assert req_info.tokenized_requests == [result]
    assert "tokenized_requests" not in req_info.model_dump()
    assert captured["routed"].tokenized_requests[0].tokenizer_source == source


def test_dispatch_commits_lifecycle_hint_only_after_router_succeeds(dispatch_request):
    events = []

    def on_route():
        events.append("route")

    async def hook(agent_hint):
        events.append(("hook", agent_hint.session_hint.state))

    dispatch_request(
        [_tokenized([10])],
        body={"model": "model", "prompt": "hello", "agent_hint": {"session": {"state": "stop"}}},
        hook=hook,
        on_route=on_route,
    )

    assert events == ["route", ("hook", "stop")]


def test_dispatch_does_not_commit_lifecycle_hint_for_failed_router(dispatch_request):
    hook = AsyncMock()

    dispatch_request(
        [_tokenized([10])],
        body={"model": "model", "prompt": "hello", "agent_hint": {"session": {"state": "stop"}}},
        hook=hook,
        router_error=RuntimeError("routing failed"),
        expect_status=HTTPStatus.INTERNAL_SERVER_ERROR,
    )

    hook.assert_not_awaited()


def test_dispatch_does_not_commit_lifecycle_hint_for_error_response(dispatch_request):
    hook = AsyncMock()

    dispatch_request(
        [_tokenized([10])],
        body={"model": "model", "prompt": "hello", "agent_hint": {"session": {"state": "stop"}}},
        hook=hook,
        response_status=HTTPStatus.SERVICE_UNAVAILABLE,
        expect_status=HTTPStatus.SERVICE_UNAVAILABLE,
    )

    hook.assert_not_awaited()


def test_dispatch_commits_lifecycle_hint_after_streaming_response_commit(dispatch_request):
    events = []
    controller = StreamCommitController.requiring({"engine"})
    controller.begin_attempt(1)

    async def source():
        controller.mark_ready("engine", 1)
        events.append("first-chunk")
        yield b"data: first\n\n"

    async def hook(agent_hint):
        events.append(("hook", agent_hint.session_hint.state))

    response = CommitAwareStreamingResponse(source(), controller)
    dispatch_request(
        [_tokenized([10])],
        body={"model": "model", "prompt": "hello", "stream": True, "agent_hint": {"session": {"state": "stop"}}},
        hook=hook,
        return_response=response,
    )

    assert events == ["first-chunk", ("hook", "stop")]
    assert controller.committed is True
    assert response._committed_callback_ran is True


def test_dispatch_skips_lifecycle_hint_when_stream_fails_before_commit(dispatch_request):
    hook = AsyncMock()
    controller = StreamCommitController.requiring({"engine"})
    controller.begin_attempt(1)

    async def source():
        raise UpstreamHTTPError(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            body=b'{"error":{"message":"unavailable"}}',
            headers={"content-type": "application/json"},
            phase="stream",
        )
        yield b""  # pylint: disable=unreachable

    response = CommitAwareStreamingResponse(source(), controller)
    dispatch_request(
        [_tokenized([10])],
        body={"model": "model", "prompt": "hello", "stream": True, "agent_hint": {"session": {"state": "stop"}}},
        hook=hook,
        return_response=response,
        expect_status=HTTPStatus.SERVICE_UNAVAILABLE,
    )

    hook.assert_not_awaited()
    assert controller.committed is False
    assert response._committed_callback_ran is False


def test_dispatch_keeps_batch_and_uses_longest_prompt_for_scheduler(dispatch_request):
    results = [_tokenized([10]), _tokenized([20, 21, 22])]
    captured = dispatch_request(results, {"model": "model", "prompt": ["a", "longer"]})

    assert captured["routed"].token_ids == [20, 21, 22]
    assert captured["routed"].tokenized_requests == results


def test_dispatch_keeps_semantic_and_engine_token_views_separate(dispatch_request):
    obfuscation_service = MagicMock()
    result = _tokenized([10, 20], engine_prompt_token_ids=[110, 120])

    captured = dispatch_request([result], obfuscation_service=obfuscation_service)

    assert captured["routed"].token_ids == [10, 20]
    assert captured["routed"].engine_token_ids == [110, 120]
    assert captured["routed"]._token_obfuscation_service is obfuscation_service


def test_dispatch_allows_streaming_for_obfuscated_inference(dispatch_request):
    captured = dispatch_request(
        [_tokenized([10, 20])],
        {"model": "model", "prompt": "hello", "stream": True},
        obfuscation_service=MagicMock(),
    )

    assert captured["routed"].req_data["stream"] is True
    assert captured["routed"]._token_obfuscation_service is not None


@pytest.mark.parametrize("api", ["v1/responses", "v1/messages"])
def test_dispatch_rejects_render_less_api_for_obfuscated_inference(dispatch_request, api):
    """Routes without a Derender contract must never forward plaintext to a protected model."""
    captured = dispatch_request(
        [_tokenized([10, 20])],
        {"model": "model", "input": "hello"},
        obfuscation_service=MagicMock(),
        path="/" + api,
        expect_status=HTTPStatus.NOT_IMPLEMENTED,
    )

    assert api in captured["response"].json()["detail"]


@pytest.mark.parametrize("api", ["v1/responses", "v1/messages"])
def test_dispatch_rejects_render_less_api_for_image_only_obfuscation(dispatch_request, api):
    """Image-only obfuscation needs the same Derender contract guards as token obfuscation."""
    captured = dispatch_request(
        [_tokenized([10, 20])],
        {"model": "model", "input": "hello"},
        image_obfuscation_service=MagicMock(),
        path="/" + api,
        expect_status=HTTPStatus.NOT_IMPLEMENTED,
    )

    assert api in captured["response"].json()["detail"]


def test_dispatch_allows_streaming_for_image_only_obfuscation(dispatch_request):
    captured = dispatch_request(
        [_tokenized([10, 20])],
        {"model": "model", "prompt": "hello", "stream": True},
        image_obfuscation_service=MagicMock(),
    )

    assert captured["routed"].req_data["stream"] is True


def test_dispatch_allows_render_less_api_without_obfuscation(dispatch_request):
    """The Render-less guard only applies to obfuscated inference."""
    captured = dispatch_request(
        [_tokenized([10, 20], TokenizerSource.LOCAL)],
        {"model": "model", "input": "hello"},
        path="/v1/responses",
    )

    assert captured["routed"].token_ids == [10, 20]


def test_dispatch_continues_when_tokenization_is_unavailable(dispatch_request):
    captured = dispatch_request(None)

    assert captured["routed"].token_ids is None
    assert captured["routed"].tokenized_requests == []


def test_dispatch_applies_master_context_budget_after_render(dispatch_request):
    result = _tokenized([10, 20, 30], metadata={"sampling_params": {"max_tokens": 10}})
    config = CoordinatorConfig()
    config.context_budget_mode = "on"
    config.aigw_model = {"p_max_seqlen": 5, "d_max_seqlen": 6}
    captured = dispatch_request(
        [result],
        {"model": "model", "prompt": "hello", "max_tokens": 10},
        config,
    )

    assert captured["routed"].req_data["max_tokens"] == 2
    synced_request = captured["service"].sync_sampling_params.call_args.args[0]
    assert synced_request["max_tokens"] == 2
    assert result.metadata["sampling_params"]["max_tokens"] == 2


def test_dispatch_injects_render_client_only_into_unified_pd(dispatch_request):
    render_client = MagicMock()
    result = _tokenized([10, 20], metadata={"sampling_params": {"max_tokens": 8}})
    captured = dispatch_request(
        [result],
        {"model": "model", "prompt": "hello", "max_tokens": 8},
        render_client=render_client,
    )

    assert captured["render_client"] is render_client
