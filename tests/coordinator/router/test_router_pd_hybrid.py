# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from pytest import MonkeyPatch
from fastapi import FastAPI, HTTPException, status, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

import motor.common.utils.error as cancel_error

from motor.config.coordinator import (
    CoordinatorConfig,
    SchedulerType,
    ExceptionConfig,
    TracerConfig,
    PrecisionDetectionConfig,
)
from motor.config.tls_config import TLSConfig
from motor.coordinator.domain.instance_manager import InstanceManager
from motor.coordinator.router.strategies.pd_hybrid import PDHybridRouter
from motor.common.resources.instance import Endpoint, PDRole, Instance, InsStatus, ParallelConfig
from motor.common.resources.dispatch import DispatchPlan
from motor.common.resources.endpoint import Workload
from motor.coordinator.domain import InstanceReadiness
from motor.coordinator.scheduler.scheduler import Scheduler
from motor.coordinator.tracer.tracing import TracerManager
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.models.request import RequestInfo, ReqState

from motor.coordinator.render.models import DerenderedStreamChunk
from motor.coordinator.router.upstream_error import UpstreamHTTPError
import motor.coordinator.router.dispatch as router
from motor.common.logger import get_logger
from tests.coordinator.router.token_only_support import (
    make_render_client,
    make_render_request_info,
)

TracerManager()

logger = get_logger(__name__)

app = FastAPI()
_config = CoordinatorConfig()
_scheduler = Scheduler(instance_provider=InstanceManager(_config), config=_config)
_request_manager = RequestManager(_config)


@pytest.mark.asyncio
async def test_stream_fallback_reuses_render_replay_context(monkeypatch):
    config = CoordinatorConfig()
    req_info = RequestInfo(
        req_id="hybrid-render-replay",
        req_data={"model": "model", "prompt": "hello", "stream": True},
        req_len=5,
        api="v1/completions",
    )
    hybrid = PDHybridRouter(
        req_info,
        config,
        scheduler=MagicMock(),
        request_manager=RequestManager(config),
    )
    retry_plan = MagicMock()
    render_session = MagicMock()
    observed = {}

    async def _stream_attempt(*_args, **_kwargs):
        observed["retry_plan"] = hybrid._active_retry_plan
        observed["render_session"] = hybrid._streaming_render_session
        yield b"chunk"

    monkeypatch.setattr(hybrid, "do_encode", AsyncMock())
    monkeypatch.setattr(hybrid, "_stream_inference_attempt", _stream_attempt)
    monkeypatch.setattr(hybrid, "_report_cb", AsyncMock())

    chunks = [
        chunk
        async for chunk in hybrid.stream_fallback_from_existing_context(
            req_data=req_info.req_data,
            attempt_id=2,
            is_resume=True,
            retry_plan=retry_plan,
            render_session=render_session,
        )
    ]

    assert chunks == [b"chunk"]
    assert observed == {"retry_plan": retry_plan, "render_session": render_session}
    render_session.begin_attempt.assert_called_once_with()
    render_session.finish_attempt.assert_called_once_with(True)


@pytest.mark.asyncio
async def test_decode_colocation_is_last_hybrid_candidate_and_keeps_request_bare(monkeypatch):
    decode = Instance(
        job_name="decode",
        model_name="model",
        id=7,
        role=PDRole.ROLE_D.value,
        engine_type="vllm",
        dispatch_capabilities=[DispatchPlan.CONCURRENT_ENGINE_SYNC.value, DispatchPlan.DECODE_COLOCATION.value],
    )

    class _DecodeOnlyScheduler:
        async def get_unblocked_instances(self, role):
            return [decode.id] if role == PDRole.ROLE_D else []

        async def get_local_instances(self, role=None):
            return {decode.id: decode} if role in (None, PDRole.ROLE_D) else {}

    req_info = RequestInfo(
        req_id="decode-fallback",
        req_data={"model": "model", "prompt": "hello"},
        req_len=5,
        api="test",
    )
    config = CoordinatorConfig()
    hybrid = PDHybridRouter(
        req_info,
        config,
        scheduler=_DecodeOnlyScheduler(),
        request_manager=RequestManager(config),
    )
    req_info.trace_obj.span = MagicMock()

    forwarded = []

    async def capture_generate_post(self, req_data, *, manage_request_context=True):
        forwarded.append(req_data)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(PDHybridRouter, "_generate_post", capture_generate_post)

    assert await hybrid._resolve_candidate_roles() == (PDRole.ROLE_D,)
    response = await hybrid.handle_request()
    assert response.status_code == status.HTTP_200_OK
    assert forwarded == [{"model": "model", "prompt": "hello"}]
    assert "kv_transfer_params" not in forwarded[0]
    assert "metaserver" not in forwarded[0]
    assert "do_remote_prefill" not in forwarded[0]
    assert req_info.trace_obj.meta_error_message == (
        "No union or prefill instances available, degraded to decode co-location"
    )
    assert req_info.trace_obj.route_degradation == "decode_co_location"
    req_info.trace_obj.span.set_attribute.assert_any_call("routing.degradation", "decode_co_location")


@pytest.mark.asyncio
async def test_decode_colocation_filters_allocation_without_pinning_first_candidate():
    """A mixed Decode pool must keep scheduling among all eligible instances."""
    eligible = Instance(
        job_name="vllm-decode",
        model_name="model",
        id=7,
        role=PDRole.ROLE_D.value,
        engine_type="vllm",
        dispatch_capabilities=[DispatchPlan.DECODE_COLOCATION.value],
    )
    ineligible = Instance(
        job_name="sglang-decode",
        model_name="model",
        id=3,
        role=PDRole.ROLE_D.value,
        engine_type="sglang",
        dispatch_capabilities=[DispatchPlan.CONCURRENT_ENGINE_SYNC.value],
    )

    class _MixedDecodeScheduler:
        def __init__(self):
            self.selection = None

        async def get_unblocked_instances(self, role):
            return [ineligible.id, eligible.id] if role == PDRole.ROLE_D else []

        async def get_local_instances(self, role=None):
            return {ineligible.id: ineligible, eligible.id: eligible} if role == PDRole.ROLE_D else {}

        async def select_and_allocate(self, role, req_info, **kwargs):
            self.selection = (role, kwargs)
            return None

    scheduler = _MixedDecodeScheduler()
    req_info = RequestInfo(req_id="mixed-decode", req_data={"prompt": "hi"}, req_len=2, api="test")
    config = CoordinatorConfig()
    config.exception_config.max_retry = 1
    hybrid = PDHybridRouter(req_info, config, scheduler=scheduler, request_manager=RequestManager(config))

    with pytest.raises(HTTPException) as exc_info:
        await hybrid.prepare_resource(PDRole.ROLE_D)

    assert exc_info.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert scheduler.selection == (
        PDRole.ROLE_D,
        {
            "target_instance_id": None,
            "required_engine_type": "vllm",
            "required_dispatch_capability": DispatchPlan.DECODE_COLOCATION.value,
        },
    )


@pytest.mark.asyncio
async def test_decode_colocation_does_not_bypass_disabled_fallback_in_hybrid_deploy():
    decode = Instance(
        job_name="decode",
        model_name="model",
        id=7,
        role=PDRole.ROLE_D.value,
        engine_type="vllm",
        dispatch_capabilities=[DispatchPlan.DECODE_COLOCATION.value],
    )

    class _DecodeOnlyScheduler:
        async def get_unblocked_instances(self, role):
            return [decode.id] if role == PDRole.ROLE_D else []

        async def get_local_instances(self, role=None):
            return {decode.id: decode} if role == PDRole.ROLE_D else {}

    config = CoordinatorConfig()
    config.deploy_config.hybrid_instances_num = 1
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
    hybrid = PDHybridRouter(
        RequestInfo(req_id="fallback-off", req_data={"prompt": "hi"}, req_len=2, api="test"),
        config,
        scheduler=_DecodeOnlyScheduler(),
        request_manager=RequestManager(config),
    )

    assert await hybrid._resolve_candidate_roles() == ()


@app.post("/v1/chat/completions")
async def handle_completions(request: Request):
    return await router.handle_request(request, _config, scheduler=_scheduler, request_manager=_request_manager)


@pytest.fixture(name="forward_stream_patch")
def patch_forward_stream_request(monkeypatch):
    """Mock forward_stream_request 并自动设置和清理"""

    async def mock_impl(self, api, req_data: dict, client, timeout, *, on_response_ready=None):
        if on_response_ready is not None:
            on_response_ready()
        responses = [
            b'{"choices": [{"text": "chunk 1"}]}',
            b'{"choices": [{"text": "chunk 2"}]}',
            b'{"choices": [{"text": "chunk 3"}]}',
        ]
        for chunk in responses:
            yield chunk
        trace_obj = getattr(self.req_info, "trace_obj", None)
        if trace_obj is not None:
            trace_obj.set_count_token(1)

    # Patch the forward_stream_request function to return an async generator directly
    monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_impl)
    yield mock_impl


class TestRouterPDHybrid:
    @pytest.fixture
    def client(self):
        return TestClient(app)

    @classmethod
    def create_mock_instance(cls, instance_id, role):
        """Create a proper mock Instance object"""
        mock_instance = Instance(
            job_name=f"test-job-{instance_id}",
            model_name=f"test-model-{instance_id}",
            engine_type="vllm",
            id=instance_id,
            role=role,
            status=InsStatus.ACTIVE,
            parallel_config=ParallelConfig(dp_size=1, tp_size=1),
            endpoints={},
        )
        return mock_instance

    @staticmethod
    def _render_router(req_info, render_client):
        config = CoordinatorConfig()
        result = PDHybridRouter(
            req_info,
            config,
            scheduler=Scheduler(instance_provider=InstanceManager(config), config=config),
            request_manager=RequestManager(config),
        )
        result.set_render_client(render_client)
        return result

    @pytest.fixture
    def setup_pd_hybrid(self, monkeypatch: MonkeyPatch):
        # Create proper instance for PD hybrid flow
        mock_instance = self.create_mock_instance(0, PDRole.ROLE_U)
        mock_endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
        mock_instance.endpoints = {"127.0.0.1": {0: mock_endpoint}}

        # Mock functions (Scheduler uses get_required_instances_status for readiness)
        def mock_get_required_instances_status(self):
            return InstanceReadiness.REQUIRED_MET

        def mock_has_required_instances(self):
            return True

        async def mock_get_available_instance_roles(self):
            return {PDRole.ROLE_U}

        async def mock_select_and_allocate(self, role, req_info, **_kwargs):
            if role == PDRole.ROLE_U:
                return mock_instance, mock_endpoint, Workload()
            return None

        async def mock_update_workload(self, params):
            return True

        async def mock_get_unblocked_instances(self, role):
            return [mock_instance.id] if role == PDRole.ROLE_U else []

        monkeypatch.setattr(InstanceManager, "get_required_instances_status", mock_get_required_instances_status)
        monkeypatch.setattr(InstanceManager, "has_required_instances", mock_has_required_instances)
        monkeypatch.setattr(Scheduler, "get_available_instance_roles", mock_get_available_instance_roles)
        monkeypatch.setattr(Scheduler, "get_unblocked_instances", mock_get_unblocked_instances, raising=False)
        monkeypatch.setattr(Scheduler, "select_and_allocate", mock_select_and_allocate, raising=False)
        monkeypatch.setattr(Scheduler, "update_workload", mock_update_workload, raising=False)

        mock_scheduler_config = MagicMock()
        mock_scheduler_config.prefill_scheduler_type = SchedulerType.LOAD_BALANCE
        mock_scheduler_config.decode_scheduler_type = SchedulerType.LOAD_BALANCE
        mock_exception_config = ExceptionConfig(max_retry=5, retry_delay=0.0001)
        mock_api_config = MagicMock()
        mock_api_config.coordinator_api_host = "127.0.0.1"
        mock_api_config.coordinator_api_mgmt_port = 1025

        mock_config = MagicMock()
        mock_config.scheduler_config = mock_scheduler_config
        mock_config.exception_config = mock_exception_config
        mock_config.api_config = mock_api_config

        monkeypatch.setattr(CoordinatorConfig, "__new__", lambda cls: mock_config)

    @pytest.mark.asyncio
    async def test_pd_hybrid_request_forwarding(self, monkeypatch: MonkeyPatch, setup_pd_hybrid, forward_stream_patch):
        """Test PD hybrid request forwarding functionality"""
        # Create a mock scope for the request
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/chat/completions",
            "headers": [],
        }

        # Create a request body
        request_body = {"model": "test-model", "messages": [{"role": "user", "content": "Hello"}], "stream": True}

        # Create a mock request object
        request = Request(scope)
        request._body = json.dumps(request_body).encode()

        request_body = await request.body()
        req_len = len(request_body)
        request_json = await request.json()

        # Create a RequestInfo
        req_info = RequestInfo(
            req_id="test-id", req_data=request_json.copy(), req_len=req_len, api="v1/chat/completions"
        )

        # Test the PD hybrid forwarding function
        hybrid_router = PDHybridRouter(
            req_info,
            CoordinatorConfig(),
            scheduler=Scheduler(instance_provider=InstanceManager(CoordinatorConfig()), config=CoordinatorConfig()),
            request_manager=RequestManager(_config),
        )
        chunks = []

        response = await hybrid_router.handle_request()
        async for chunk in response.body_iterator:
            chunks.append(chunk)

        # Verify we got response chunks
        assert len(chunks) > 0
        # Verify request state was updated
        assert req_info.state == ReqState.DECODE_END

    @pytest.mark.asyncio
    async def test_pd_hybrid_request_failure(self, monkeypatch: MonkeyPatch, setup_pd_hybrid):
        """Test handling of PD hybrid request failure"""
        # Create a mock scope for the request
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/chat/completions",
            "headers": [],
        }

        # Create a request body
        request_body = {"model": "test-model", "messages": [{"role": "user", "content": "Hello"}], "stream": True}

        # Create a mock request object
        request = Request(scope)
        request._body = json.dumps(request_body).encode()
        request_body = await request.body()
        req_len = len(request_body)
        request_json = await request.json()

        # Create a RequestInfo
        req_info = RequestInfo(
            req_id="test-id", req_data=request_json.copy(), req_len=req_len, api="v1/chat/completions"
        )

        error_message = "PD hybrid request failed"

        # Mock the stream request function to fail in PDHybridRouter
        async def failing_forward_stream_request(self, api, req_data, client, timeout, *, on_response_ready=None):
            raise RuntimeError(error_message)
            # Required so this mock remains an async generator for ``async for``.
            yield b""  # pylint: disable=unreachable

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", failing_forward_stream_request)

        # Test the PD hybrid forwarding function with failure
        hybrid_router = PDHybridRouter(
            req_info,
            CoordinatorConfig(),
            scheduler=Scheduler(instance_provider=InstanceManager(CoordinatorConfig()), config=CoordinatorConfig()),
            request_manager=RequestManager(_config),
        )
        # Create an async generator and consume it
        stream_resp = await hybrid_router.handle_request()
        chunks = []
        async for chunk in stream_resp.body_iterator:
            chunks.append(chunk)
        chunk_str = "".join(chunks)

        assert error_message in chunk_str

    @pytest.mark.asyncio
    async def test_successful_request_with_pd_hybrid(
        self, client, monkeypatch: MonkeyPatch, setup_pd_hybrid, forward_stream_patch
    ):
        """
        Expected behavior:
        1) Check request status is DecodeEnd
        2) Return normal response
        """

        response = client.post(
            "/v1/chat/completions",
            json={"model": "test-model", "messages": [{"role": "user", "content": "Hello"}], "stream": True},
        )

        # Should get a 200 success status
        assert response.status_code == status.HTTP_200_OK
        # Should be a streaming response
        assert "text/event-stream" in response.headers.get("content-type")

    def test_streaming_engine_400_is_forwarded_before_http_200(
        self,
        client,
        monkeypatch: MonkeyPatch,
        setup_pd_hybrid,
    ):
        attempts = 0
        error_body = b'{"error":{"message":"maximum context length is 4096 tokens","code":400}}'

        async def failing_forward_stream_request(
            self,
            api,
            req_data,
            client,
            timeout,
            *,
            on_response_ready=None,
        ):
            nonlocal attempts
            attempts += 1
            raise UpstreamHTTPError(
                status_code=400,
                body=error_body,
                headers={"content-type": "application/json"},
                phase="stream",
            )
            yield b""  # pylint: disable=unreachable

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", failing_forward_stream_request)

        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": True,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.content == error_body
        assert attempts == 1

    @pytest.mark.asyncio
    async def test_pd_hybrid_nonstream_adapts_text_completion_for_chat_entry(
        self, monkeypatch: MonkeyPatch, setup_pd_hybrid
    ):
        """Engine may return Completion JSON while client called /v1/chat/completions."""
        body = {
            "object": "text_completion",
            "id": "cmpl-adapt-test",
            "choices": [{"index": 0, "text": "hello", "finish_reason": "stop"}],
        }

        async def mock_forward(self, api, req_data, client, timeout):
            resp = MagicMock()
            resp.json = MagicMock(return_value=body)
            return resp

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)

        req_info = RequestInfo(
            req_id="rid-p1-hybrid",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
            req_len=99,
            api="v1/chat/completions",
            entry_api="v1/chat/completions",
        )
        hybrid_router = PDHybridRouter(
            req_info,
            CoordinatorConfig(),
            scheduler=Scheduler(
                instance_provider=InstanceManager(CoordinatorConfig()),
                config=CoordinatorConfig(),
            ),
            request_manager=RequestManager(_config),
        )
        response = await hybrid_router.handle_request()
        assert response.status_code == status.HTTP_200_OK
        payload = json.loads(response.body.decode())
        assert payload["object"] == "chat.completion"
        assert payload["choices"][0]["message"]["content"] == "hello"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("api", ["v1/chat/completions", "v1/messages"])
    async def test_pd_hybrid_render_uses_native_decode(
        self,
        monkeypatch: MonkeyPatch,
        setup_pd_hybrid,
        api,
    ):
        requests = []

        async def mock_forward(self, api, req_data, client, timeout):
            del self, client, timeout
            requests.append((api, req_data))
            response = MagicMock()
            response.json.return_value = {
                "id": "engine-id",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "native"}}],
            }
            return response

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        req_data = {
            "model": "test-model",
            "messages": [{"role": "user", "content": "Hi"}],
            "stream": False,
            "max_tokens": 8,
        }
        req_info = make_render_request_info("rid-native-hybrid", req_data, api, [10, 20], req_len=99)
        render_client = AsyncMock()
        router = self._render_router(req_info, render_client)
        # setup_pd_hybrid replaces CoordinatorConfig with a MagicMock; pin the three
        # mode flags so this test exercises the production default.
        router.config.render_config.enable_token_only_decode = False
        router.config.token_obfuscation_config.enable = False
        router.config.token_obfuscation_config.image_config.enable = False
        response = await router.handle_request()
        payload = json.loads(response.body.decode())

        assert requests[0][0] == api
        assert requests[0][1]["kv_transfer_params"]["prompt_token_ids"] == [10, 20]
        render_client.derender.assert_not_awaited()
        assert payload["choices"][0]["message"]["content"] == "native"

    @pytest.mark.asyncio
    async def test_pd_hybrid_protected_token_only_rejects_native_fallback(
        self,
        monkeypatch: MonkeyPatch,
        setup_pd_hybrid,
    ):
        requests = []

        async def mock_forward(self, api, req_data, client, timeout):
            del self, client, timeout
            requests.append(api)
            if api == "inference/v1/generate":
                raise UpstreamHTTPError(404, b"unsupported", {}, "non-stream")
            response = MagicMock()
            response.json.return_value = {"choices": [{"index": 0, "text": "native"}]}
            return response

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        req_data = {"model": "test-model", "prompt": "secret", "stream": False, "max_tokens": 8}
        req_info = make_render_request_info("rid-protected-hybrid", req_data, "v1/completions", [10, 20], req_len=99)
        router = self._render_router(req_info, make_render_client())
        router.config.render_config.enable_token_only_decode = True
        router.config.token_obfuscation_config.enable = True
        router.config.token_obfuscation_config.image_config.enable = False

        with pytest.raises(UpstreamHTTPError) as exc_info:
            await router.handle_request()

        assert exc_info.value.status_code == 404
        assert requests == ["inference/v1/generate"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_fallback", [False, True], ids=["direct", "pd-fallback"])
    async def test_pd_hybrid_stream_completion_batch_uses_native_union(
        self,
        monkeypatch: MonkeyPatch,
        setup_pd_hybrid,
        use_fallback,
    ):
        requests = []

        async def mock_forward_stream(self, api, req_data, client, timeout, *, on_response_ready=None):
            del self, client, timeout
            requests.append((api, req_data))
            if on_response_ready is not None:
                on_response_ready()
            yield b'data: {"choices":[{"index":0,"text":"native","finish_reason":"stop"}]}\n\n'
            yield b"data: [DONE]\n\n"

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward_stream)
        req_data = {
            "model": "test-model",
            "prompt": ["first", "second"],
            "stream": True,
            "max_tokens": 8,
        }
        req_info = make_render_request_info(
            "rid-stream-native-hybrid",
            req_data,
            "v1/completions",
            [[10], [20]],
            req_len=99,
        )
        render_client = AsyncMock()
        router = self._render_router(req_info, render_client)
        # setup_pd_hybrid replaces CoordinatorConfig with a MagicMock; pin the
        # mode flags so this test exercises the production default.
        router.config.render_config.enable_token_only_decode = False
        router.config.token_obfuscation_config.enable = False
        router.config.token_obfuscation_config.image_config.enable = False
        if use_fallback:
            _ = [
                chunk
                async for chunk in router.stream_fallback_from_existing_context(
                    req_data=req_data,
                    attempt_id=2,
                )
            ]
        else:
            response = await router.handle_request()
            _ = [chunk async for chunk in response.body_iterator]

        assert [api for api, _ in requests] == ["v1/completions"] * 2
        assert [body["prompt"] for _, body in requests] == [[10], [20]]
        render_client.derender_stream_chunk.assert_not_awaited()
        assert req_info.prompt_token_ids == []

    @pytest.mark.asyncio
    async def test_pd_hybrid_fallback_to_prefill_when_hybrid_pool_empty(self, monkeypatch: MonkeyPatch, caplog):
        """PD degradation: pre-check empty U pool, schedule ROLE_P directly without U attempt."""
        mock_instance = self.create_mock_instance(0, PDRole.ROLE_P)
        mock_endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
        mock_instance.endpoints = {"127.0.0.1": {0: mock_endpoint}}
        called_roles = []

        async def mock_get_available_instance_roles(self):
            return {PDRole.ROLE_P}

        async def mock_select_and_allocate(self, role, req_info, **_kwargs):
            called_roles.append(role)
            if role == PDRole.ROLE_P:
                return mock_instance, mock_endpoint, Workload()
            return None

        async def mock_update_workload(self, params):
            return True

        async def mock_get_unblocked_instances(self, role):
            return [mock_instance.id] if role == PDRole.ROLE_P else []

        async def mock_forward(self, api, req_data, client, timeout):
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                }
            )
            return resp

        monkeypatch.setattr(Scheduler, "get_available_instance_roles", mock_get_available_instance_roles)
        monkeypatch.setattr(Scheduler, "get_unblocked_instances", mock_get_unblocked_instances, raising=False)
        monkeypatch.setattr(Scheduler, "select_and_allocate", mock_select_and_allocate, raising=False)
        monkeypatch.setattr(Scheduler, "update_workload", mock_update_workload, raising=False)
        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)

        req_info = RequestInfo(
            req_id="rid-fallback-p",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
            req_len=99,
            api="v1/chat/completions",
            entry_api="v1/chat/completions",
        )

        hybrid_router = PDHybridRouter(
            req_info,
            CoordinatorConfig(),
            scheduler=Scheduler(
                instance_provider=InstanceManager(CoordinatorConfig()),
                config=CoordinatorConfig(),
            ),
            request_manager=RequestManager(_config),
        )

        with caplog.at_level("WARNING"):
            response = await hybrid_router.handle_request()
        payload = json.loads(response.body.decode())

        assert response.status_code == status.HTTP_200_OK
        assert payload["choices"][0]["message"]["content"] == "ok"
        assert called_roles == [PDRole.ROLE_P]
        assert "Hybrid scheduling with role" not in caplog.text

    @pytest.mark.asyncio
    async def test_pd_hybrid_schedules_union_when_hybrid_pool_available(self, monkeypatch: MonkeyPatch):
        """True hybrid: pre-check finds U pool, schedule ROLE_U only."""
        mock_instance = self.create_mock_instance(0, PDRole.ROLE_U)
        mock_endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
        mock_instance.endpoints = {"127.0.0.1": {0: mock_endpoint}}
        called_roles = []

        async def mock_get_available_instance_roles(self):
            return {PDRole.ROLE_U}

        async def mock_select_and_allocate(self, role, req_info, **_kwargs):
            called_roles.append(role)
            if role == PDRole.ROLE_U:
                return mock_instance, mock_endpoint, Workload()
            return None

        async def mock_update_workload(self, params):
            return True

        async def mock_get_unblocked_instances(self, role):
            return [mock_instance.id] if role == PDRole.ROLE_U else []

        async def mock_forward(self, api, req_data, client, timeout):
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "union-ok"}}],
                }
            )
            return resp

        monkeypatch.setattr(Scheduler, "get_available_instance_roles", mock_get_available_instance_roles)
        monkeypatch.setattr(Scheduler, "get_unblocked_instances", mock_get_unblocked_instances, raising=False)
        monkeypatch.setattr(Scheduler, "select_and_allocate", mock_select_and_allocate, raising=False)
        monkeypatch.setattr(Scheduler, "update_workload", mock_update_workload, raising=False)
        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)

        req_info = RequestInfo(
            req_id="rid-union-only",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
            req_len=99,
            api="v1/chat/completions",
            entry_api="v1/chat/completions",
        )

        hybrid_router = PDHybridRouter(
            req_info,
            CoordinatorConfig(),
            scheduler=Scheduler(
                instance_provider=InstanceManager(CoordinatorConfig()),
                config=CoordinatorConfig(),
            ),
            request_manager=RequestManager(_config),
        )

        response = await hybrid_router.handle_request()
        payload = json.loads(response.body.decode())

        assert response.status_code == status.HTTP_200_OK
        assert payload["choices"][0]["message"]["content"] == "union-ok"
        assert called_roles == [PDRole.ROLE_U]


def _make_tracer_coordinator_config(monkeypatch: MonkeyPatch) -> MagicMock:
    mock_scheduler_config = MagicMock()
    mock_scheduler_config.prefill_scheduler_type = SchedulerType.LOAD_BALANCE
    mock_scheduler_config.decode_scheduler_type = SchedulerType.LOAD_BALANCE
    mock_exception_config = ExceptionConfig(max_retry=5, retry_delay=0.0001, transport_max_retry=1)
    mock_api_config = MagicMock()
    mock_api_config.coordinator_api_host = "127.0.0.1"
    mock_api_config.coordinator_api_mgmt_port = 1025
    mock_config = MagicMock()
    mock_config.scheduler_config = mock_scheduler_config
    mock_config.exception_config = mock_exception_config
    mock_config.api_config = mock_api_config
    mock_config.tracer_config = TracerConfig()
    mock_config.infer_tls_config = None
    monkeypatch.setattr(CoordinatorConfig, "__new__", lambda cls: mock_config)
    return mock_config


def _make_hybrid_router(req_info: RequestInfo, monkeypatch: MonkeyPatch) -> PDHybridRouter:
    config = _make_tracer_coordinator_config(monkeypatch)
    return PDHybridRouter(
        req_info,
        config,
        scheduler=Scheduler(instance_provider=InstanceManager(config), config=config),
        request_manager=RequestManager(config),
    )


@contextmanager
def _record_span_names():
    span_names: list[str] = []

    @contextmanager
    def _recording_start_as_current_span(name, context=None):
        span_names.append(name)
        mock_span = MagicMock()
        mock_span.__enter__ = MagicMock(return_value=mock_span)
        mock_span.__exit__ = MagicMock(return_value=False)
        yield mock_span

    with patch.object(
        TracerManager().tracer,
        "start_as_current_span",
        side_effect=_recording_start_as_current_span,
    ):
        yield span_names


class TestPDHybridTracer:
    @pytest.fixture
    def setup_role_u_hybrid(self, monkeypatch: MonkeyPatch):
        mock_instance = TestRouterPDHybrid.create_mock_instance(0, PDRole.ROLE_U)
        mock_endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
        mock_instance.endpoints = {"127.0.0.1": {0: mock_endpoint}}

        async def mock_get_available_instance_roles(self):
            return {PDRole.ROLE_U}

        async def mock_select_and_allocate(self, role, req_info, **_kwargs):
            if role == PDRole.ROLE_U:
                return mock_instance, mock_endpoint, Workload()
            return None

        async def mock_update_workload(self, params):
            return True

        async def mock_get_unblocked_instances(self, role):
            return [mock_instance.id] if role == PDRole.ROLE_U else []

        monkeypatch.setattr(Scheduler, "get_available_instance_roles", mock_get_available_instance_roles)
        monkeypatch.setattr(Scheduler, "get_unblocked_instances", mock_get_unblocked_instances, raising=False)
        monkeypatch.setattr(Scheduler, "select_and_allocate", mock_select_and_allocate, raising=False)
        monkeypatch.setattr(Scheduler, "update_workload", mock_update_workload, raising=False)

    @pytest.mark.asyncio
    async def test_stream_creates_inference_span(
        self, monkeypatch: MonkeyPatch, setup_role_u_hybrid, forward_stream_patch
    ):
        req_info = RequestInfo(
            req_id="tracer-stream-1",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": True,
            },
            req_len=99,
            api="v1/chat/completions",
        )
        hybrid_router = _make_hybrid_router(req_info, monkeypatch)

        with _record_span_names() as span_names:
            response = await hybrid_router.handle_request()
            async for _ in response.body_iterator:
                pass

        assert "PDHybrid_Stream" in span_names
        assert "PDHybrid_Inference" in span_names
        assert span_names.index("PDHybrid_Stream") < span_names.index("PDHybrid_Inference")
        assert req_info.trace_obj.meta_span is not None
        req_info.trace_obj.meta_span.set_attribute.assert_any_call("requestId", "tracer-stream-1")

    @pytest.mark.asyncio
    async def test_stream_emits_scheduling_trace_events(
        self, monkeypatch: MonkeyPatch, setup_role_u_hybrid, forward_stream_patch
    ):
        req_info = RequestInfo(
            req_id="tracer-stream-2",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": True,
            },
            req_len=99,
            api="v1/chat/completions",
        )
        hybrid_router = _make_hybrid_router(req_info, monkeypatch)
        trace_obj = req_info.trace_obj
        event_names: list[str] = []
        original_add_event = trace_obj.add_trace_event

        def _capture_event(name, attributes=None, timestamp=None, is_meta=False):
            event_names.append(name)
            return original_add_event(name, attributes, timestamp, is_meta)

        monkeypatch.setattr(trace_obj, "add_trace_event", _capture_event)

        response = await hybrid_router.handle_request()
        async for _ in response.body_iterator:
            pass

        assert "Begin Scheduled Resource" in event_names
        assert "Scheduled Resource ok" in event_names

    @pytest.mark.asyncio
    async def test_stream_sets_ttft_on_success(self, monkeypatch: MonkeyPatch, setup_role_u_hybrid):
        async def mock_impl(self, api, req_data: dict, client, timeout, *, on_response_ready=None):
            if on_response_ready is not None:
                on_response_ready()
            trace_obj = self.req_info.trace_obj
            trace_obj.set_time_first_token()
            yield b'{"choices": [{"text": "chunk 1"}]}'
            trace_obj.set_count_token(1)

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_impl)

        req_info = RequestInfo(
            req_id="tracer-stream-3",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": True,
            },
            req_len=99,
            api="v1/chat/completions",
        )
        hybrid_router = _make_hybrid_router(req_info, monkeypatch)
        attribute_calls: list[tuple[str, str]] = []
        original_set_attr = req_info.trace_obj.set_trace_attribute

        def _capture_set_attr(key, value, is_meta=False):
            if not is_meta:
                attribute_calls.append((key, str(value)))
            return original_set_attr(key, value, is_meta)

        monkeypatch.setattr(req_info.trace_obj, "set_trace_attribute", _capture_set_attr)

        response = await hybrid_router.handle_request()
        async for _ in response.body_iterator:
            pass

        attribute_keys = [key for key, _ in attribute_calls]
        assert "TTFT(ms)" in attribute_keys
        assert "TPOT(ms)" in attribute_keys
        assert "TTOT(ms)" not in attribute_keys
        assert "TOKEN_COUNT" in attribute_keys

    @pytest.mark.asyncio
    async def test_nonstream_creates_inference_span(self, monkeypatch: MonkeyPatch, setup_role_u_hybrid):
        async def mock_forward(self, api, req_data, client, timeout):
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                }
            )
            return resp

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)

        req_info = RequestInfo(
            req_id="tracer-post-1",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
            req_len=99,
            api="v1/chat/completions",
        )
        hybrid_router = _make_hybrid_router(req_info, monkeypatch)

        with _record_span_names() as span_names:
            await hybrid_router.handle_request()

        assert "PDHybrid" in span_names
        assert "PDHybrid_Inference" in span_names
        assert span_names.index("PDHybrid") < span_names.index("PDHybrid_Inference")

    @pytest.mark.asyncio
    async def test_role_fallback_scheduling_events(self, monkeypatch: MonkeyPatch):
        mock_instance = TestRouterPDHybrid.create_mock_instance(0, PDRole.ROLE_P)
        mock_endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
        mock_instance.endpoints = {"127.0.0.1": {0: mock_endpoint}}

        async def mock_get_available_instance_roles(self):
            return {PDRole.ROLE_P}

        async def mock_select_and_allocate(self, role, req_info, **_kwargs):
            if role == PDRole.ROLE_P:
                return mock_instance, mock_endpoint, Workload()
            return None

        async def mock_update_workload(self, params):
            return True

        async def mock_get_unblocked_instances(self, role):
            return [mock_instance.id] if role == PDRole.ROLE_P else []

        async def mock_forward(self, api, req_data, client, timeout):
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                }
            )
            return resp

        monkeypatch.setattr(Scheduler, "get_available_instance_roles", mock_get_available_instance_roles)
        monkeypatch.setattr(Scheduler, "get_unblocked_instances", mock_get_unblocked_instances, raising=False)
        monkeypatch.setattr(Scheduler, "select_and_allocate", mock_select_and_allocate, raising=False)
        monkeypatch.setattr(Scheduler, "update_workload", mock_update_workload, raising=False)
        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)

        req_info = RequestInfo(
            req_id="tracer-fallback-1",
            req_data={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
            req_len=99,
            api="v1/chat/completions",
        )
        hybrid_router = _make_hybrid_router(req_info, monkeypatch)
        trace_obj = req_info.trace_obj
        event_names: list[str] = []
        original_add_event = trace_obj.add_trace_event

        def _capture_event(name, attributes=None, timestamp=None, is_meta=False):
            event_names.append(name)
            return original_add_event(name, attributes, timestamp, is_meta)

        monkeypatch.setattr(trace_obj, "add_trace_event", _capture_event)

        await hybrid_router.handle_request()

        assert event_names.count("Begin Scheduled Resource") == 1
        assert event_names.count("Scheduled Resource ok") == 1


class _RaisesOnStreamPull:
    """Minimal async iterable that raises on the first ``async for`` pull."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        raise self._error


def _make_cancel_test_config(
    monkeypatch: MonkeyPatch,
    *,
    transport_max_retry: int = 2,
    reschedule_enabled: bool = True,
) -> MagicMock:
    mock_scheduler_config = MagicMock()
    mock_scheduler_config.prefill_scheduler_type = SchedulerType.LOAD_BALANCE
    mock_scheduler_config.decode_scheduler_type = SchedulerType.LOAD_BALANCE
    mock_exception_config = ExceptionConfig(
        max_retry=5,
        retry_delay=0.0001,
        transport_max_retry=transport_max_retry,
    )
    mock_exception_config.reschedule_enabled = reschedule_enabled
    mock_api_config = MagicMock()
    mock_api_config.coordinator_api_host = "127.0.0.1"
    mock_api_config.coordinator_api_mgmt_port = 1025
    mock_config = MagicMock()
    mock_config.scheduler_config = mock_scheduler_config
    mock_config.exception_config = mock_exception_config
    mock_config.api_config = mock_api_config
    mock_config.tracer_config = TracerConfig()
    mock_config.infer_tls_config = None
    mock_config.precision_detection_config = PrecisionDetectionConfig()
    monkeypatch.setattr(CoordinatorConfig, "__new__", lambda cls: mock_config)
    return mock_config


class _RecordingSamplingManager:
    def __init__(self, *, claimed: bool = True) -> None:
        self.claimed = claimed
        self.claim_calls = []
        self.samples = []

    async def claim_sample(self, d_instance_id, now):
        self.claim_calls.append((d_instance_id, now))
        return self.claimed

    def enqueue_sample(self, sample):
        self.samples.append(sample)


class TestPDHybridCancelReschedule:
    """PD hybrid alignment with unified PD: cancel-reason aware retry and abort."""

    @pytest.fixture(name="hybrid_pool")
    def _hybrid_pool(self, monkeypatch: MonkeyPatch):
        mock_instance = TestRouterPDHybrid.create_mock_instance(0, PDRole.ROLE_U)
        mock_endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8000")
        mock_instance.endpoints = {"127.0.0.1": {0: mock_endpoint}}

        async def mock_get_available_instance_roles(self):
            return {PDRole.ROLE_U}

        async def mock_select_and_allocate(self, role, req_info, **_kwargs):
            if role == PDRole.ROLE_U:
                return mock_instance, mock_endpoint, Workload()
            return None

        async def mock_update_workload(self, params):
            return True

        async def mock_get_unblocked_instances(self, role):
            return [mock_instance.id] if role == PDRole.ROLE_U else []

        monkeypatch.setattr(Scheduler, "get_available_instance_roles", mock_get_available_instance_roles)
        monkeypatch.setattr(Scheduler, "get_unblocked_instances", mock_get_unblocked_instances, raising=False)
        monkeypatch.setattr(Scheduler, "select_and_allocate", mock_select_and_allocate, raising=False)
        monkeypatch.setattr(Scheduler, "update_workload", mock_update_workload, raising=False)

    @staticmethod
    def _build_router(
        config,
        req_data: dict,
        api: str = "v1/completions",
        sampling_manager=None,
    ) -> PDHybridRouter:
        req_info = RequestInfo(
            req_id="cancel-resched-id",
            req_data=req_data.copy(),
            req_len=99,
            api=api,
            entry_api=api,
        )
        return PDHybridRouter(
            req_info,
            config,
            scheduler=Scheduler(instance_provider=InstanceManager(config), config=config),
            request_manager=RequestManager(config),
            sampling_manager=sampling_manager,
        )

    @staticmethod
    async def _consume_stream(response) -> str:
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        return "".join(chunks)

    @staticmethod
    def _asgi_scope() -> dict:
        return {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/completions",
            "raw_path": b"/v1/completions",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("127.0.0.1", 8000),
        }

    @pytest.mark.asyncio
    async def test_stream_node_fault_reschedules_with_token_replay(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """Node-fault cancel mid-stream: reschedule and continue from cached token ids."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=2, reschedule_enabled=True)
        calls: list[tuple[str, dict]] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append((api, req_data.copy()))
            if len(calls) == 1:
                if on_response_ready is not None:
                    on_response_ready()
                self.first_chunk_sent = True
                yield (
                    b'data: {"choices": [{"index": 0, "text": "A", "prompt_token_ids": [1, 2], "token_ids": [10]}]}\n\n'
                )
                raise asyncio.CancelledError(f"{cancel_error.NODE_FAULT}: http://127.0.0.1:8000")
            if on_response_ready is not None:
                on_response_ready()
            yield b'data: {"choices": [{"index": 0, "text": "B", "token_ids": [11], "finish_reason": "stop"}]}\n\n'

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        body = await self._consume_stream(response)

        assert len(calls) == 2
        # First leg must request token ids so the rescheduler can cache progress.
        assert calls[0][1].get("return_token_ids") is True
        # Retry leg continues from prompt + cached output token ids with reduced budget.
        assert calls[1][1]["prompt"] == [1, 2, 10]
        assert calls[1][1]["max_tokens"] == 49
        assert calls[1][0] == "v1/completions"
        assert "A" in body and "B" in body
        assert "error" not in body
        # Internal token id fields must not leak to the client.
        assert "token_ids" not in body

    @pytest.mark.asyncio
    async def test_stream_render_reschedule_stays_token_only_and_reuses_derender_state(
        self,
        monkeypatch: MonkeyPatch,
        hybrid_pool,
    ):
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=2, reschedule_enabled=True)
        config.render_config.enable_token_only_decode = True
        calls: list[tuple[str, dict]] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            del self, client, timeout
            calls.append((api, req_data.copy()))
            if on_response_ready is not None:
                on_response_ready()
            if len(calls) == 1:
                yield b'data: {"choices":[{"index":0,"token_ids":[10]}]}\n\n'
                raise asyncio.CancelledError(f"{cancel_error.NODE_FAULT}: http://127.0.0.1:8000")
            yield b'data: {"choices":[{"index":0,"token_ids":[11],"finish_reason":"stop"}]}\n\n'

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        req_data = {
            "model": "test-model",
            "prompt": "Hello",
            "stream": True,
            "max_tokens": 50,
        }
        req_info = make_render_request_info(
            "render-reschedule-id",
            req_data,
            "v1/completions",
            [1, 2],
            req_len=99,
        )
        render_client = AsyncMock()
        render_client.derender_stream_chunk.side_effect = [
            DerenderedStreamChunk(
                chunk={"choices": [{"index": 0, "text": "A"}]},
                stream_state={"step": 1},
            ),
            DerenderedStreamChunk(
                chunk={"choices": [{"index": 0, "text": "B", "finish_reason": "stop"}]},
                stream_state={"step": 2},
            ),
        ]
        router_obj = PDHybridRouter(
            req_info,
            config,
            scheduler=Scheduler(instance_provider=InstanceManager(config), config=config),
            request_manager=RequestManager(config),
        )
        router_obj.set_render_client(render_client)

        response = await router_obj.handle_request()
        body = await self._consume_stream(response)

        assert [api for api, _ in calls] == ["inference/v1/generate"] * 2
        assert [request["token_ids"] for _, request in calls] == [[1, 2], [1, 2, 10]]
        assert calls[1][1]["sampling_params"]["max_tokens"] == 49
        first_derender, retry_derender = render_client.derender_stream_chunk.await_args_list
        assert first_derender.args[1]["stream_state"] is None
        assert retry_derender.args[1]["stream_state"] == {"step": 1}
        assert retry_derender.args[1]["prompt_token_ids"] == [1, 2]
        assert body.count('"text":"A"') == 1
        assert body.count('"text":"B"') == 1

    @pytest.mark.asyncio
    async def test_stream_client_disconnect_does_not_retry(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """Client disconnect cancel must propagate without rescheduling."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=True)
        calls: list[str] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            self.first_chunk_sent = True
            yield b'data: {"choices": [{"index": 0, "text": "A", "token_ids": [10]}]}\n\n'
            raise asyncio.CancelledError(cancel_error.CLIENT_DISCONNECT)

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        with pytest.raises(asyncio.CancelledError):
            await self._consume_stream(response)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_stream_scope_abort_does_not_retry(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """Uvicorn/anyio scope cancellation must propagate without rescheduling."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=True)
        calls: list[str] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            raise asyncio.CancelledError("Cancelled via cancel scope ffff980d3d10")
            yield b""  # pylint: disable=unreachable

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        with pytest.raises(asyncio.CancelledError):
            await self._consume_stream(response)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_stream_node_fault_without_reschedule_after_first_chunk_errors(
        self, monkeypatch: MonkeyPatch, hybrid_pool
    ):
        """Token replay disabled + chunk already sent: keep error-chunk termination."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=False)
        calls: list[str] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            if on_response_ready is not None:
                on_response_ready()
            self.first_chunk_sent = True
            yield b'data: {"choices": [{"index": 0, "text": "A"}]}\n\n'
            raise asyncio.CancelledError(f"{cancel_error.NODE_FAULT}: http://127.0.0.1:8000")

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        body = await self._consume_stream(response)

        assert len(calls) == 1
        assert "error" in body or "Cancelled" in body
        assert router_obj.req_info.state == ReqState.EXCEPTION

    @pytest.mark.asyncio
    async def test_nonstream_node_fault_cancel_retries(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """Non-streaming node-fault cancel: resend the request to another attempt."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=2, reschedule_enabled=True)
        calls: list[str] = []

        async def mock_forward(self, api, req_data, client, timeout):
            calls.append(api)
            if len(calls) == 1:
                raise asyncio.CancelledError(f"{cancel_error.NODE_FAULT}: http://127.0.0.1:8000")
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                }
            )
            return resp

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "messages": [{"role": "user", "content": "Hi"}], "stream": False},
            api="v1/chat/completions",
        )

        response = await router_obj.handle_request()
        payload = json.loads(response.body.decode())

        assert len(calls) == 2
        assert response.status_code == status.HTTP_200_OK
        assert payload["choices"][0]["message"]["content"] == "ok"

    @pytest.mark.asyncio
    async def test_nonstream_precision_sampling_submits_union_as_decode_id(self, monkeypatch: MonkeyPatch, hybrid_pool):
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=1, reschedule_enabled=False)
        config.precision_detection_config = PrecisionDetectionConfig(
            precision_check_enabled=True,
            interval_seconds=0.0,
            logprobs_count=3,
        )
        config.infer_tls_config = TLSConfig(enable_tls=False)
        sampling_manager = _RecordingSamplingManager()
        forwarded_requests = []

        async def mock_forward(self, api, req_data, client, timeout):
            forwarded_requests.append(req_data.copy())
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "object": "text_completion",
                    "choices": [
                        {
                            "index": 0,
                            "text": "ok",
                            "finish_reason": "stop",
                            "token_ids": [101, 102],
                            "logprobs": {
                                "token_logprobs": [-0.1, -0.2],
                                "top_logprobs": [
                                    {"token_id:101": -0.1, "token_id:111": -0.3, "token_id:121": -0.5},
                                    {"token_id:102": -0.2, "token_id:112": -0.4, "token_id:122": -0.6},
                                ],
                            },
                        }
                    ],
                }
            )
            return resp

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hi", "stream": False, "logprobs": 1},
            sampling_manager=sampling_manager,
        )

        response = await router_obj.handle_request()
        payload = json.loads(response.body.decode())

        assert forwarded_requests[0]["logprobs"] == 3
        assert forwarded_requests[0]["return_token_ids"] is True
        assert sampling_manager.claim_calls[0][0] == 0
        assert len(sampling_manager.samples) == 1
        sample = sampling_manager.samples[0]
        assert sample.p_instance_id is None
        assert sample.d_instance_id == 0
        assert sample.output_token_ids == [101, 102]
        assert sample.logprobs == [-0.1, -0.2]
        assert sample.topk_logprobs == [
            {101: -0.1, 111: -0.3, 121: -0.5},
            {102: -0.2, 112: -0.4, 122: -0.6},
        ]
        assert payload["choices"][0]["logprobs"]["top_logprobs"] == [
            {"token_id:101": -0.1},
            {"token_id:102": -0.2},
        ]
        assert "token_ids" not in payload["choices"][0]

    @pytest.mark.asyncio
    async def test_nonstream_token_only_sampling_injects_tokenized_body(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """Token-only path: the claimed sampling window must inject into the tokenized
        body actually sent to the engine, not into the unused OpenAI fallback body.
        """
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=1, reschedule_enabled=False)
        config.precision_detection_config = PrecisionDetectionConfig(
            precision_check_enabled=True,
            interval_seconds=0.0,
            logprobs_count=3,
        )
        config.token_obfuscation_config.enable = True
        config.infer_tls_config = TLSConfig(enable_tls=False)
        sampling_manager = _RecordingSamplingManager()
        forwarded_requests = []

        async def mock_forward(self, api, req_data, client, timeout):
            forwarded_requests.append(req_data.copy())
            resp = MagicMock()
            resp.json = MagicMock(
                return_value={
                    "request_id": req_data.get("request_id", "engine-id"),
                    "choices": [
                        {
                            "index": 0,
                            "token_ids": [101, 102],
                            "finish_reason": "stop",
                            "logprobs": {
                                "token_logprobs": [-0.1, -0.2],
                                "top_logprobs": [
                                    {"token_id:101": -0.1, "token_id:111": -0.3, "token_id:121": -0.5},
                                    {"token_id:102": -0.2, "token_id:112": -0.4, "token_id:122": -0.6},
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
                }
            )
            return resp

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        req_data = {"model": "test-model", "prompt": "Hi", "stream": False, "max_tokens": 8}
        req_info = make_render_request_info("rid-token-only-sampling", req_data, "v1/completions", [10, 20], req_len=99)
        router_obj = PDHybridRouter(
            req_info,
            config,
            scheduler=Scheduler(instance_provider=InstanceManager(config), config=config),
            request_manager=RequestManager(config),
            sampling_manager=sampling_manager,
        )
        router_obj.set_render_client(make_render_client())

        response = await router_obj.handle_request()
        payload = json.loads(response.body.decode())

        assert len(forwarded_requests) == 1
        tokenized_body = forwarded_requests[0]
        # The tokenized GenerateRequest body must carry the injected sampling fields.
        assert tokenized_body["logprobs"] == 3
        assert tokenized_body["sampling_params"]["logprobs"] == 3
        assert tokenized_body["return_token_ids"] is True
        assert tokenized_body["return_tokens_as_token_ids"] is True
        assert sampling_manager.claim_calls[0][0] == 0
        assert len(sampling_manager.samples) == 1
        sample = sampling_manager.samples[0]
        assert sample.p_instance_id is None
        assert sample.d_instance_id == 0
        assert sample.output_token_ids == [101, 102]
        assert sample.logprobs == [-0.1, -0.2]
        # Motor-requested logprobs must not leak into the client-visible body.
        assert "logprobs" not in payload["choices"][0]

    @pytest.mark.asyncio
    async def test_nonstream_precision_sampling_does_not_inject_without_admission(
        self, monkeypatch: MonkeyPatch, hybrid_pool
    ):
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=1, reschedule_enabled=False)
        config.precision_detection_config = PrecisionDetectionConfig(precision_check_enabled=True)
        config.infer_tls_config = TLSConfig(enable_tls=False)
        sampling_manager = _RecordingSamplingManager(claimed=False)
        forwarded_requests = []

        async def mock_forward(self, api, req_data, client, timeout):
            forwarded_requests.append(req_data.copy())
            resp = MagicMock()
            resp.json = MagicMock(return_value={"choices": [{"text": "ok"}]})
            return resp

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hi", "stream": False},
            sampling_manager=sampling_manager,
        )

        await router_obj.handle_request()

        assert sampling_manager.claim_calls[0][0] == 0
        assert "logprobs" not in forwarded_requests[0]
        assert not sampling_manager.samples

    @pytest.mark.asyncio
    async def test_nonstream_client_disconnect_does_not_retry(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """Non-streaming client disconnect cancel: no retry, propagate cancellation."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=True)
        calls: list[str] = []

        async def mock_forward(self, api, req_data, client, timeout):
            calls.append(api)
            raise asyncio.CancelledError(cancel_error.CLIENT_DISCONNECT)

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "messages": [{"role": "user", "content": "Hi"}], "stream": False},
            api="v1/chat/completions",
        )

        with pytest.raises(asyncio.CancelledError):
            await router_obj.handle_request()
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_stream_client_disconnect_logs_instance_at_warning(
        self, monkeypatch: MonkeyPatch, hybrid_pool, caplog
    ):
        """Client disconnect must be visible at WARNING with the serving instance, like unified PD."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=True)

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            self.first_chunk_sent = True
            yield b'data: {"choices": [{"index": 0, "text": "A"}]}\n\n'
            raise asyncio.CancelledError(cancel_error.CLIENT_DISCONNECT)

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        with caplog.at_level("WARNING"):
            with pytest.raises(asyncio.CancelledError):
                await self._consume_stream(response)

        cancelled_records = [r for r in caplog.records if "Cancelled stream" in r.getMessage()]
        assert cancelled_records, "client disconnect must log at WARNING or above"
        message = cancelled_records[0].getMessage()
        assert cancel_error.CLIENT_DISCONNECT in message
        assert "127.0.0.1" in message and "test-job-0" in message

    @pytest.mark.asyncio
    async def test_nonstream_client_disconnect_logs_instance_at_warning(
        self, monkeypatch: MonkeyPatch, hybrid_pool, caplog
    ):
        """Non-stream client disconnect must log the serving instance at WARNING."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=True)

        async def mock_forward(self, api, req_data, client, timeout):
            raise asyncio.CancelledError(cancel_error.CLIENT_DISCONNECT)

        monkeypatch.setattr(PDHybridRouter, "forward_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "messages": [{"role": "user", "content": "Hi"}], "stream": False},
            api="v1/chat/completions",
        )

        with caplog.at_level("WARNING"):
            with pytest.raises(asyncio.CancelledError):
                await router_obj.handle_request()

        cancelled_records = [r for r in caplog.records if "Cancelled nonstream" in r.getMessage()]
        assert cancelled_records, "client disconnect must log at WARNING or above"
        message = cancelled_records[0].getMessage()
        assert cancel_error.CLIENT_DISCONNECT in message
        assert "127.0.0.1" in message and "test-job-0" in message

    @pytest.mark.asyncio
    async def test_stream_cancel_all_cancels_inflight_and_reschedules(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """HTTP pool cancel_all (node fault) cancels in-flight hybrid stream and triggers reschedule."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=2, reschedule_enabled=False)
        calls: list[str] = []
        started = asyncio.Event()
        clients: list = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            clients.append(client)
            if len(calls) == 1:
                started.set()
                await asyncio.Event().wait()  # block until cancelled by cancel_all
            yield b'data: {"choices": [{"index": 0, "text": "ok"}]}\n\n'

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        consume_task = asyncio.create_task(self._consume_stream(response))
        await asyncio.wait_for(started.wait(), timeout=5)

        # Canceller must be registered on the endpoint client while the attempt is in flight.
        client_ctx = clients[0]
        assert router_obj.req_info.req_id in client_ctx._cancellers
        await client_ctx.cancel_all()

        body = await asyncio.wait_for(consume_task, timeout=5)
        assert len(calls) == 2
        assert "ok" in body
        # Canceller must be unregistered once the request finishes.
        assert router_obj.req_info.req_id not in client_ctx._cancellers

    @pytest.mark.asyncio
    async def test_stream_node_fault_after_headers_before_body_reschedules(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """HTTP 200 alone must not prevent retry before any body reaches the client."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=2, reschedule_enabled=False)
        calls: list[str] = []
        clients: list = []
        first_attempt_started = asyncio.Event()
        messages: list[dict] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            clients.append(client)
            if on_response_ready is not None:
                on_response_ready()
            if len(calls) == 1:
                first_attempt_started.set()
                await asyncio.Event().wait()
            yield b'data: {"choices": [{"index": 0, "text": "ok"}]}\n\n'

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        response_task = asyncio.create_task(response(self._asgi_scope(), receive, send))
        await asyncio.wait_for(first_attempt_started.wait(), timeout=5)
        while not any(message["type"] == "http.response.start" for message in messages):
            await asyncio.sleep(0)

        await clients[0].cancel_all()
        await asyncio.wait_for(response_task, timeout=5)

        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
        assert calls == ["v1/completions", "v1/completions"]
        assert [message["status"] for message in messages if message["type"] == "http.response.start"] == [200]
        assert b"ok" in body

    @pytest.mark.asyncio
    async def test_asgi_client_disconnect_does_not_reschedule(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """The ASGI disconnect cancellation reason must reach the router unchanged."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=2, reschedule_enabled=True)
        calls: list[str] = []
        first_attempt_started = asyncio.Event()

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            if on_response_ready is not None:
                on_response_ready()
            first_attempt_started.set()
            await asyncio.Event().wait()
            yield b""  # pragma: no cover

        async def receive():
            await first_attempt_started.wait()
            return {"type": "http.disconnect"}

        async def send(_message):
            return None

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        await asyncio.wait_for(response(self._asgi_scope(), receive, send), timeout=5)

        assert calls == ["v1/completions"]

    @pytest.mark.asyncio
    async def test_stream_precommit_timeout_returns_transport_error_without_hanging(
        self, monkeypatch: MonkeyPatch, hybrid_pool
    ):
        """First-token timeout before commit must raise, not yield an SSE error chunk."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=1, reschedule_enabled=False)
        messages: list[dict] = []

        def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            return _RaisesOnStreamPull(httpx.ReadTimeout("timed out waiting for first token"))

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {"model": "test-model", "prompt": "Hello", "stream": True, "max_tokens": 50},
        )

        response = await router_obj.handle_request()
        await asyncio.wait_for(response(self._asgi_scope(), receive, send), timeout=5)

        assert [message["status"] for message in messages if message["type"] == "http.response.start"] == [504]
        assert router_obj.req_info.state == ReqState.TIMEOUT

    @pytest.mark.asyncio
    async def test_stream_retry_validation_error_is_not_retried(self, monkeypatch: MonkeyPatch, hybrid_pool):
        """A deterministic token-replay validation error must terminate immediately."""
        config = _make_cancel_test_config(monkeypatch, transport_max_retry=3, reschedule_enabled=True)
        calls: list[str] = []

        async def mock_forward(self, api, req_data, client, timeout, *, on_response_ready=None):
            calls.append(api)
            if on_response_ready is not None:
                on_response_ready()
            yield (b'data: {"choices": [{"index": 0, "text": "A", "prompt_token_ids": [1, 2], "token_ids": [10]}]}\n\n')
            raise asyncio.CancelledError(f"{cancel_error.NODE_FAULT}: http://127.0.0.1:8000")

        monkeypatch.setattr(PDHybridRouter, "forward_stream_request", mock_forward)
        router_obj = self._build_router(
            config,
            {
                "model": "test-model",
                "prompt": "Hello",
                "stream": True,
                "max_tokens": 50,
                "n": 2,
            },
        )

        response = await router_obj.handle_request()
        body = await self._consume_stream(response)

        assert calls == ["v1/completions"]
        assert "parallel sampling" in body
