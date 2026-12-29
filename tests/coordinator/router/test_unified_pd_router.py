# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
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
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

import motor.common.utils.error as cancel_error
from motor.common.http import HTTPClientPool
from motor.common.logger.logger import _resolve_logger_name
from motor.common.resources.endpoint import (
    Endpoint,
    EndpointStatus,
    Workload,
    WorkloadAction,
)
from motor.common.resources.instance import Instance, InsStatus, ParallelConfig, PDRole
from motor.config.coordinator import CoordinatorConfig, ExceptionConfig, SchedulerType
from motor.coordinator.domain import InstanceReadiness, ScheduledResource
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.models.request import RequestInfo, ReqState
from motor.coordinator.render.models import DerenderedStreamChunk, TokenizerSource
from motor.coordinator.scheduler.runtime.scheduler_client import AsyncSchedulerClient, SchedulerClientConfig
from motor.coordinator.render.vllm_render_client import RenderTimeoutError
from motor.coordinator.router.adapters.pd_protocol import EngineProtocolError, EngineRequest
from motor.coordinator.router.dispatch_session import (
    AttemptContext,
    AttemptState,
    AttemptStopReason,
    PDDispatchSession,
)
from motor.common.utils.error import RequestCancelledError
from motor.coordinator.router.rescheduler.rescheduler import Rescheduler, RetryRequestPlan
from motor.coordinator.router.precision_sample.request import LogprobsRequestMetadata
from motor.coordinator.router.render_execution import RenderExecutionMode
from motor.coordinator.router.strategies.unified_pd import UnifiedPDRouter
from motor.coordinator.router.upstream_error import UpstreamHTTPError
from tests.coordinator.router.token_only_support import (
    TokenOnlyEngineClient,
    assert_generate_requests,
    make_render_client,
    make_render_request_info,
)

_ROUTER_LOGGER = _resolve_logger_name("motor.coordinator.router.strategies.base")


@pytest.mark.asyncio
async def test_decode_first_token_timeout_starts_after_prefill_completion():
    prefill_completed = asyncio.Event()
    release_first_item = asyncio.Event()

    async def stream():
        await release_first_item.wait()
        yield b"first"

    wrapped = UnifiedPDRouter._iter_with_first_item_timeout(
        stream(),
        0.01,
        start_event=prefill_completed,
    )
    first_item_task = asyncio.create_task(anext(wrapped))
    await asyncio.sleep(0.02)
    assert not first_item_task.done()

    prefill_completed.set()
    release_first_item.set()
    assert await asyncio.wait_for(first_item_task, timeout=1) == b"first"
    await wrapped.aclose()


@pytest.mark.asyncio
async def test_decode_first_token_timeout_is_absolute_and_stops_after_first_item():
    never_ready = asyncio.Event()

    async def stalled_stream():
        await never_ready.wait()
        yield b"unreachable"

    with pytest.raises(TimeoutError):
        await anext(UnifiedPDRouter._iter_with_first_item_timeout(stalled_stream(), 0.01))

    release_second_item = asyncio.Event()

    async def two_item_stream():
        yield b"first"
        await release_second_item.wait()
        yield b"second"

    wrapped = UnifiedPDRouter._iter_with_first_item_timeout(two_item_stream(), 0.01)
    assert await anext(wrapped) == b"first"
    second_item_task = asyncio.create_task(anext(wrapped))
    await asyncio.sleep(0.02)
    assert not second_item_task.done()
    release_second_item.set()
    assert await asyncio.wait_for(second_item_task, timeout=1) == b"second"


@pytest.mark.asyncio
async def test_decode_first_token_timeout_preserves_empty_stream_completion():
    async def empty_stream():
        items = []
        for item in items:
            yield item

    wrapped = UnifiedPDRouter._iter_with_first_item_timeout(empty_stream(), 0.01)
    with pytest.raises(StopAsyncIteration):
        await anext(wrapped)


def _instance(
    instance_id: int,
    role: PDRole,
    *,
    engine_type: str = "sglang",
    bootstrap_port: int | None = None,
) -> Instance:
    endpoint = Endpoint(
        id=instance_id,
        ip="127.0.0.1",
        business_port=str(8100 + instance_id),
        bootstrap_port=bootstrap_port,
        status=EndpointStatus.NORMAL,
    )
    return Instance(
        job_name=f"job-{instance_id}",
        model_name=engine_type,
        engine_type=engine_type,
        id=instance_id,
        role=role,
        status=InsStatus.ACTIVE,
        parallel_config=ParallelConfig(dp_size=1),
        endpoints={endpoint.ip: {endpoint.id: endpoint}},
    )


class _Scheduler:
    def __init__(
        self,
        *,
        prefill_engine_type: str = "sglang",
        decode_engine_type: str = "sglang",
        prefill_bootstrap_port: int | None = 20001,
    ):
        self.p = _instance(
            1,
            PDRole.ROLE_P,
            engine_type=prefill_engine_type,
            bootstrap_port=prefill_bootstrap_port,
        )
        self.d = _instance(
            2,
            PDRole.ROLE_D,
            engine_type=decode_engine_type,
        )
        self.update_workload = AsyncMock(return_value=True)

    async def select_and_allocate(self, role, req_info, **_kwargs):
        instance = self.p if role == PDRole.ROLE_P else self.d
        required_engine_type = _kwargs.get("required_engine_type")
        if required_engine_type and instance.engine_type != required_engine_type:
            return None
        endpoint = next(iter(next(iter(instance.endpoints.values())).values()))
        return instance, endpoint, Workload(active_tokens=1)

    async def report_cb_event(self, instance_id: int, event: str) -> None:
        """No-op stub for circuit-breaker reporting."""

    async def get_unblocked_instances(self, role) -> list:
        """Return both instances as unblocked (no circuit breaker in test)."""
        return [self.p.id, self.d.id]


class _Client:
    def __init__(self, name: str, exc: Exception | None = None):
        self.name = name
        self.exc = exc
        self.requests = []
        self.abort_requests = []
        self.headers = []
        self.base_url = f"http://{name}"
        self.timeout = 1

    async def post(self, path, json=None, headers=None, timeout=None):
        if str(path).rstrip("/").endswith("abort_request"):
            self.abort_requests.append(json)
            request = httpx.Request("POST", path, headers=headers or {}, json=json)
            return httpx.Response(status_code=200, json={}, request=request)
        self.requests.append(json)
        self.headers.append(headers or {})
        if self.exc is not None:
            raise self.exc
        request = httpx.Request("POST", path, headers=headers or {}, json=json)
        if self.name == "prefill":
            return httpx.Response(
                status_code=200,
                json={"status": "cached", "id": json.get("request_id") or json.get("rid")},
                request=request,
            )
        return httpx.Response(
            status_code=200,
            json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            request=request,
        )


class _HTTPErrorClient(_Client):
    def __init__(self, name: str, status_code: int, body: dict):
        super().__init__(name)
        self.status_code = status_code
        self.body = body

    async def post(self, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        request = httpx.Request("POST", path, headers=headers or {}, json=json)
        return httpx.Response(
            status_code=self.status_code,
            json=self.body,
            request=request,
        )


class _DelayedHTTPErrorClient(_HTTPErrorClient):
    def __init__(self, name: str, status_code: int, body: dict, release: asyncio.Event):
        super().__init__(name, status_code, body)
        self.release = release

    async def post(self, path, json=None, headers=None, timeout=None):
        await self.release.wait()
        return await super().post(path, json=json, headers=headers, timeout=timeout)


class _NativeHandoffPrefillClient(_Client):
    async def post(self, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        request = httpx.Request("POST", path, headers=headers or {}, json=json)
        return httpx.Response(
            status_code=200,
            json={
                "kv_transfer_params": {
                    "do_remote_prefill": True,
                    "remote_request_id": json["request_id"],
                    "remote_host": "10.0.0.1",
                    "remote_port": 9000,
                    "connector_private": {"opaque": "kv"},
                },
                "usage": {
                    "prompt_tokens": 5,
                    "prompt_tokens_details": {"cached_tokens": 2},
                },
            },
            request=request,
        )


async def _run_vllm_handoff(
    monkeypatch,
    req_info: RequestInfo,
    p_client,
    *,
    d_client=None,
    render_client=None,
    sampling_manager=None,
    enable_token_only_decode=False,
    image_obfuscation=False,
):
    config = _config()
    if image_obfuscation:
        config.token_obfuscation_config.enable = True
        config.token_obfuscation_config.image_config.enable = True
    if enable_token_only_decode is None:
        config.render_config = SimpleNamespace()
    else:
        config.render_config.enable_token_only_decode = enable_token_only_decode
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm"),
        request_manager=RequestManager(config),
        sampling_manager=sampling_manager,
    )
    router.set_render_client(render_client)
    d_client = d_client or _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        yield p_client if resource.instance.role == PDRole.ROLE_P else d_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    return await router.handle_request(), d_client


def _strict_epd_router(
    monkeypatch: pytest.MonkeyPatch, request_id: str, *, stream: bool = False
) -> tuple[UnifiedPDRouter, _Scheduler]:
    req_info = _render_info(request_id, stream=stream)
    req_info.req_data["messages"][0]["content"] = [{"type": "image_url", "image_url": {"url": "media"}}]
    config = _config()
    config.epd_config.enabled = config.epd_config.strict = True
    config.epd_config.consumer_ec_ip = "prefill"
    config.epd_config.p_dp_size = 4
    config.epd_config.p_tp_size = 1
    scheduler = _Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm")
    monkeypatch.setattr(
        scheduler, "has_required_instances", AsyncMock(return_value=InstanceReadiness.REQUIRED_MET_EPD), raising=False
    )
    scheduler.p.parallel_config = ParallelConfig(dp_size=4)
    return UnifiedPDRouter(req_info, config, scheduler=scheduler, request_manager=RequestManager(config)), scheduler


@pytest.mark.parametrize(
    ("multi_endpoint", "prefill_ranks", "ec_ranks"),
    [(True, (2,), (2,)), (False, (0,), (1,)), (True, (2, 3), (2, 3))],
)
async def test_epd_prefill_endpoint_and_ec_consumer_share_a_rank(
    monkeypatch: pytest.MonkeyPatch, multi_endpoint: bool, prefill_ranks: tuple[int, ...], ec_ranks: tuple[int, ...]
) -> None:
    router, scheduler = _strict_epd_router(monkeypatch, "epd-rankcheck-6c87f0862d-af34204e")
    router.config.exception_config.transport_max_retry = len(prefill_ranks)
    scheduler.p.enable_multi_endpoints = multi_endpoint
    endpoints = {rank: Endpoint(id=rank, ip="127.0.0.1", business_port=str(10000 + 2 * rank)) for rank in prefill_ranks}
    scheduler.p.endpoints = {"127.0.0.1": endpoints}
    allocate = scheduler.select_and_allocate
    prefill_endpoints = iter(endpoints.values())

    async def select_and_allocate(
        role: PDRole, request: RequestInfo, **kwargs: object
    ) -> tuple[Instance, Endpoint, Workload] | None:
        if role == PDRole.ROLE_P:
            return scheduler.p, next(prefill_endpoints), Workload(active_tokens=1)
        return await allocate(role, request, **kwargs)

    monkeypatch.setattr(scheduler, "select_and_allocate", select_and_allocate)
    p_clients = {prefill_ranks[-1]: _NativeHandoffPrefillClient("prefill")}
    if len(prefill_ranks) > 1:
        p_clients[prefill_ranks[0]] = _HTTPErrorClient("prefill", 503, {"error": "retry Prefill"})
    d_client = _Client("decode")

    @asynccontextmanager
    async def client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_clients[resource.endpoint.id]
        else:
            yield d_client

    async def forward_encode(body: dict, _timeout: int) -> httpx.Response:
        item = body["ec_transfer_params"]["ec_items"][0]
        return httpx.Response(
            200, json={"ec_transfer_params": {"image-hash": {**item, "metadata": {"llm_grid": [[2, 3]]}}}}
        )

    monkeypatch.setattr(router, "_client_for", client_for)
    encoder = AsyncMock(side_effect=forward_encode)
    monkeypatch.setattr(router, "_forward_encode", encoder)

    response = await router.handle_request()

    assert response.status_code == 200
    encoded = [call.args[0]["ec_transfer_params"]["consumer_zmq"] for call in encoder.await_args_list]
    assert encoded == [f"tcp://prefill:{19019 + rank}" for rank in ec_ranks]
    for prefill_rank, ec_rank in zip(prefill_ranks, ec_ranks, strict=True):
        # A dedicated listener serves one local engine and needs no global rank hint.
        headers = httpx.Headers(p_clients[prefill_rank].headers[0])
        assert headers.get("X-data-parallel-rank") == (None if multi_endpoint else str(ec_rank))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("explicit_zmq", [False, True])
async def test_epd_strict_rejection_releases_prefill_before_hybrid_fallback(
    monkeypatch: pytest.MonkeyPatch, stream: bool, explicit_zmq: bool
) -> None:
    router, scheduler = _strict_epd_router(monkeypatch, "epd-strict-encode-failure", stream=stream)
    if explicit_zmq:
        router.config.epd_config.consumer_zmq = "tcp://prefill:19019"
    forward = AsyncMock(return_value=httpx.Response(200, json={}))
    hybrid = AsyncMock(return_value=True)
    monkeypatch.setattr(router, "_forward_encode", forward)
    monkeypatch.setattr(router, "_hybrid_fallback_feasible", hybrid)

    if stream:
        response = await router.handle_request()
        messages = await _invoke_asgi_response(response)
        assert messages[0]["status"] == 503
        detail = json.loads(messages[1]["body"])["detail"]
    else:
        with pytest.raises(HTTPException) as error:
            await router.handle_request()
        assert error.value.status_code == 503
        detail = error.value.detail

    expected = "consumer_zmq requires a single Prefill DP rank" if explicit_zmq else "encoder output incomplete"
    assert expected in detail
    assert forward.await_count == (not explicit_zmq)
    hybrid.assert_not_awaited()
    scheduler.update_workload.assert_awaited_once()
    assert scheduler.update_workload.await_args.args[0].role == PDRole.ROLE_P


def _render_info(request_id, *, api="v1/chat/completions", stream=False, prompts=None):
    is_chat = api in {"v1/chat/completions", "v1/messages"}
    data = {"model": "m", "stream": stream, "max_tokens": 8}
    if is_chat:
        data["messages"] = [{"role": "user", "content": "hello"}]
    else:
        data["prompt"] = ["first", "second"] if prompts and isinstance(prompts[0], list) else "hello"
    return make_render_request_info(request_id, data, api, prompts or [10, 20])


@pytest.mark.parametrize(
    "prefill_usage,expected",
    [
        ({"input_tokens": 2, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 1}, (2, 2, 1)),
        ({"prompt_tokens": 5, "prompt_tokens_details": {"cached_tokens": 2, "created_cache_tokens": 1}}, (2, 2, 1)),
        ({"prompt_tokens_details": {"cached_tokens": 0}}, (4, 0, 1)),
        ({"input_tokens": 5}, (3, 1, 1)),
        ({"prompt_tokens_details": {"cached_tokens": None, "created_cache_tokens": -1}}, (3, 1, 1)),
    ],
)
def test_messages_merges_prefill_cache_usage_without_double_counting(prefill_usage, expected):
    req_info = _render_info("messages-usage", api="v1/messages")
    config = _config()
    router = UnifiedPDRouter(req_info, config, scheduler=_Scheduler(), request_manager=RequestManager(config))
    router._capture_prompt_tokens_details({"usage": prefill_usage})
    usage = {"input_tokens": 3, "output_tokens": 7, "cache_read_input_tokens": 1, "cache_creation_input_tokens": 1}
    body = {"type": "message", "usage": usage}
    router._merge_prompt_tokens_details(body)
    assert router._merge_prompt_tokens_details(body) is False
    assert usage == dict(
        zip(("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"), expected), output_tokens=7
    )


class _NativeSglangPrefillClient(_Client):
    async def post(self, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        request = httpx.Request("POST", path, headers=headers or {}, json=json)
        if json.get("stream"):
            return httpx.Response(
                status_code=200,
                content=(
                    b'data: {"choices":[],"usage":{"prompt_tokens":5,'
                    b'"prompt_tokens_details":{"cached_tokens":2}}}\n\n'
                    b"data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
                request=request,
            )
        return httpx.Response(
            status_code=200,
            json={
                "id": json["rid"],
                "usage": {
                    "prompt_tokens": 5,
                    "prompt_tokens_details": {"cached_tokens": 2},
                },
            },
            request=request,
        )


def test_collect_logprobs_removes_null_field_when_client_did_not_request_it():
    router = UnifiedPDRouter.__new__(UnifiedPDRouter)
    router.logger = MagicMock()
    sampling_state = {
        "enabled": True,
        "lp_count": 1,
        "logprobs_metadata": LogprobsRequestMetadata(False, False, 0, 1),
        "info": {},
    }
    chunk = b'data: {"choices":[{"logprobs":null,"token_ids":[1]}]}\n\n'

    out = router._collect_logprobs_from_stream_chunk(chunk, sampling_state)

    assert out is not chunk
    assert b'"logprobs"' not in out


def test_collect_logprobs_skips_parse_for_plain_content_chunk():
    router = UnifiedPDRouter.__new__(UnifiedPDRouter)
    router.logger = MagicMock()
    sampling_state = {
        "enabled": True,
        "lp_count": 1,
        "logprobs_metadata": LogprobsRequestMetadata(False, False, 0, 1),
        "info": {},
    }
    chunk = b'data: {"choices":[{"delta":{"content":"hello"},"index":0}]}\n\n'

    out = router._collect_logprobs_from_stream_chunk(chunk, sampling_state)

    assert out is chunk


def test_collect_logprobs_keeps_original_bytes_when_only_token_ids_present():
    router = UnifiedPDRouter.__new__(UnifiedPDRouter)
    router.logger = MagicMock()
    sampling_state = {
        "enabled": True,
        "lp_count": 1,
        "logprobs_metadata": LogprobsRequestMetadata(False, False, 0, 1),
        "info": {},
    }
    chunk = b'data: {"choices":[{"token_ids":[1,2,3]}]}\n\n'

    out = router._collect_logprobs_from_stream_chunk(chunk, sampling_state)

    assert out is chunk
    assert sampling_state["info"]["cached_output_token_ids"] == [1, 2, 3]


def test_collect_logprobs_caches_internal_width_before_trimming_stream_for_client():
    router = UnifiedPDRouter.__new__(UnifiedPDRouter)
    router.logger = MagicMock()
    sampling_state = {
        "enabled": True,
        "lp_count": 3,
        "logprobs_metadata": LogprobsRequestMetadata(True, True, 1, 3),
        "info": {},
    }
    chunk = (
        b'data: {"choices":[{"token_ids":[11],"logprobs":{"content":['
        b'{"token":"token_id:11","logprob":-0.1,"top_logprobs":['
        b'{"token":"token_id:11","logprob":-0.1},'
        b'{"token":"token_id:12","logprob":-0.2},'
        b'{"token":"token_id:13","logprob":-0.3}]}'
        b"]}}]}\n\n"
    )

    out = router._collect_logprobs_from_stream_chunk(chunk, sampling_state)
    payload = json.loads(out.removeprefix(b"data: ").strip())

    assert sampling_state["info"]["cached_topk_logprobs"] == [{11: -0.1, 12: -0.2, 13: -0.3}]
    assert len(payload["choices"][0]["logprobs"]["content"][0]["top_logprobs"]) == 1


@pytest.mark.asyncio
async def test_precision_sample_claim_injects_only_after_decode_admission():
    router = UnifiedPDRouter.__new__(UnifiedPDRouter)
    router.config = CoordinatorConfig()
    router.config.precision_detection_config.precision_check_enabled = True
    router.config.precision_detection_config.logprobs_count = 3
    router.req_info = MagicMock(req_id="req-1")
    router._sampling_manager = MagicMock()
    router._sampling_manager.claim_sample = AsyncMock(side_effect=[False, True])
    resource = ScheduledResource(instance=_instance(7, PDRole.ROLE_D))

    denied_request = {"prompt": "hello"}
    denied_state = router._init_sampling_state()
    assert not await router._claim_precision_sample(resource, denied_request, denied_state)
    assert "logprobs" not in denied_request

    admitted_request = {"prompt": "hello"}
    admitted_state = router._init_sampling_state()
    assert await router._claim_precision_sample(resource, admitted_request, admitted_state)
    assert admitted_request["logprobs"] == 3
    assert admitted_state["enabled"] is True
    assert router._sampling_manager.claim_sample.await_args_list[0].args[0] == 7


@pytest.mark.asyncio
async def test_precision_sample_claim_tokenized_preserves_client_width():
    """Token-only bodies actually sent to the engine must carry the injected fields."""
    router = UnifiedPDRouter.__new__(UnifiedPDRouter)
    router.config = CoordinatorConfig()
    router.config.precision_detection_config.precision_check_enabled = True
    router.config.precision_detection_config.logprobs_count = 3
    router.req_info = MagicMock(req_id="req-tokenized")
    router._sampling_manager = MagicMock()
    router._sampling_manager.claim_sample = AsyncMock(side_effect=[False, True])
    resource = ScheduledResource(instance=_instance(7, PDRole.ROLE_D))

    def _engine_body():
        return {
            "model": "m",
            "sampling_params": {"max_tokens": 8, "logprobs": 5},
            "request_id": "r",
            "token_ids": [10, 20],
        }

    denied = EngineRequest(api="inference/v1/generate", body=_engine_body())
    denied_state = router._init_sampling_state()
    assert not await router._claim_precision_sample_tokenized(resource, [denied], denied_state)
    assert "logprobs" not in denied.body
    assert denied_state["enabled"] is False

    admitted = EngineRequest(api="inference/v1/generate", body=_engine_body())
    admitted_state = router._init_sampling_state()
    assert await router._claim_precision_sample_tokenized(resource, [admitted], admitted_state)
    assert admitted.body["logprobs"] == 5
    assert admitted.body["sampling_params"]["logprobs"] == 5
    assert admitted.body["return_token_ids"] is True
    assert admitted.body["return_tokens_as_token_ids"] is True
    assert admitted_state["enabled"] is True
    assert admitted_state["logprobs_metadata"] is None
    assert router._sampling_manager.claim_sample.await_args_list[-1].args[0] == 7


class _StreamResponse:
    def __init__(self, chunks, exc_after_chunks: Exception | None = None):
        self.chunks = chunks
        self.exc_after_chunks = exc_after_chunks
        self.status_code = 200
        self.is_success = True
        self.text = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def aread(self):
        return b""

    def raise_for_status(self):
        return None

    async def aiter_bytes(self):
        for chunk in self.chunks:
            yield chunk
        if self.exc_after_chunks is not None:
            raise self.exc_after_chunks


class _StreamClient(_Client):
    def __init__(self, name: str, exc_after_chunks: Exception | None = None):
        super().__init__(name)
        self.exc_after_chunks = exc_after_chunks
        self.timeouts = []

    def stream(self, method, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        self.timeouts.append(timeout)
        return _StreamResponse(
            [
                b'data: {"choices":[{"delta":{"content":"A"},"index":0}]}\n\n',
            ],
            exc_after_chunks=self.exc_after_chunks,
        )


class _TokenOnlyStreamClient(_Client):
    def __init__(self, name: str):
        super().__init__(name)
        self.paths = []
        self.timeouts = []

    def stream(self, method, path, json=None, headers=None, timeout=None):
        del method
        self.paths.append(str(path))
        self.requests.append(json)
        self.headers.append(headers or {})
        self.timeouts.append(timeout)
        return _StreamResponse(
            [
                b'data: {"choices":[{"index":0,"token_ids":[30],"finish_reason":"stop"}]}\n\n',
                b"data: [DONE]\n\n",
            ]
        )


class _SequenceStreamClient(_Client):
    def __init__(self, name: str, responses: list[_StreamResponse]):
        super().__init__(name)
        self.responses = responses

    def stream(self, method, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        return self.responses[len(self.requests) - 1]


class _SignallingStreamResponse(_StreamResponse):
    def __init__(self, release: asyncio.Event):
        super().__init__(
            [
                b'data: {"choices":[{"delta":{"content":"invisible"},"index":0}],"token_ids":[101]}\n\n',
            ]
        )
        self.release = release

    async def aiter_bytes(self):
        self.release.set()
        async for chunk in super().aiter_bytes():
            yield chunk


class _SignallingStreamClient(_Client):
    def __init__(self, name: str, release: asyncio.Event):
        super().__init__(name)
        self.release = release

    def stream(self, method, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        return _SignallingStreamResponse(self.release)


class _BlockingStreamResponse(_StreamResponse):
    def __init__(self, *, chunk: bytes | None = None):
        super().__init__([])
        self.chunk = chunk
        self.started = asyncio.Event()
        self.closed = asyncio.Event()

    async def aiter_bytes(self):
        self.started.set()
        try:
            if self.chunk is not None:
                yield self.chunk
            await asyncio.Event().wait()
        finally:
            self.closed.set()


class _BlockingStreamClient(_Client):
    def __init__(self, name: str, response: _BlockingStreamResponse):
        super().__init__(name)
        self.response = response

    def stream(self, method, path, json=None, headers=None, timeout=None):
        self.requests.append(json)
        self.headers.append(headers or {})
        return self.response


def _config() -> CoordinatorConfig:
    config = CoordinatorConfig()
    config.scheduler_config.scheduler_type = SchedulerType.LOAD_BALANCE
    config.exception_config = ExceptionConfig(max_retry=1, retry_delay=0)
    return config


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


async def _never_disconnect():
    await asyncio.Event().wait()
    return {"type": "http.disconnect"}


async def _invoke_asgi_response(response) -> list[dict]:
    messages = []

    async def send(message):
        messages.append(message)

    await response(_asgi_scope(), _never_disconnect, send)
    return messages


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            f"{cancel_error.NODE_FAULT}: http://127.0.0.1:8102",
            AttemptStopReason.PEER_FAILED,
        ),
        (cancel_error.CLIENT_DISCONNECT, AttemptStopReason.CLIENT_DISCONNECT),
        (cancel_error.INFER_TIMEOUT, AttemptStopReason.TIMEOUT),
        (cancel_error.DISPATCH_ABORT, AttemptStopReason.OTHER),
        (cancel_error.SCOPE_ABORT, AttemptStopReason.OTHER),
    ],
)
def test_unified_pd_cancel_stop_reason_mapping(reason, expected):
    assert UnifiedPDRouter._cancel_stop_reason(reason) == expected


@pytest.mark.asyncio
async def test_unified_pd_process_response_error_wraps_cancelled_as_request_cancelled_error(
    monkeypatch,
    caplog,
):
    caplog.set_level(
        logging.WARNING,
        logger=_resolve_logger_name("motor.coordinator.router.strategies.unified_pd"),
    )

    req_info = RequestInfo(
        req_id="root-cancel-wrap",
        req_data={"model": "m", "prompt": "hi"},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=3,
    )
    config = _config()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(),
        request_manager=RequestManager(config),
    )
    monkeypatch.setattr(router, "_stop_attempt", AsyncMock(return_value=None))

    attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
    error, retry = await router._process_response_error(
        attempt,
        0,
        asyncio.CancelledError(cancel_error.CLIENT_DISCONNECT),
    )

    assert isinstance(error, RequestCancelledError)
    assert error.reason == cancel_error.CLIENT_DISCONNECT
    assert retry is False
    assert "Unified PD cancelled" in caplog.text
    assert cancel_error.CLIENT_DISCONNECT in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["v1/completions", "v1/messages"])
async def test_unified_pd_vllm_uses_native_handoff_before_selecting_decode(monkeypatch, api):
    request = {"model": "m", "stream": False, "max_tokens": 8}
    if api == "v1/messages":
        request["messages"] = [{"role": "user", "content": "hello"}]
    else:
        request["prompt"] = "hello"
    req_info = RequestInfo(
        req_id="root-cpcd",
        req_data=request,
        api=api,
        entry_api=api,
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    events = []
    select_and_allocate = scheduler.select_and_allocate

    async def _select_and_allocate(role, req_info, **kwargs):
        events.append(("select", PDRole(role)))
        return await select_and_allocate(role, req_info, **kwargs)

    async def _update_workload(params):
        events.append(("release", PDRole(params.role), params.workload_action))
        return True

    scheduler.select_and_allocate = AsyncMock(side_effect=_select_and_allocate)
    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )

    class _RecordingPrefillClient(_NativeHandoffPrefillClient):
        async def post(self, path, json=None, headers=None, timeout=None):
            response = await super().post(path, json=json, headers=headers, timeout=timeout)
            events.append(("native_prefill_result",))
            return response

    p_client = _RecordingPrefillClient("prefill")
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    await router.handle_request()

    assert len(p_client.requests) == 1
    assert len(d_client.requests) == 1
    p_request = p_client.requests[0]
    d_request = d_client.requests[0]
    assert "_motor_dispatch" not in p_request
    assert "_motor_dispatch" not in d_request
    assert "_motor_prefill_result" not in d_request
    assert p_request["request_id"] == d_request["request_id"] == "root-cpcd#a1"
    assert p_request["stream"] is False
    assert p_request["max_tokens"] == 1
    assert p_request["min_tokens"] == 1
    assert d_request["max_tokens"] == 8
    assert d_request["kv_transfer_params"] == {
        "do_remote_prefill": True,
        "remote_request_id": "root-cpcd#a1",
        "remote_host": "10.0.0.1",
        "remote_port": 9000,
        "connector_private": {"opaque": "kv"},
    }
    assert p_client.headers[0]["X-Request-Id"] == "root-cpcd#a1"
    assert d_client.headers[0]["X-Request-Id"] == "root-cpcd#a1"
    assert scheduler.update_workload.await_count == 2
    assert [event for event in events if event[0] == "select"] == [
        ("select", PDRole.ROLE_P),
        ("select", PDRole.ROLE_D),
    ]
    assert events.index(("native_prefill_result",)) < events.index(("select", PDRole.ROLE_D))
    assert ("release", PDRole.ROLE_P, WorkloadAction.RELEASE_TOKENS) in events
    assert req_info.prompt_tokens_details == {"cached_tokens": 2}
    assert ReqState.PREFILL_END in req_info.status
    assert req_info.status[ReqState.P_ALLOCATED] <= req_info.status[ReqState.PREFILL_END]
    assert req_info.status[ReqState.PREFILL_END] <= req_info.status[ReqState.DECODE_END]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api", "request_field"),
    [("v1/chat/completions", "messages"), ("v1/completions", "prompt")],
)
async def test_unified_pd_stream_render_uses_token_only_handoff_round_trip(monkeypatch, api, request_field, caplog):
    caplog.set_level("INFO")
    req_info = _render_info("root-token-only-prefill", api=api, stream=True, prompts=[10, 20, 30])
    p_client = TokenOnlyEngineClient(PDRole.ROLE_P)
    d_client = _TokenOnlyStreamClient("decode")
    render_client = AsyncMock()
    render_choice = {"index": 0, "finish_reason": "stop"}
    if api == "v1/chat/completions":
        render_choice["delta"] = {"content": "A"}
    else:
        render_choice["text"] = "A"
    response_object = "chat.completion.chunk" if api == "v1/chat/completions" else "text_completion"
    render_client.derender_stream_chunk.return_value = DerenderedStreamChunk(
        chunk={"object": response_object, "choices": [render_choice]},
        stream_state={"step": 1},
    )
    response, d_client = await _run_vllm_handoff(
        monkeypatch,
        req_info,
        p_client,
        d_client=d_client,
        render_client=render_client,
        enable_token_only_decode=True,
    )
    chunks = [chunk async for chunk in response.body_iterator]

    assert response.status_code == 200
    assert p_client.paths == ["/inference/v1/generate"]
    assert p_client.requests[0]["token_ids"] == [10, 20, 30]
    assert d_client.paths == ["/inference/v1/generate"]
    assert d_client.requests[0]["stream"] is True
    assert d_client.requests[0]["token_ids"] == [10, 20, 30]
    assert d_client.timeouts[0].read == 3600
    derender_payload = render_client.derender_stream_chunk.await_args.args[1]
    assert derender_payload[f"{'chat' if api == 'v1/chat/completions' else 'completion'}_request"][request_field]
    body = json.loads(next(chunk[len(b"data: ") :] for chunk in chunks if b'"A"' in chunk))
    if api == "v1/chat/completions":
        assert body["choices"][0]["delta"]["content"] == "A"
        assert body["prompt_token_ids"] is None
        assert body["choices"][0]["token_ids"] is None
    else:
        assert body["choices"][0]["text"] == "A"
        assert "prompt_token_ids" not in body
        assert "token_ids" not in body["choices"][0]
    assert ReqState.PREFILL_END in req_info.status
    assert (
        "token-only generate and derender success request_id=root-token-only-prefill prompt_count=1 stream=true"
        in caplog.text
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api", "enable_token_only_decode"),
    [("v1/chat/completions", None), ("v1/completions", False), ("v1/messages", True)],
)
async def test_unified_pd_stream_native_decode_reuses_render_prompt_tokens(monkeypatch, api, enable_token_only_decode):
    req_info = _render_info("root-native-stream", api=api, stream=True, prompts=[10, 20, 30])
    p_client = TokenOnlyEngineClient(
        PDRole.ROLE_P, prefill_usage={"prompt_tokens": 3, "prompt_tokens_details": {"cached_tokens": 2}}
    )
    d_client = _StreamClient("decode")
    if api == "v1/messages":
        d_client = _SequenceStreamClient(
            "decode",
            [
                _StreamResponse(
                    [
                        b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":3,"output_tokens":0}}}\n\n',
                        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"A"}}\n\n',
                        b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":1}}\n\n',
                        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                    ]
                )
            ],
        )
    render_client = AsyncMock()

    response, d_client = await _run_vllm_handoff(
        monkeypatch,
        req_info,
        p_client,
        d_client=d_client,
        render_client=render_client,
        enable_token_only_decode=enable_token_only_decode,
    )
    chunks = [chunk async for chunk in response.body_iterator]

    assert p_client.paths == ["/inference/v1/generate"]
    assert p_client.requests[0]["token_ids"] == [10, 20, 30]
    assert d_client.requests[0]["stream"] is True
    if api in {"v1/chat/completions", "v1/messages"}:
        assert d_client.requests[0]["kv_transfer_params"]["prompt_token_ids"] == [10, 20, 30]
    else:
        assert d_client.requests[0]["prompt"] == [10, 20, 30]
    assert b'"A"' in b"".join(chunks)
    render_client.derender_stream_chunk.assert_not_awaited()
    if api == "v1/messages":
        assert b"event: message_stop" in b"".join(chunks)
        assert b"prompt_tokens_details" not in b"".join(chunks)
        events = [json.loads(chunk.decode().split("data: ", 1)[1]) for chunk in chunks]
        assert events[0]["message"]["usage"] == {"input_tokens": 1, "output_tokens": 0, "cache_read_input_tokens": 2}
        assert events[-2]["usage"] == {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 2}


@pytest.mark.asyncio
async def test_unified_pd_native_decode_injection_replays_tokens_and_fails_closed():
    req_info = _render_info(
        "root-native-retry",
        api="v1/completions",
        stream=True,
        prompts=[10, 20],
    )
    config = _config()
    config.render_config.enable_token_only_decode = False
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm"),
        request_manager=RequestManager(config),
    )
    attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
    router._active_retry_plan = RetryRequestPlan(
        prompt_token_ids=(10, 20, 30),
        api="v1/completions",
        remove_chat_fields=False,
        cached_output_tokens=1,
    )
    body = {"prompt": "hello"}

    assert router._inject_render_tokens_into_native_request(attempt, body)
    assert body["prompt"] == [10, 20, 30]

    with pytest.raises(EngineProtocolError, match="failed to inject Render prompt tokens"):
        router._inject_render_tokens_into_native_request(
            attempt,
            {},
            tokenized_requests=req_info.tokenized_requests * 2,
        )


@pytest.mark.asyncio
async def test_unified_pd_render_execution_mode_uses_attempt_engine_type():
    req_info = _render_info(
        "root-sglang-render-mode",
        api="v1/completions",
        stream=True,
        prompts=[10, 20],
    )
    config = _config()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(prefill_engine_type="sglang", decode_engine_type="sglang"),
        request_manager=RequestManager(config),
    )

    attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))

    assert router._render_execution_mode(attempt) is RenderExecutionMode.NATIVE_FULL
    assert attempt.render_plan is None


@pytest.mark.asyncio
async def test_unified_pd_stream_render_reschedule_stays_token_only_and_reuses_derender_state(monkeypatch):
    req_info = _render_info(
        "root-token-only-reschedule",
        api="v1/completions",
        stream=True,
        prompts=[10, 20],
    )
    config = _config()
    config.render_config.enable_token_only_decode = True
    config.exception_config.transport_max_retry = 2
    config.exception_config.reschedule_enabled = True
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm"),
        request_manager=RequestManager(config),
    )
    p_client = TokenOnlyEngineClient(PDRole.ROLE_P)
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse(
                [b'data: {"choices":[{"index":0,"token_ids":[30]}]}\n\n'],
                exc_after_chunks=httpx.ReadError("after chunk"),
            ),
            _StreamResponse([b'data: {"choices":[{"index":0,"token_ids":[31],"finish_reason":"stop"}]}\n\n']),
        ],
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
    router.set_render_client(render_client)

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        yield p_client if resource.instance.role == PDRole.ROLE_P else d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    messages = await _invoke_asgi_response(response)
    body = b"".join(message["body"] for message in messages if message["type"] == "http.response.body")

    assert messages[0]["status"] == 200
    assert [request["token_ids"] for request in p_client.requests] == [[10, 20], [10, 20, 30]]
    assert [request["token_ids"] for request in d_client.requests] == [[10, 20], [10, 20, 30]]
    assert p_client.requests[1]["sampling_params"]["max_tokens"] == 1
    assert d_client.requests[1]["sampling_params"]["max_tokens"] == 7
    first_derender, retry_derender = render_client.derender_stream_chunk.await_args_list
    assert first_derender.args[1]["stream_state"] is None
    assert retry_derender.args[1]["stream_state"] == {"step": 1}
    assert retry_derender.args[1]["prompt_token_ids"] == [10, 20]
    assert body.count(b'"text":"A"') == 1
    assert body.count(b'"text":"B"') == 1
    assert b"ReadError" not in body


@pytest.mark.asyncio
async def test_unified_pd_stream_completion_batch_uses_per_prompt_decode_timeout(monkeypatch):
    req_info = _render_info(
        "root-stream-completion-batch",
        api="v1/completions",
        stream=True,
        prompts=[[10], [20]],
    )

    class DelayedSecondPrefillClient(TokenOnlyEngineClient):
        async def post(self, path, json=None, headers=None, timeout=None):
            if json["token_ids"] == [20]:
                await asyncio.sleep(0.02)
            return await super().post(path, json=json, headers=headers, timeout=timeout)

    p_client = DelayedSecondPrefillClient(PDRole.ROLE_P)
    d_client = _StreamClient("decode")
    first_item_timeouts = []
    iter_with_timeout = UnifiedPDRouter._iter_with_first_item_timeout

    async def record_first_item_timeout(stream, timeout, *, start_event=None):
        first_item_timeouts.append(timeout)
        async for item in iter_with_timeout(stream, timeout, start_event=start_event):
            yield item

    monkeypatch.setattr(
        UnifiedPDRouter,
        "_iter_with_first_item_timeout",
        staticmethod(record_first_item_timeout),
    )
    render_client = AsyncMock()
    response, _ = await _run_vllm_handoff(
        monkeypatch,
        req_info,
        p_client,
        d_client=d_client,
        render_client=render_client,
        enable_token_only_decode=False,
    )
    _ = [chunk async for chunk in response.body_iterator]

    assert [body["token_ids"] for body in p_client.requests] == [[10], [20]]
    assert [body["prompt"] for body in d_client.requests] == [[10], [20]]
    assert [timeout.read for timeout in d_client.timeouts] == [3600, 3600]
    assert first_item_timeouts[0] < first_item_timeouts[1] - 0.01
    render_client.derender_stream_chunk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "api,source",
    [
        ("v1/chat/completions", TokenizerSource.RENDER),
        ("v1/messages", TokenizerSource.RENDER),
        ("v1/messages", TokenizerSource.LOCAL),
    ],
)
async def test_unified_pd_nonstream_native_decode_reuses_render_prompt_tokens(monkeypatch, api, source):
    req_info = _render_info("root-native-nonstream", api=api, prompts=[10, 20, 30])
    req_info.tokenized_requests[0].tokenizer_source = source
    render_client = AsyncMock()
    prefill_usage = (
        {"input_tokens": 1, "cache_read_input_tokens": 2}
        if source is TokenizerSource.LOCAL
        else {"prompt_tokens": 3, "prompt_tokens_details": {"cached_tokens": 2}}
    )
    p_client = TokenOnlyEngineClient(PDRole.ROLE_P, prefill_usage=prefill_usage)
    d_client = TokenOnlyEngineClient(
        PDRole.ROLE_D,
        native_response={
            "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": "fallback response"}}],
        },
    )

    if api == "v1/messages":
        req_info.req_data["system"] = "system"
        d_client.native_response = {
            "type": "message",
            "content": [{"type": "text", "text": "native"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 1},
        }
    response, _ = await _run_vllm_handoff(
        monkeypatch,
        req_info,
        p_client,
        d_client=d_client,
        render_client=render_client,
    )
    body = json.loads(response.body)

    assert p_client.paths == (["/inference/v1/generate"] if source is TokenizerSource.RENDER else ["/" + api])
    assert d_client.paths == ["/" + api]
    params = d_client.requests[0]["kv_transfer_params"]
    assert params["remote_host"]
    if source is TokenizerSource.RENDER:
        assert params["prompt_token_ids"] == [10, 20, 30]
    else:
        assert "prompt_token_ids" not in params
    render_client.derender.assert_not_awaited()
    if api == "v1/messages":
        assert body == {
            **d_client.native_response,
            "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 2},
        }
        assert d_client.requests[0]["system"] == "system"
        return
    assert body["choices"][0]["message"]["content"] == "fallback response"
    assert "prompt_token_ids" not in body
    assert "token_ids" not in body["choices"][0]


@pytest.mark.asyncio
async def test_unified_pd_nonstream_chat_keeps_derendered_token_id_keys(monkeypatch):
    req_info = _render_info("root-token-only-chat", prompts=[10, 20])
    render_client = AsyncMock()
    render_client.derender.return_value = {
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    }
    response, _ = await _run_vllm_handoff(
        monkeypatch,
        req_info,
        TokenOnlyEngineClient(PDRole.ROLE_P),
        d_client=TokenOnlyEngineClient(PDRole.ROLE_D),
        render_client=render_client,
        enable_token_only_decode=True,
    )

    render_client.derender.assert_awaited_once()
    body = json.loads(response.body)
    assert body["prompt_token_ids"] is None
    assert body["choices"][0]["token_ids"] is None


@pytest.mark.asyncio
async def test_unified_pd_handoff_completion_batch_builds_matching_tickets(monkeypatch):
    req_info = _render_info("root-completion-batch", api="v1/completions", prompts=[[10], [20, 21]])
    render_client = make_render_client(completion_count=2)
    p_client = TokenOnlyEngineClient(PDRole.ROLE_P)
    d_client = TokenOnlyEngineClient(
        PDRole.ROLE_D,
        native_response={"object": "text_completion", "choices": [{"index": 0, "text": "native"}]},
    )

    response, _ = await _run_vllm_handoff(
        monkeypatch,
        req_info,
        p_client,
        d_client=d_client,
        render_client=render_client,
    )

    expected_ids = ["root-completion-batch#a1#g0#p0", "root-completion-batch#a1#g0#p1"]
    assert response.status_code == 200
    assert_generate_requests(
        p_client.requests,
        request_ids=expected_ids,
        prompt_token_ids=[[10], [20, 21]],
    )
    assert [request["request_id"] for request in d_client.requests] == expected_ids
    assert [request["kv_transfer_params"]["remote_request_id"] for request in d_client.requests] == expected_ids
    assert d_client.paths == ["/v1/completions"] * 2
    assert [request["prompt"] for request in d_client.requests] == [[10], [20, 21]]
    render_client.derender.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompts", "unsupported_role"),
    [([10, 20], PDRole.ROLE_P), ([10, 20], PDRole.ROLE_D), ([[10], [20, 21]], PDRole.ROLE_P)],
    ids=["prefill", "decode", "batch-prefill"],
)
async def test_unified_pd_protected_handoff_rejects_native_fallback(monkeypatch, prompts, unsupported_role):
    req_info = _render_info("root-protected", api="v1/completions", prompts=prompts)
    p_client = TokenOnlyEngineClient(
        PDRole.ROLE_P,
        unsupported_status=404 if unsupported_role == PDRole.ROLE_P else None,
    )
    d_client = TokenOnlyEngineClient(
        PDRole.ROLE_D,
        unsupported_status=404 if unsupported_role == PDRole.ROLE_D else None,
    )

    with pytest.raises(UpstreamHTTPError) as exc_info:
        await _run_vllm_handoff(
            monkeypatch,
            req_info,
            p_client,
            d_client=d_client,
            render_client=make_render_client(completion_count=len(req_info.tokenized_requests)),
            enable_token_only_decode=True,
            image_obfuscation=True,
        )

    assert exc_info.value.status_code == 404
    assert all(path == "/inference/v1/generate" for path in p_client.paths + d_client.paths)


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


def _enable_precision_sampling(config) -> None:
    config.precision_detection_config.precision_check_enabled = True
    config.precision_detection_config.interval_seconds = 0.0
    config.precision_detection_config.logprobs_count = 3


@pytest.mark.asyncio
async def test_unified_pd_handoff_completion_batch_sampling_claims_and_injects_bodies(monkeypatch):
    """A batch admission samples one independent prompt without crossing prompt boundaries."""
    req_info = _render_info("root-batch-sampling", api="v1/completions", prompts=[[10], [20, 21]])
    render_client = make_render_client(completion_count=2)
    p_client = TokenOnlyEngineClient(PDRole.ROLE_P)

    class _LogprobDecodeClient(TokenOnlyEngineClient):
        async def post(self, path, json=None, headers=None, timeout=None):
            response = await super().post(path, json=json, headers=headers, timeout=timeout)
            if str(path).endswith("/inference/v1/generate") and response.status_code == 200:
                payload = response.json()
                payload["choices"][0]["logprobs"] = {
                    "token_logprobs": [-0.1, -0.2],
                    "top_logprobs": [
                        {"token_id:30": -0.1, "token_id:31": -0.3, "token_id:32": -0.5},
                        {"token_id:31": -0.2, "token_id:33": -0.4, "token_id:34": -0.6},
                    ],
                }
                return httpx.Response(200, json=payload, request=response.request)
            return response

    d_client = _LogprobDecodeClient(PDRole.ROLE_D)
    sampling_manager = _RecordingSamplingManager()

    config = _config()
    config.token_obfuscation_config.enable = True
    _enable_precision_sampling(config)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm"),
        request_manager=RequestManager(config),
        sampling_manager=sampling_manager,
    )
    router.set_render_client(render_client)

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        yield p_client if resource.instance.role == PDRole.ROLE_P else d_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    response = await router.handle_request()
    body = json.loads(response.body)

    # Claimed once for the whole batch against the decode instance.
    assert sampling_manager.claim_calls == [(2, sampling_manager.claim_calls[0][1])]
    # Only one independent prompt is sampled; the rest of the batch stays unchanged.
    assert len(d_client.requests) == 2
    assert d_client.requests[0]["logprobs"] == 3
    assert d_client.requests[0]["sampling_params"]["logprobs"] == 3
    assert d_client.requests[0]["return_token_ids"] is True
    assert d_client.requests[0]["return_tokens_as_token_ids"] is True
    assert "logprobs" not in d_client.requests[1]
    assert "logprobs" not in d_client.requests[1]["sampling_params"]
    # The submitted sample contains only the selected prompt's raw GenerateResponse.
    assert len(sampling_manager.samples) == 1
    sample = sampling_manager.samples[0]
    assert sample.p_instance_id == 1
    assert sample.d_instance_id == 2
    assert sample.output_token_ids == [30, 31]
    assert sample.logprobs == [-0.1, -0.2]
    # Motor-requested logprobs must not leak into the client-visible body.
    assert [choice["text"] for choice in body["choices"]] == ["result-0", "result-1"]
    assert all("logprobs" not in choice for choice in body["choices"])


@pytest.mark.asyncio
async def test_unified_pd_handoff_completion_batch_no_admission_no_injection(monkeypatch):
    """Batch token-only path without admission: decode bodies stay bare, no sample."""
    req_info = _render_info("root-batch-no-admission", api="v1/completions", prompts=[[10], [20, 21]])
    render_client = make_render_client(completion_count=2)
    p_client = TokenOnlyEngineClient(PDRole.ROLE_P)
    d_client = TokenOnlyEngineClient(PDRole.ROLE_D)
    sampling_manager = _RecordingSamplingManager(claimed=False)

    config = _config()
    config.token_obfuscation_config.enable = True
    _enable_precision_sampling(config)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=_Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm"),
        request_manager=RequestManager(config),
        sampling_manager=sampling_manager,
    )
    router.set_render_client(render_client)

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        yield p_client if resource.instance.role == PDRole.ROLE_P else d_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    response = await router.handle_request()
    body = json.loads(response.body)

    assert len(sampling_manager.claim_calls) == 1
    assert all("logprobs" not in request for request in d_client.requests)
    assert not sampling_manager.samples
    assert [choice["text"] for choice in body["choices"]] == ["result-0", "result-1"]


@pytest.mark.asyncio
async def test_unified_pd_derender_timeout_does_not_repeat_decode(monkeypatch):
    req_info = _render_info(
        "root-derender-timeout",
        api="v1/completions",
        prompts=[[10], [20]],
    )
    render_client = AsyncMock()
    render_client.derender.side_effect = RenderTimeoutError("Derender request timed out")
    d_client = TokenOnlyEngineClient(PDRole.ROLE_D)

    with pytest.raises(HTTPException) as exc_info:
        await _run_vllm_handoff(
            monkeypatch,
            req_info,
            TokenOnlyEngineClient(PDRole.ROLE_P),
            d_client=d_client,
            render_client=render_client,
            enable_token_only_decode=True,
        )

    assert exc_info.value.status_code == 504
    assert d_client.paths == ["/inference/v1/generate"] * 2
    render_client.derender.assert_awaited_once()


@pytest.mark.asyncio
async def test_unified_pd_vllm_rejects_missing_native_ticket_without_decode_or_peer_stop(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-missing-ticket",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    select_and_allocate = AsyncMock(side_effect=scheduler.select_and_allocate)
    scheduler.select_and_allocate = select_and_allocate
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _Client("prefill")
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    with pytest.raises(UpstreamHTTPError) as exc_info:
        await router.handle_request()

    assert exc_info.value.status_code == 502
    assert b"Missing kv_transfer_params" in exc_info.value.body
    assert select_and_allocate.await_count == 1
    assert len(p_client.requests) == 1
    assert d_client.requests == []
    assert scheduler.update_workload.await_count == 1
    release = scheduler.update_workload.await_args.args[0]
    assert release.role == PDRole.ROLE_P
    assert release.workload_action == WorkloadAction.RELEASE_TOKENS


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize("prefill_body", [{}, {"kv_transfer_params": None}], ids=["missing", "null"])
async def test_unified_pd_messages_missing_ticket_fails_without_retry_or_hybrid_fallback(
    monkeypatch,
    stream,
    prefill_body,
):
    """A Messages P response without a handoff ticket must never reach another inference leg."""
    req_info = RequestInfo(
        req_id="root-messages-missing-ticket",
        req_data={
            "model": "m",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": stream,
            "max_tokens": 8,
        },
        api="v1/messages",
        entry_api="v1/messages",
        req_len=10,
    )
    config = _config()
    config.exception_config.max_retry = 3
    config.exception_config.transport_max_retry = 3
    scheduler = _Scheduler(prefill_engine_type="vllm", decode_engine_type="vllm")
    scheduler.select_and_allocate = AsyncMock(side_effect=scheduler.select_and_allocate)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _HTTPErrorClient("prefill", 200, prefill_body)
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        yield p_client if resource.instance.role == PDRole.ROLE_P else d_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    for gate in (
        "_should_use_hybrid_fallback_nonstream",
        "_should_use_hybrid_fallback_stream_restart",
        "_should_use_hybrid_fallback_stream_resume",
    ):
        monkeypatch.setattr(router, gate, AsyncMock(return_value=True))
    build_hybrid = MagicMock(side_effect=RuntimeError("Unexpected hybrid fallback"))
    monkeypatch.setattr(router, "_build_hybrid_fallback_router", build_hybrid)

    if stream:
        response = await router.handle_request()
        messages = await asyncio.wait_for(_invoke_asgi_response(response), timeout=5)
        assert messages[0]["status"] == 502
    else:
        with pytest.raises(UpstreamHTTPError) as exc_info:
            await router.handle_request()
        assert exc_info.value.status_code == 502

    build_hybrid.assert_not_called()
    assert len(p_client.requests) == 1
    assert d_client.requests == []
    scheduler.select_and_allocate.assert_awaited_once()
    assert scheduler.select_and_allocate.await_args.args[0] == PDRole.ROLE_P
    scheduler.update_workload.assert_awaited_once()
    release = scheduler.update_workload.await_args.args[0]
    assert release.role == PDRole.ROLE_P
    assert release.workload_action == WorkloadAction.RELEASE_TOKENS


@pytest.mark.asyncio
async def test_unified_pd_vllm_strips_native_internal_fields_from_nonstream_response(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-native-strip",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _NativeHandoffPrefillClient("prefill")

    class _DecodeClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            self.requests.append(json)
            self.headers.append(headers or {})
            request = httpx.Request("POST", path, headers=headers or {}, json=json)
            return httpx.Response(
                status_code=200,
                json={
                    "choices": [{"text": "ok", "index": 0}],
                    "kv_transfer_params": {"remote_host": "10.0.0.1"},
                },
                request=request,
            )

    d_client = _DecodeClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    body = json.loads(response.body)

    assert body["choices"][0]["text"] == "ok"
    assert "kv_transfer_params" not in body
    assert d_client.requests[0]["kv_transfer_params"]["remote_host"] == "10.0.0.1"


@pytest.mark.asyncio
@pytest.mark.parametrize("client_return_token_ids", [False, True])
async def test_unified_pd_vllm_native_handoff_preserves_chat_output_budget_and_shape(
    monkeypatch,
    client_return_token_ids,
):
    req_info = RequestInfo(
        req_id="root-native-chat",
        req_data={
            "model": "m",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": False,
            "max_completion_tokens": 6,
            "return_token_ids": client_return_token_ids,
        },
        api="v1/chat/completions",
        entry_api="v1/chat/completions",
        req_len=10,
        client_expects_token_ids=client_return_token_ids,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _NativeHandoffPrefillClient("prefill")

    class _CompletionDecodeClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            self.requests.append(json)
            self.headers.append(headers or {})
            request = httpx.Request("POST", path, headers=headers or {}, json=json)
            return httpx.Response(
                status_code=200,
                json={
                    "object": "text_completion",
                    "choices": [{"text": "ok", "index": 0, "finish_reason": "stop", "token_ids": [3]}],
                    "prompt_token_ids": [1, 2],
                },
                request=request,
            )

    d_client = _CompletionDecodeClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    body = json.loads(response.body)

    assert p_client.requests[0]["max_tokens"] == 1
    assert p_client.requests[0]["max_completion_tokens"] == 1
    assert d_client.requests[0]["max_completion_tokens"] == 6
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "ok"}
    assert body["prompt_token_ids"] == ([1, 2] if client_return_token_ids else None)
    assert body["choices"][0]["token_ids"] == ([3] if client_return_token_ids else None)


@pytest.mark.asyncio
async def test_unified_pd_vllm_strips_native_internal_fields_from_stream_response(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-native-stream-strip",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _NativeHandoffPrefillClient("prefill")
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse(
                [(b'data: {"choices":[{"text":"A","index":0}],"kv_transfer_params":{"remote_host":"10.0.0.1"}}\n\n')]
            )
        ],
    )

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]

    assert len(chunks) == 1
    assert b'"text":"A"' in chunks[0]
    assert b"kv_transfer_params" not in chunks[0]


@pytest.mark.asyncio
async def test_unified_pd_handoff_registers_decode_canceller_after_client_open(
    monkeypatch,
):
    # Regression: the late-allocated decode canceller must be registered only after the
    # decode client is opened, because HTTPClientPool.register_canceller is a no-op until
    # the client exists in the pool.
    req_info = RequestInfo(
        req_id="root-handoff-canceller-order",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )

    events = []
    original_register = AttemptContext.register_decode_canceller

    def _register_decode_canceller(self):
        events.append("register_decode_canceller")
        return original_register(self)

    monkeypatch.setattr(AttemptContext, "register_decode_canceller", _register_decode_canceller)

    p_client = _NativeHandoffPrefillClient("prefill")
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            events.append("decode_client_open")
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    await router.handle_request()

    assert events.count("register_decode_canceller") == 1
    assert events.index("decode_client_open") < events.index("register_decode_canceller")


@pytest.mark.asyncio
async def test_unified_pd_nonretryable_upstream_error_is_not_retried(monkeypatch):
    req_info = RequestInfo(
        req_id="root-reject",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    config.exception_config.transport_max_retry = 3
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _HTTPErrorClient(
        "prefill",
        400,
        {"error": {"message": "prompt exceeds maximum context length", "code": 400}},
    )
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    with pytest.raises(UpstreamHTTPError) as exc_info:
        await router.handle_request()

    assert exc_info.value.status_code == 400
    assert len(p_client.requests) == 1
    assert len(d_client.requests) == 1


@pytest.mark.asyncio
async def test_unified_pd_stream_prefill_rejection_is_returned_before_first_decode_token(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-reject",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    config.exception_config.transport_max_retry = 3
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    error_body = {"error": {"message": "prompt exceeds maximum context length", "code": 400}}
    decode_chunk_received = asyncio.Event()
    p_client = _DelayedHTTPErrorClient("prefill", 400, error_body, decode_chunk_received)
    d_client = _SignallingStreamClient("decode", decode_chunk_received)
    processed_chunks = []

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr(
        router.rescheduler,
        "process_stream_chunk",
        lambda chunk, **_kwargs: processed_chunks.append(chunk) or chunk,
    )

    response = await router.handle_request()
    messages = await asyncio.wait_for(_invoke_asgi_response(response), timeout=1)

    assert messages[0]["status"] == 400
    assert json.loads(messages[1]["body"]) == error_body
    assert processed_chunks == []
    assert len(p_client.requests) == 1
    assert len(d_client.requests) == 1


@pytest.mark.asyncio
async def test_unified_pd_sglang_uses_native_bootstrap_concurrently(monkeypatch):
    req_info = RequestInfo(
        req_id="root-cpcd-sglang",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="sglang",
        decode_engine_type="sglang",
        prefill_bootstrap_port=8998,
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _NativeSglangPrefillClient("prefill")
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    await router.handle_request()

    assert len(p_client.requests) == 1
    assert len(d_client.requests) == 1
    p_request = p_client.requests[0]
    d_request = d_client.requests[0]
    assert "_motor_dispatch" not in p_request
    assert "_motor_dispatch" not in d_request
    assert "_motor_prefill_result" not in d_request
    assert p_request["rid"] == d_request["rid"] == "root-cpcd-sglang#a1"
    for request in (p_request, d_request):
        assert request["bootstrap_host"] == "127.0.0.1"
        assert request["bootstrap_port"] == 8998
    assert p_request["bootstrap_room"] == d_request["bootstrap_room"]
    assert p_client.headers[0]["X-Request-Id"] == "root-cpcd-sglang#a1"
    assert d_client.headers[0]["X-Request-Id"] == "root-cpcd-sglang#a1"
    assert scheduler.update_workload.await_count == 2


@pytest.mark.asyncio
async def test_unified_pd_sglang_rejects_missing_bootstrap_port_before_dispatch(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-sglang-no-port",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="sglang",
        decode_engine_type="sglang",
    )
    next(iter(next(iter(scheduler.p.endpoints.values())).values())).bootstrap_port = None
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _NativeSglangPrefillClient("prefill")
    d_client = _Client("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    with pytest.raises(EngineProtocolError, match="bootstrap port"):
        await router.handle_request()

    assert p_client.requests == []
    assert d_client.requests == []
    assert scheduler.update_workload.await_count == 2


@pytest.mark.asyncio
async def test_unified_pd_sglang_rejects_mixed_engine_pair_without_dispatch(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-sglang-mixed",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="sglang",
        decode_engine_type="vllm",
        prefill_bootstrap_port=8998,
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    with pytest.raises(HTTPException) as exc_info:
        await router.handle_request()

    assert exc_info.value.status_code == 503
    assert "engine_type=sglang" in exc_info.value.detail
    assert scheduler.update_workload.await_count == 1


@pytest.mark.asyncio
async def test_unified_pd_sglang_decode_failure_cancels_prefill_without_peer_stop(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-sglang-cancel",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="sglang",
        decode_engine_type="sglang",
        prefill_bootstrap_port=8998,
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    prefill_started = asyncio.Event()
    prefill_cancelled = asyncio.Event()

    class _BlockingPrefillClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            if str(path).rstrip("/").endswith("abort_request"):
                return await super().post(path, json=json, headers=headers, timeout=timeout)
            self.requests.append(json)
            self.headers.append(headers or {})
            prefill_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                prefill_cancelled.set()

    class _FailingDecodeClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            if str(path).rstrip("/").endswith("abort_request"):
                return await super().post(path, json=json, headers=headers, timeout=timeout)
            self.requests.append(json)
            self.headers.append(headers or {})
            await prefill_started.wait()
            raise httpx.ConnectError("decode down")

    p_client = _BlockingPrefillClient("prefill")
    d_client = _FailingDecodeClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    with pytest.raises(httpx.ConnectError, match="decode down"):
        await router.handle_request()

    await asyncio.wait_for(prefill_cancelled.wait(), timeout=1)
    assert p_client.requests[0]["bootstrap_room"] == d_client.requests[0]["bootstrap_room"]
    assert p_client.abort_requests == [{"rid": "root-sglang-cancel#a1"}]
    assert d_client.abort_requests == [{"rid": "root-sglang-cancel#a1"}]
    assert scheduler.update_workload.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("abort_failure", [503, "connection", "timeout", "unexpected"])
async def test_sglang_abort_failure_preserves_original_error_and_releases_both_legs(monkeypatch, abort_failure):
    """Native stop is best effort: an abort failure cannot leak tasks or mask Decode's error."""
    req_info = RequestInfo(
        req_id="root-abort-failure",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    scheduler = _Scheduler()
    router = UnifiedPDRouter(req_info, config, scheduler=scheduler, request_manager=RequestManager(config))
    prefill_started = asyncio.Event()
    prefill_cancelled = asyncio.Event()
    original_error = httpx.ConnectError("original decode failure")

    class FailingAbortClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            normalized_path = str(path).rstrip("/")
            if normalized_path.endswith("abort_request"):
                self.abort_requests.append((json, timeout))
                if abort_failure == "connection":
                    raise httpx.ConnectError("abort connection refused")
                if abort_failure == "timeout":
                    raise TimeoutError("abort timed out")
                if abort_failure == "unexpected":
                    raise ValueError("invalid abort response")
                return httpx.Response(abort_failure, request=httpx.Request("POST", "http://engine/abort_request"))
            assert normalized_path.endswith("v1/completions"), f"Unexpected request path: {path}"
            if self.name == "prefill":
                prefill_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    prefill_cancelled.set()
            await prefill_started.wait()
            raise original_error

    p_client = FailingAbortClient("prefill")
    d_client = FailingAbortClient("decode")

    @asynccontextmanager
    async def client_for(resource):
        yield p_client if resource.instance.role == PDRole.ROLE_P else d_client

    monkeypatch.setattr(router, "_client_for", client_for)
    with pytest.raises(httpx.ConnectError) as exc_info:
        await asyncio.wait_for(router.handle_request(), timeout=2)

    assert exc_info.value is original_error
    assert prefill_cancelled.is_set()
    expected_abort = [({"rid": "root-abort-failure#a1"}, 1.0)]
    assert p_client.abort_requests == expected_abort
    assert d_client.abort_requests == expected_abort
    assert scheduler.update_workload.await_count == 2
    assert not router._release_inflight


@pytest.mark.asyncio
async def test_unified_pd_sglang_retry_uses_new_matched_bootstrap_room(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-sglang-retry",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="sglang",
        decode_engine_type="sglang",
        prefill_bootstrap_port=8998,
    )
    config = _config()
    config.exception_config.transport_max_retry = 2
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _NativeSglangPrefillClient("prefill")

    class _FailOnceDecodeClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            if str(path).rstrip("/").endswith("abort_request"):
                return await super().post(path, json=json, headers=headers, timeout=timeout)
            self.requests.append(json)
            self.headers.append(headers or {})
            if len(self.requests) == 1:
                raise httpx.ConnectError("retry decode")
            request = httpx.Request("POST", path, headers=headers or {}, json=json)
            return httpx.Response(
                status_code=200,
                json={"choices": [{"text": "ok", "index": 0}]},
                request=request,
            )

    d_client = _FailOnceDecodeClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()

    assert json.loads(response.body)["choices"][0]["text"] == "ok"
    assert len(p_client.requests) == len(d_client.requests) == 2
    for attempt_seq, (p_request, d_request) in enumerate(
        zip(p_client.requests, d_client.requests, strict=True),
        start=1,
    ):
        assert p_request["rid"] == d_request["rid"] == f"root-sglang-retry#a{attempt_seq}"
        assert p_request["bootstrap_room"] == d_request["bootstrap_room"]
    assert p_client.requests[0]["bootstrap_room"] != p_client.requests[1]["bootstrap_room"]


@pytest.mark.asyncio
async def test_unified_pd_sglang_chat_stream_uses_native_fields_and_strips_them(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-sglang-chat-stream",
        req_data={
            "model": "m",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
            "max_completion_tokens": 6,
        },
        api="v1/chat/completions",
        entry_api="v1/chat/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="sglang",
        decode_engine_type="sglang",
        prefill_bootstrap_port=8998,
    )
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _NativeSglangPrefillClient("prefill")
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse(
                [
                    (
                        b'data: {"choices":[{"delta":{"content":"A"},"index":0}],'
                        b'"bootstrap_host":"127.0.0.1","bootstrap_port":8998,'
                        b'"bootstrap_room":123}\n\n'
                    )
                ]
            )
        ],
    )

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]

    assert len(chunks) == 1
    assert b'"content":"A"' in chunks[0]
    assert b"bootstrap_" not in chunks[0]
    assert p_client.requests[0]["stream"] is False
    assert d_client.requests[0]["stream"] is True
    for request in (p_client.requests[0], d_client.requests[0]):
        assert request["max_completion_tokens"] == 6
        assert "_motor_dispatch" not in request
    assert p_client.requests[0]["bootstrap_room"] == d_client.requests[0]["bootstrap_room"]


@pytest.mark.asyncio
async def test_unified_pd_release_rpc_survives_waiter_cancellation():
    req_info = RequestInfo(
        req_id="root-release-shield",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    update_started = asyncio.Event()
    allow_update = asyncio.Event()
    update_done = asyncio.Event()

    async def _update_workload(params):
        update_started.set()
        await allow_update.wait()
        update_done.set()
        return True

    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        release_task = asyncio.create_task(
            router._release_attempt_resource(
                attempt.prefill_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
            )
        )
        await asyncio.wait_for(update_started.wait(), timeout=1)
        release_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await release_task

        duplicate = await router._release_attempt_resource(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
            wait=False,
        )
        assert duplicate is True
        assert scheduler.update_workload.await_count == 1

        allow_update.set()
        await asyncio.wait_for(update_done.wait(), timeout=1)
        await router._drain_release_tasks()
        assert attempt.release_flags.prefill_tokens
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_release_inflight_deduplicates_same_action():
    req_info = RequestInfo(
        req_id="root-release-dedupe",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    update_started = asyncio.Event()
    allow_update = asyncio.Event()

    async def _update_workload(params):
        update_started.set()
        await allow_update.wait()
        return True

    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        first = await router._release_attempt_resource(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
            wait=False,
        )
        await asyncio.wait_for(update_started.wait(), timeout=1)
        second = await router._release_attempt_resource(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
            wait=False,
        )

        assert first is True
        assert second is True
        assert scheduler.update_workload.await_count == 1

        allow_update.set()
        await router._drain_release_tasks()

        assert scheduler.update_workload.await_count == 1
        assert attempt.release_flags.prefill_tokens
        assert not router._release_inflight
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_release_finalize_failure_still_marks_released_and_is_not_resent():
    """A finalize_release failure after a successful scheduler ACK must not leave the release
    re-sendable, or a later re-enqueue would resend (double-subtract) the same delta.
    """
    req_info = RequestInfo(
        req_id="root-release-finalize-failure",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        with patch.object(
            router._workload_action_handler,
            "finalize_release",
            AsyncMock(side_effect=RuntimeError("finalize boom")),
        ):
            submitted = await router._release_attempt_resource(
                attempt.prefill_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
                wait=False,
            )
            assert submitted is True
            await router._drain_release_tasks()

        assert scheduler.update_workload.await_count == 1
        assert attempt.release_flags.prefill_tokens  # marked despite finalize failing

        # A later re-enqueue must short-circuit as already-marked and not call the scheduler again.
        second = await router._release_attempt_resource(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
            wait=False,
        )
        assert second is False
        assert scheduler.update_workload.await_count == 1
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_release_carries_stable_operation_id():
    """Release RPCs carry a deterministic operation_id keyed on (request, attempt, endpoint, action)
    so a retried release is de-duplicated scheduler-side instead of double-applied (which would drive
    the load ledger negative).
    """
    req_info = RequestInfo(
        req_id="root-op-id",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    router = UnifiedPDRouter(req_info, config, scheduler=scheduler, request_manager=request_manager)

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        resource = attempt.prefill_resource
        item = await router._prepare_release_work_item(
            resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt=attempt,
        )
        assert item is not None
        op_id = item.params.operation_id
        assert op_id  # set (was previously None, disabling the scheduler-side dedup)
        assert str(req_info.req_id) in op_id
        assert str(resource.instance.id) in op_id
        assert str(resource.endpoint.id) in op_id
        assert WorkloadAction.RELEASE_TOKENS.value in op_id
        # A different endpoint on the same attempt must get a different id.
        item_decode = await router._prepare_release_work_item(
            attempt.decode_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt=attempt,
        )
        assert item_decode is not None
        assert item_decode.params.operation_id != op_id
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_release_retry_reuses_same_operation_id():
    """A failed release RPC is retried with the SAME operation_id, so the scheduler dedups the retry
    rather than applying the delta twice.
    """
    req_info = RequestInfo(
        req_id="root-op-id-retry",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    seen = []

    async def _update_workload(params):
        seen.append(params.operation_id)
        return len(seen) >= 2  # fail the first send, succeed the retry

    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(req_info, config, scheduler=scheduler, request_manager=request_manager)

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        ok = await router._release_attempt_resource(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        assert ok is True
        assert len(seen) == 2  # one retry happened
        assert seen[0] and seen[0] == seen[1]  # same non-empty operation_id across the retry
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_background_release_uses_single_tracked_task():
    req_info = RequestInfo(
        req_id="root-release-background-single-task",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    update_started = asyncio.Event()
    allow_update = asyncio.Event()

    async def _update_workload(params):
        update_started.set()
        await allow_update.wait()
        return True

    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        router._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        await asyncio.wait_for(update_started.wait(), timeout=1)

        assert len(router._release_records) == 1
        assert sum(record.item is not None for record in router._release_records.values()) == 1
        assert scheduler.update_workload.await_count == 1

        router._submit_release_attempt_resource_background(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
        )
        assert len(router._release_records) == 1
        assert scheduler.update_workload.await_count == 1

        allow_update.set()
        await router._drain_release_tasks()

        assert not router._release_records
        assert not router._release_inflight
        assert attempt.release_flags.prefill_tokens
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_release_failure_keeps_local_release_and_is_drained(caplog):
    req_info = RequestInfo(
        req_id="root-release-failure",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    scheduler.update_workload = AsyncMock(return_value=False)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        original = await request_manager.get_req_attempt_workload(
            req_info.req_id,
            attempt.attempt_seq,
            PDRole.ROLE_P,
        )
        assert original is not None
        original_active_tokens = original.active_tokens

        with caplog.at_level(logging.DEBUG, logger=_ROUTER_LOGGER):
            submitted = await router._release_attempt_resource(
                attempt.prefill_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
                wait=False,
            )
            assert submitted is True
            await router._drain_release_tasks()

            current = await request_manager.get_req_attempt_workload(
                req_info.req_id,
                attempt.attempt_seq,
                PDRole.ROLE_P,
            )
            assert current is not None
            assert current.active_tokens == original_active_tokens
            assert not attempt.release_flags.prefill_tokens
            assert scheduler.update_workload.await_count == 3
            assert "Release workload background task failed" in caplog.text
            assert "Release workload rolled back locally" not in caplog.text
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_release_cancel_propagates_and_cleans_tracking(caplog):
    req_info = RequestInfo(
        req_id="root-release-cancel-propagates",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()

    async def _cancelled_update(_params):
        raise asyncio.CancelledError

    scheduler.update_workload = AsyncMock(side_effect=_cancelled_update)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        with caplog.at_level(logging.DEBUG, logger=_ROUTER_LOGGER):
            with pytest.raises(asyncio.CancelledError):
                await router._release_attempt_resource(
                    attempt.prefill_resource,
                    attempt.attempt_seq,
                    WorkloadAction.RELEASE_TOKENS,
                    attempt,
                )

            assert scheduler.update_workload.await_count == 1
            assert not attempt.release_flags.prefill_tokens
            assert not router._release_records
            assert not router._release_inflight
            assert "Release workload task cancelled stage=release_p_tokens" in caplog.text
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_background_release_cancel_is_logged_and_drained(caplog):
    req_info = RequestInfo(
        req_id="root-release-background-cancel",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()

    async def _cancelled_update(_params):
        raise asyncio.CancelledError

    scheduler.update_workload = AsyncMock(side_effect=_cancelled_update)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        with caplog.at_level(logging.DEBUG, logger=_ROUTER_LOGGER):
            submitted = await router._release_attempt_resource(
                attempt.prefill_resource,
                attempt.attempt_seq,
                WorkloadAction.RELEASE_TOKENS,
                attempt,
                wait=False,
            )
            assert submitted is True

            await router._drain_release_tasks()

            assert scheduler.update_workload.await_count == 1
            assert not attempt.release_flags.prefill_tokens
            assert not router._release_records
            assert not router._release_inflight
            assert "Release workload background task cancelled stage=release_p_tokens" in caplog.text
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_drain_double_cancel_keeps_release_cleanup():
    req_info = RequestInfo(
        req_id="root-release-drain-double-cancel",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    update_started = asyncio.Event()
    allow_update = asyncio.Event()
    update_done = asyncio.Event()

    async def _update_workload(_params):
        update_started.set()
        await allow_update.wait()
        update_done.set()
        return True

    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))
        submitted = await router._release_attempt_resource(
            attempt.prefill_resource,
            attempt.attempt_seq,
            WorkloadAction.RELEASE_TOKENS,
            attempt,
            wait=False,
        )
        assert submitted is True
        await asyncio.wait_for(update_started.wait(), timeout=1)

        drain_task = asyncio.create_task(router._drain_release_tasks())
        await asyncio.sleep(0)
        drain_task.cancel()
        drain_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await drain_task

        assert router._release_records

        allow_update.set()
        await asyncio.wait_for(update_done.wait(), timeout=1)
        for _ in range(20):
            if not router._release_records:
                break
            await asyncio.sleep(0)

        assert scheduler.update_workload.await_count == 1
        assert attempt.release_flags.prefill_tokens
        assert not router._release_records
        assert not router._release_inflight
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_bootstrap_stream_tail_release_survives_iterator_cancellation(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-tail-cancel",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    release_started = asyncio.Event()
    allow_release = asyncio.Event()

    async def _update_workload(params):
        release_started.set()
        await allow_release.wait()
        return True

    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_client = _Client("prefill")
    d_client = _StreamClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    chunks = []
    first_chunk_seen = asyncio.Event()

    async def _consume_response():
        chunks.append(await anext(response.body_iterator))
        first_chunk_seen.set()
        await anext(response.body_iterator)

    consumer_task = asyncio.create_task(_consume_response())
    await asyncio.wait_for(first_chunk_seen.wait(), timeout=1)
    assert chunks == [b'data: {"choices":[{"delta":{"content":"A"},"index":0}]}\n\n']
    await asyncio.wait_for(release_started.wait(), timeout=1)
    for _ in range(20):
        if len(router._release_records) == 2:
            break
        await asyncio.sleep(0)
    assert len(router._release_records) == 2

    consumer_task.cancel()
    allow_release.set()
    with pytest.raises((asyncio.CancelledError, StopAsyncIteration)):
        await consumer_task

    await router._drain_release_tasks()

    assert scheduler.update_workload.await_count == 2
    assert not router._release_records


@pytest.mark.asyncio
async def test_unified_pd_handoff_stream_yields_before_prefill_token_release_finishes(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-handoff-token-background",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    token_release_compute_started = asyncio.Event()
    allow_token_release_compute = asyncio.Event()
    token_release_started = asyncio.Event()
    allow_token_release = asyncio.Event()
    token_release_done = asyncio.Event()
    d_selected = asyncio.Event()
    select_and_allocate = scheduler.select_and_allocate

    async def _select_and_allocate(role, req_info, **kwargs):
        result = await select_and_allocate(role, req_info, **kwargs)
        if role == PDRole.ROLE_D:
            d_selected.set()
        return result

    async def _update_workload(params):
        if params.role == PDRole.ROLE_P and params.workload_action == WorkloadAction.RELEASE_TOKENS:
            token_release_started.set()
            await allow_token_release.wait()
            token_release_done.set()
        return True

    scheduler.select_and_allocate = AsyncMock(side_effect=_select_and_allocate)
    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    compute_and_update = router._workload_action_handler.compute_and_update

    async def _compute_and_update(resource, req_id, action, req_info_arg, **kwargs):
        if resource.instance.role == PDRole.ROLE_P and action == WorkloadAction.RELEASE_TOKENS:
            token_release_compute_started.set()
            await allow_token_release_compute.wait()
        return await compute_and_update(resource, req_id, action, req_info_arg, **kwargs)

    monkeypatch.setattr(router._workload_action_handler, "compute_and_update", _compute_and_update)
    p_client = _NativeHandoffPrefillClient("prefill")
    d_client = _StreamClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    first_chunk_task = asyncio.create_task(anext(response.body_iterator))

    await asyncio.wait_for(token_release_compute_started.wait(), timeout=1)
    await asyncio.wait_for(d_selected.wait(), timeout=1)
    assert not token_release_started.is_set()
    assert not token_release_done.is_set()

    allow_token_release_compute.set()
    await asyncio.wait_for(token_release_started.wait(), timeout=1)
    allow_token_release.set()
    first_chunk = await asyncio.wait_for(first_chunk_task, timeout=1)
    assert first_chunk == b'data: {"choices":[{"delta":{"content":"A"},"index":0}]}\n\n'
    await asyncio.wait_for(token_release_done.wait(), timeout=1)
    await response.body_iterator.aclose()
    await router._drain_release_tasks()


@pytest.mark.asyncio
async def test_unified_pd_stream_dispatches_context_and_yields_visible_chunk(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    config = _config()
    config.exception_config.decode_first_token_timeout = 123
    config.exception_config.infer_timeout = 456
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _Client("prefill")
    d_client = _StreamClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks == [b'data: {"choices":[{"delta":{"content":"A"},"index":0}]}\n\n']
    assert len(p_client.requests) == 1
    assert len(d_client.requests) == 1
    assert d_client.timeouts[0].read == 456
    assert d_client.requests[0]["rid"] == p_client.requests[0]["rid"]
    assert p_client.requests[0]["bootstrap_room"] == d_client.requests[0]["bootstrap_room"]
    assert scheduler.update_workload.await_count == 2
    assert ReqState.PREFILL_END in req_info.status


@pytest.mark.asyncio
async def test_unified_pd_bootstrap_stream_prefill_release_does_not_block_first_chunk(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-bootstrap-prefill-release-background",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    p_token_compute_started = asyncio.Event()
    allow_p_release_compute = asyncio.Event()
    p_token_rpc_done = asyncio.Event()
    compute_and_update = router._workload_action_handler.compute_and_update

    async def _compute_and_update(resource, req_id, action, req_info_arg, **kwargs):
        if resource.instance.role == PDRole.ROLE_P and action == WorkloadAction.RELEASE_TOKENS:
            p_token_compute_started.set()
            await allow_p_release_compute.wait()
        return await compute_and_update(resource, req_id, action, req_info_arg, **kwargs)

    async def _update_workload(params):
        if params.role == PDRole.ROLE_P and params.workload_action == WorkloadAction.RELEASE_TOKENS:
            p_token_rpc_done.set()
        return True

    monkeypatch.setattr(router._workload_action_handler, "compute_and_update", _compute_and_update)
    scheduler.update_workload = AsyncMock(side_effect=_update_workload)
    p_client = _Client("prefill")
    d_client = _StreamClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    first_chunk = await asyncio.wait_for(anext(response.body_iterator), timeout=1)

    assert first_chunk == b'data: {"choices":[{"delta":{"content":"A"},"index":0}]}\n\n'
    await asyncio.wait_for(p_token_compute_started.wait(), timeout=1)
    assert not p_token_rpc_done.is_set()

    allow_p_release_compute.set()
    await response.body_iterator.aclose()
    await router._drain_release_tasks()
    await asyncio.wait_for(p_token_rpc_done.wait(), timeout=1)


@pytest.mark.asyncio
async def test_unified_pd_bootstrap_nonstream_holds_prefill_tokens_until_decode_finishes(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-bootstrap-nonstream-prefill-release",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/chat/completions",
        entry_api="v1/chat/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        _config(),
        scheduler=scheduler,
        request_manager=RequestManager(_config()),
    )
    allow_decode = asyncio.Event()
    decode_started = asyncio.Event()
    p_token_compute_started = asyncio.Event()
    allow_p_release_compute = asyncio.Event()
    compute_and_update = router._workload_action_handler.compute_and_update

    class _DelayedDecodeClient(_Client):
        async def post(self, path, json=None, headers=None, timeout=None):
            self.requests.append(json)
            self.headers.append(headers or {})
            decode_started.set()
            await allow_decode.wait()
            request = httpx.Request("POST", path, headers=headers or {}, json=json)
            return httpx.Response(
                status_code=200,
                json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
                request=request,
            )

    async def _compute_and_update(resource, req_id, action, req_info_arg, **kwargs):
        if resource.instance.role == PDRole.ROLE_P and action == WorkloadAction.RELEASE_TOKENS:
            p_token_compute_started.set()
            await allow_p_release_compute.wait()
        return await compute_and_update(resource, req_id, action, req_info_arg, **kwargs)

    monkeypatch.setattr(router._workload_action_handler, "compute_and_update", _compute_and_update)
    p_client = _Client("prefill")
    d_client = _DelayedDecodeClient("decode")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response_task = asyncio.create_task(router.handle_request())
    await asyncio.wait_for(decode_started.wait(), timeout=1)
    assert not p_token_compute_started.is_set()
    assert not response_task.done()

    allow_decode.set()
    await asyncio.wait_for(p_token_compute_started.wait(), timeout=1)
    assert not response_task.done()

    allow_p_release_compute.set()
    response = await asyncio.wait_for(response_task, timeout=1)

    assert json.loads(response.body)["choices"][0]["message"]["content"] == "ok"


@pytest.mark.asyncio
async def test_unified_pd_client_disconnect_cancels_tasks_and_releases_resources(monkeypatch):
    req_info = RequestInfo(
        req_id="root-stream-disconnect",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    config.exception_config.transport_max_retry = 3
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _Client("prefill")
    d_response = _BlockingStreamResponse()
    d_client = _BlockingStreamClient("decode", d_response)
    attempts = []
    original_create_attempt = router._create_attempt

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    async def _create_attempt(session):
        attempt = await original_create_attempt(session)
        attempts.append(attempt)
        return attempt

    async def receive():
        await d_response.started.wait()
        return {"type": "http.disconnect"}

    async def send(_message):
        return None

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr(router, "_create_attempt", _create_attempt)

    response = await router.handle_request()
    await asyncio.wait_for(response(_asgi_scope(), receive, send), timeout=1)

    assert len(attempts) == 1
    attempt = attempts[0]
    await asyncio.wait_for(d_response.closed.wait(), timeout=1)
    assert attempt.state == AttemptState.STOPPED
    assert attempt.prefill_task.done()
    assert attempt.decode_task.done()
    assert scheduler.update_workload.await_count == 2
    assert not any(
        task.get_name() == "unified-pd-queue-root-stream-disconnect-a1" and not task.done()
        for task in asyncio.all_tasks()
    )


@pytest.mark.asyncio
async def test_unified_pd_stop_attempt_drains_release_failures(monkeypatch, caplog):
    req_info = RequestInfo(
        req_id="root-stop-drain-release-failure",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    request_manager = RequestManager(config)
    scheduler = _Scheduler()
    scheduler.update_workload = AsyncMock(return_value=False)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=request_manager,
    )

    await request_manager.add_req_info(req_info)
    try:
        attempt = await router._create_attempt(PDDispatchSession(req_info.req_id))

        with caplog.at_level(logging.DEBUG, logger=_ROUTER_LOGGER):
            await router._stop_attempt(attempt, AttemptStopReason.CLIENT_DISCONNECT)

            assert attempt.state == AttemptState.STOPPED
            assert scheduler.update_workload.await_count == 6
            assert "Release workload background task failed stage=release_p_tokens" in caplog.text
            assert "Release workload background task failed stage=release_d_tokens" in caplog.text
            assert not router._release_records
            assert not router._release_inflight
    finally:
        await request_manager.del_req_info(req_info.req_id)


@pytest.mark.asyncio
async def test_unified_pd_send_failure_closes_decode_and_releases_resources(monkeypatch):
    req_info = RequestInfo(
        req_id="root-stream-send-failure",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _Client("prefill")
    d_response = _BlockingStreamResponse(
        chunk=b'data: {"choices":[{"text":"A","index":0}]}\n\n',
    )
    d_client = _BlockingStreamClient("decode", d_response)
    attempts = []
    original_create_attempt = router._create_attempt

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    async def _create_attempt(session):
        attempt = await original_create_attempt(session)
        attempts.append(attempt)
        return attempt

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            raise OSError("client socket closed")

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr(router, "_create_attempt", _create_attempt)

    response = await router.handle_request()
    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(response(_asgi_scope(), _never_disconnect, send), timeout=1)

    assert len(attempts) == 1
    attempt = attempts[0]
    await asyncio.wait_for(d_response.closed.wait(), timeout=1)
    assert attempt.state == AttemptState.STOPPED
    assert attempt.prefill_task.done()
    assert attempt.decode_task.done()
    assert scheduler.update_workload.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "requests_ids", "engine_fields", "expected_fields"),
    [
        ("vllm", False, {"token_ids": [30]}, {"token_ids": None}),
        ("vllm", True, {"token_ids": [30]}, {"token_ids": [30]}),
        ("vllm", False, {"token_ids": None}, {"token_ids": None}),
        ("vllm", False, {}, {}),
        ("vllm", True, {}, {}),
        ("sglang", False, {"token_ids": [30]}, {}),
        ("sglang", True, {"token_ids": [30]}, {}),
    ],
)
async def test_unified_pd_rescheduled_chat_stream_token_ids(engine, requests_ids, engine_fields, expected_fields):
    req = RequestInfo(
        req_id="chat-retry",
        req_data={"prompt": [10, 20], "stream": True},
        api="v1/completions",
        entry_api="v1/chat/completions",
        req_len=2,
        client_expects_chat_shape=True,
        client_expects_token_ids=requests_ids,
    )
    config = _config()
    config.exception_config.reschedule_enabled = True
    scheduler = _Scheduler(decode_engine_type=engine)
    router = UnifiedPDRouter(req, config, scheduler=scheduler, request_manager=RequestManager(config))
    router.rescheduler.is_rescheduling = True
    attempt = PDDispatchSession(req.req_id).new_attempt(None, ScheduledResource(instance=scheduler.d), config)

    choice = {"index": 0, "text": "hello", **engine_fields}
    payload = json.dumps({"object": "text_completion", "choices": [choice]}).encode()
    queue = asyncio.Queue()
    queue.put_nowait(b"data: " + payload + b"\n\n")
    terminal = asyncio.get_running_loop().create_future()
    terminal.set_result(("done", None))

    [chunk] = [item async for item in router._iter_stream_decode_queue(attempt, queue, terminal, {})]
    frame = json.loads(chunk.removeprefix(b"data: "))
    assert frame["object"] == "chat.completion.chunk"
    assert frame["choices"] == [{"index": 0, "delta": {"role": "assistant", "content": "hello"}, **expected_fields}]
    assert req.cached_token_ids == (engine_fields.get("token_ids") or [])


@pytest.mark.asyncio
async def test_unified_pd_stream_error_after_visible_chunk_reschedules_with_token_replay(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-reschedule",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    config = _config()
    config.exception_config.transport_max_retry = 2
    config.exception_config.reschedule_enabled = True
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    build_plan_calls = []
    original_build_retry_plan = router.rescheduler.build_retry_plan

    def _build_retry_plan(req_data):
        build_plan_calls.append(req_data)
        return original_build_retry_plan(req_data)

    monkeypatch.setattr(router.rescheduler, "build_retry_plan", _build_retry_plan)
    p_client = _Client("prefill")
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse(
                [
                    b'data: {"choices":[{"text":"A","index":0,"prompt_token_ids":[1,2],"token_ids":[10]}]}\n\n',
                ],
                exc_after_chunks=httpx.ReadError("after chunk"),
            ),
            _StreamResponse(
                [
                    b'data: {"choices":[{"text":"B","index":0,"token_ids":[11],"finish_reason":"stop"}]}\n\n',
                ]
            ),
        ],
    )

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    messages = await _invoke_asgi_response(response)
    body = b"".join(message["body"] for message in messages if message["type"] == "http.response.body")

    assert messages[0]["status"] == 200
    assert len(build_plan_calls) == 1
    assert len(p_client.requests) == 2
    assert len(d_client.requests) == 2
    assert d_client.requests[0]["return_token_ids"] is True
    assert p_client.requests[1]["prompt"] == [1, 2, 10]
    assert p_client.requests[1]["max_tokens"] == 8
    assert p_client.requests[1]["stream"] is False
    assert d_client.requests[1]["prompt"] == [1, 2, 10]
    assert d_client.requests[1]["max_tokens"] == 7
    assert b'"text":"A"' in body
    assert b'"text":"B"' in body
    assert b"token_ids" not in body
    assert b"ReadError" not in body


@pytest.mark.asyncio
async def test_unified_pd_retry_plan_validation_fails_before_new_attempt_allocation(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-invalid-replay",
        req_data={
            "model": "m",
            "prompt": "hello",
            "stream": True,
            "max_tokens": 8,
            "n": 2,
        },
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    config = _config()
    config.exception_config.transport_max_retry = 3
    config.exception_config.reschedule_enabled = True
    scheduler = _Scheduler()
    select_and_allocate = scheduler.select_and_allocate
    scheduler.select_and_allocate = AsyncMock(side_effect=select_and_allocate)
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    build_plan_calls = []
    original_build_retry_plan = router.rescheduler.build_retry_plan

    async def _run_stream_attempt(_attempt, _dispatch_plan):
        req_info.prompt_token_ids = [1, 2]
        req_info.cached_token_ids = [10]
        raise httpx.ReadError("after token cache")
        yield b""  # pylint: disable=unreachable

    def _build_retry_plan(req_data):
        build_plan_calls.append(req_data)
        return original_build_retry_plan(req_data)

    monkeypatch.setattr(router, "_run_stream_attempt", _run_stream_attempt)
    monkeypatch.setattr(router.rescheduler, "build_retry_plan", _build_retry_plan)

    response = await router.handle_request()
    messages = await _invoke_asgi_response(response)
    body = json.loads(messages[1]["body"])

    assert messages[0]["status"] == 502
    assert "parallel sampling" in body["detail"]
    assert len(build_plan_calls) == 1
    assert scheduler.select_and_allocate.await_count == 2


@pytest.mark.asyncio
async def test_unified_pd_handoff_stream_retry_replays_same_prompt_through_prefill(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-handoff-reschedule",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    config = _config()
    config.exception_config.transport_max_retry = 2
    config.exception_config.reschedule_enabled = True
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _NativeHandoffPrefillClient("prefill")
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse(
                [
                    b'data: {"choices":[{"text":"A","index":0,"prompt_token_ids":[1,2],"token_ids":[10]}]}\n\n',
                ],
                exc_after_chunks=httpx.ReadError("after chunk"),
            ),
            _StreamResponse(
                [
                    b'data: {"choices":[{"text":"B","index":0,"token_ids":[11],"finish_reason":"stop"}]}\n\n',
                ]
            ),
        ],
    )

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    messages = await _invoke_asgi_response(response)
    body = b"".join(message["body"] for message in messages if message["type"] == "http.response.body")

    assert messages[0]["status"] == 200
    assert len(p_client.requests) == 2
    assert len(d_client.requests) == 2
    assert p_client.requests[1]["prompt"] == [1, 2, 10]
    assert p_client.requests[1]["max_tokens"] == 1
    assert all("_motor_dispatch" not in request for request in p_client.requests)
    assert all("_motor_dispatch" not in request for request in d_client.requests)
    assert all("_motor_prefill_result" not in request for request in d_client.requests)
    assert p_client.requests[0]["request_id"] == d_client.requests[0]["request_id"] == "root-handoff-reschedule#a1"
    assert p_client.requests[1]["request_id"] == d_client.requests[1]["request_id"] == "root-handoff-reschedule#a2"
    assert d_client.requests[1]["prompt"] == [1, 2, 10]
    assert d_client.requests[1]["max_tokens"] == 7
    assert d_client.requests[1]["kv_transfer_params"]["remote_request_id"] == "root-handoff-reschedule#a2"
    assert b'"text":"A"' in body
    assert b'"text":"B"' in body
    assert b"ReadError" not in body


@pytest.mark.asyncio
async def test_unified_pd_pool_node_fault_reschedules_without_peer_stop(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-pool-node-fault",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    config = _config()
    config.exception_config.transport_max_retry = 2
    config.exception_config.reschedule_enabled = True
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    decode_started = asyncio.Event()
    decode_calls = []
    prefill_calls = []

    async def _forward_prefill(self, api, req_data, client, timeout):
        prefill_calls.append(req_data.copy())
        request = httpx.Request("POST", f"/{api}", json=req_data)
        return httpx.Response(
            status_code=200,
            json={"status": "cached", "id": req_data.get("request_id") or req_data.get("rid")},
            request=request,
        )

    async def _forward_decode(self, api, req_data, client, timeout, *, on_response_ready=None):
        decode_calls.append(req_data.copy())
        if on_response_ready is not None:
            on_response_ready()
        if len(decode_calls) == 1:
            yield (b'data: {"choices":[{"text":"A","index":0,"prompt_token_ids":[1,2],"token_ids":[10]}]}\n\n')
            decode_started.set()
            await asyncio.Event().wait()
        yield b'data: {"choices":[{"text":"B","index":0,"token_ids":[11],"finish_reason":"stop"}]}\n\n'

    monkeypatch.setattr(UnifiedPDRouter, "forward_request", _forward_prefill)
    monkeypatch.setattr(UnifiedPDRouter, "forward_stream_request", _forward_decode)

    pool = HTTPClientPool()
    p_endpoint = next(iter(next(iter(scheduler.p.endpoints.values())).values()))
    d_endpoint = next(iter(next(iter(scheduler.d.endpoints.values())).values()))
    await pool.get_client(
        p_endpoint.ip,
        p_endpoint.business_port,
        tls_config=config.infer_tls_config,
    )
    d_client = await pool.get_client(
        d_endpoint.ip,
        d_endpoint.business_port,
        tls_config=config.infer_tls_config,
    )

    try:
        response = await router.handle_request()
        response_task = asyncio.create_task(_invoke_asgi_response(response))
        await asyncio.wait_for(decode_started.wait(), timeout=5)
        while len(d_client._cancellers) != 1:
            await asyncio.sleep(0)

        first_pair_id = next(iter(d_client._cancellers))
        pause_client = AsyncSchedulerClient(SchedulerClientConfig(tls_config=config.infer_tls_config))
        scheduler.d.recovery_paused = True
        await pause_client._cache.apply_add([scheduler.d])
        await pause_client._notify_instance_refreshed()
        scheduler.d.recovery_paused = False

        messages = await asyncio.wait_for(response_task, timeout=5)
        body = b"".join(message["body"] for message in messages if message["type"] == "http.response.body")

        assert first_pair_id not in d_client._cancellers
        assert len(prefill_calls) == 2
        assert len(decode_calls) == 2
        assert decode_calls[1]["prompt"] == [1, 2, 10]
        assert decode_calls[0]["rid"] != decode_calls[1]["rid"]
        assert body.count(b'"text":"A"') == body.count(b'"text":"B"') == 1
        assert req_info.state == ReqState.DECODE_END
    finally:
        await pool.close_client(
            p_endpoint.ip,
            p_endpoint.business_port,
            tls_config=config.infer_tls_config,
        )
        await pool.close_client(
            d_endpoint.ip,
            d_endpoint.business_port,
            tls_config=config.infer_tls_config,
        )


@pytest.mark.asyncio
async def test_unified_pd_stream_error_after_visible_chunk_without_replay_does_not_retry(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-error",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    config = _config()
    config.exception_config.transport_max_retry = 3
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _Client("prefill")
    d_client = _StreamClient("decode", exc_after_chunks=httpx.ReadError("after chunk"))

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == b'data: {"choices":[{"delta":{"content":"A"},"index":0}]}\n\n'
    error_chunk = chunks[1].decode("utf-8") if isinstance(chunks[1], bytes) else chunks[1]
    assert "ReadError" in error_chunk
    assert len(d_client.requests) == 1
    await router._drain_release_tasks()
    assert scheduler.update_workload.await_count == 2


@pytest.mark.asyncio
async def test_unified_pd_stream_error_before_first_body_retries_without_token_replay(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-prebody-retry",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler()
    config = _config()
    config.exception_config.transport_max_retry = 2
    config.exception_config.reschedule_enabled = False
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _Client("prefill")
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse([], exc_after_chunks=httpx.ReadError("before first body")),
            _StreamResponse(
                [
                    b'data: {"choices":[{"delta":{"content":"B"},"index":0,"finish_reason":"stop"}]}\n\n',
                ]
            ),
        ],
    )

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]

    assert len(d_client.requests) == 2
    assert chunks == [b'data: {"choices":[{"delta":{"content":"B"},"index":0,"finish_reason":"stop"}]}\n\n']


@pytest.mark.asyncio
async def test_unified_pd_nonstream_falls_back_to_hybrid_when_decode_pool_exhausted(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-nonstream-fallback",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    select_and_allocate = scheduler.select_and_allocate

    async def _select_and_allocate(role, request_info, **kwargs):
        if role == PDRole.ROLE_D:
            return None
        return await select_and_allocate(role, request_info, **kwargs)

    async def _get_unblocked_instances(role):
        if role == PDRole.ROLE_D:
            return []
        return [scheduler.p.id]

    scheduler.select_and_allocate = AsyncMock(side_effect=_select_and_allocate)
    scheduler.get_unblocked_instances = _get_unblocked_instances
    config = _config()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    render_client = MagicMock()
    router.set_render_client(render_client)
    p_client = _NativeHandoffPrefillClient("prefill")
    fallback_calls = []
    fallback_render_clients = []

    class _FallbackRouter:
        def __init__(self, *_args, **_kwargs):
            pass

        def set_render_client(self, client):
            fallback_render_clients.append(client)

        async def handle_request(self, *, manage_request_context):
            fallback_calls.append(manage_request_context)
            return JSONResponse({"choices": [{"text": "hybrid"}]})

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        assert resource.instance.role == PDRole.ROLE_P
        yield p_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr("motor.coordinator.router.strategies.unified_pd.PDHybridRouter", _FallbackRouter)

    response = await router.handle_request()

    assert json.loads(response.body)["choices"][0]["text"] == "hybrid"
    assert fallback_calls == [False]
    assert fallback_render_clients == [render_client]
    assert len(p_client.requests) == 1
    assert scheduler.select_and_allocate.await_count == 2
    await router._drain_release_tasks()
    assert scheduler.update_workload.await_count == 1
    release = scheduler.update_workload.await_args.args[0]
    assert release.role == PDRole.ROLE_P
    assert release.workload_action == WorkloadAction.RELEASE_TOKENS


@pytest.mark.asyncio
async def test_unified_pd_runtime_fallback_respects_disabled_switch(monkeypatch):
    req_info = RequestInfo(
        req_id="root-fallback-disabled",
        req_data={"model": "m", "prompt": "hello", "stream": False, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    select_and_allocate = scheduler.select_and_allocate

    async def _select_and_allocate(role, request_info, **kwargs):
        if role == PDRole.ROLE_D:
            return None
        return await select_and_allocate(role, request_info, **kwargs)

    scheduler.select_and_allocate = AsyncMock(side_effect=_select_and_allocate)
    scheduler.get_unblocked_instances = AsyncMock(return_value=[scheduler.p.id])
    config = _config()
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _NativeHandoffPrefillClient("prefill")

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        assert resource.instance.role == PDRole.ROLE_P
        yield p_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr(
        router,
        "_build_hybrid_fallback_router",
        lambda: pytest.fail("disabled runtime fallback must not build PDHybridRouter"),
    )

    with pytest.raises(HTTPException, match="No instance available for role"):
        await router.handle_request()

    scheduler.get_unblocked_instances.assert_not_awaited()


@pytest.mark.asyncio
async def test_unified_pd_stream_restarts_on_hybrid_before_commit_when_decode_pool_exhausted(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-fallback-restart",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )
    select_and_allocate = scheduler.select_and_allocate

    async def _select_and_allocate(role, request_info, **kwargs):
        if role == PDRole.ROLE_D:
            return None
        return await select_and_allocate(role, request_info, **kwargs)

    async def _get_unblocked_instances(role):
        if role == PDRole.ROLE_D:
            return []
        return [scheduler.p.id]

    scheduler.select_and_allocate = AsyncMock(side_effect=_select_and_allocate)
    scheduler.get_unblocked_instances = _get_unblocked_instances
    config = _config()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    p_client = _NativeHandoffPrefillClient("prefill")
    fallback_calls = []

    class _FallbackRouter:
        async def stream_fallback_from_existing_context(self, **kwargs):
            fallback_calls.append(kwargs)
            kwargs["mark_unified_ready"]()
            yield b'data: {"choices":[{"text":"hybrid","finish_reason":"stop"}]}\n\n'

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        assert resource.instance.role == PDRole.ROLE_P
        yield p_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr(router, "_build_hybrid_fallback_router", _FallbackRouter)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks == [b'data: {"choices":[{"text":"hybrid","finish_reason":"stop"}]}\n\n']
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["attempt_id"] == 2
    assert fallback_calls[0]["req_data"]["prompt"] == "hello"
    assert fallback_calls[0]["mark_unified_ready"] is not None


@pytest.mark.asyncio
async def test_unified_pd_stream_resumes_on_hybrid_with_token_replay_after_commit(
    monkeypatch,
):
    req_info = RequestInfo(
        req_id="root-stream-fallback-resume",
        req_data={"model": "m", "prompt": "hello", "stream": True, "max_tokens": 8},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=10,
    )
    scheduler = _Scheduler(
        prefill_engine_type="vllm",
        decode_engine_type="vllm",
    )

    async def _get_unblocked_instances(role):
        if role == PDRole.ROLE_D:
            return []
        return [scheduler.p.id]

    scheduler.get_unblocked_instances = _get_unblocked_instances
    config = _config()
    config.exception_config.transport_max_retry = 2
    config.exception_config.reschedule_enabled = True
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    render_session = MagicMock()
    router._streaming_render_session = render_session
    p_client = _NativeHandoffPrefillClient("prefill")
    d_client = _SequenceStreamClient(
        "decode",
        [
            _StreamResponse(
                [
                    b'data: {"choices":[{"text":"A","index":0,"prompt_token_ids":[1,2],"token_ids":[10]}]}\n\n',
                ],
                exc_after_chunks=httpx.ReadError("decode disappeared"),
            )
        ],
    )
    fallback_calls = []

    class _FallbackRouter:
        async def stream_fallback_from_existing_context(self, **kwargs):
            fallback_calls.append(kwargs)
            yield b'data: {"choices":[{"text":"B","token_ids":[11],"finish_reason":"stop"}]}\n\n'

    @asynccontextmanager
    async def _client_for(resource: ScheduledResource):
        if resource.instance.role == PDRole.ROLE_P:
            yield p_client
        else:
            yield d_client

    monkeypatch.setattr(router, "_client_for", _client_for)
    monkeypatch.setattr(router, "_build_hybrid_fallback_router", _FallbackRouter)

    response = await router.handle_request()
    chunks = [chunk async for chunk in response.body_iterator]
    body = b"".join(chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks)

    assert b'"text":"A"' in body
    assert b'"text":"B"' in body
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["is_resume"] is True
    assert fallback_calls[0]["retry_plan"].prompt_token_ids == (1, 2, 10)
    assert fallback_calls[0]["render_session"] is render_session
    render_session.finish_attempt.assert_called_once_with(True)
    assert fallback_calls[0]["api"] == "v1/completions"
    assert fallback_calls[0]["req_data"]["prompt"] == [1, 2, 10]
    assert fallback_calls[0]["req_data"]["max_tokens"] == 7


def test_retry_plan_preserves_max_completion_tokens_precedence_for_completion_replay():
    plan = RetryRequestPlan(
        prompt_token_ids=(1, 2, 10),
        api="v1/completions",
        remove_chat_fields=True,
        cached_output_tokens=1,
    )
    request = {
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 32,
        "max_completion_tokens": 8,
    }

    decode_request, api = Rescheduler.apply_retry_plan(request, plan)

    assert api == "v1/completions"
    assert "messages" not in decode_request
    assert "max_completion_tokens" not in decode_request
    assert decode_request["max_tokens"] == 7


@pytest.mark.asyncio
async def test_unified_pd_create_attempt_releases_p_when_d_allocation_cancelled():
    req_info = RequestInfo(
        req_id="req-w1-cancel",
        req_data={"model": "m", "prompt": "hi"},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=3,
    )
    config = _config()
    scheduler = _Scheduler()
    p_instance = scheduler.p
    p_endpoint = next(iter(next(iter(p_instance.endpoints.values())).values()))

    async def _select_and_allocate(role, req_info, **_kwargs):
        if role == PDRole.ROLE_P:
            return p_instance, p_endpoint, Workload(active_tokens=3)
        raise asyncio.CancelledError()

    scheduler.select_and_allocate = _select_and_allocate
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    router._pd_uses_trigger = False

    with pytest.raises(asyncio.CancelledError):
        await router._create_attempt(PDDispatchSession(req_info.req_id))

    await asyncio.sleep(0)
    scheduler.update_workload.assert_called()
    params = scheduler.update_workload.call_args.args[0]
    assert params.workload_change.active_tokens == -3
    assert params.workload_action == WorkloadAction.RELEASE_TOKENS


@pytest.mark.asyncio
async def test_unified_pd_prepare_attempt_resource_rolls_back_when_bookkeeping_cancelled():
    req_info = RequestInfo(
        req_id="req-w2-cancel",
        req_data={"model": "m", "prompt": "hi"},
        api="v1/completions",
        entry_api="v1/completions",
        req_len=3,
    )
    config = _config()
    scheduler = _Scheduler()
    router = UnifiedPDRouter(
        req_info,
        config,
        scheduler=scheduler,
        request_manager=RequestManager(config),
    )
    router._request_manager.add_req_attempt_workload = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await router._prepare_attempt_resource(PDRole.ROLE_P, 1)

    scheduler.update_workload.assert_called_once()
    params = scheduler.update_workload.call_args.args[0]
    assert params.workload_change.active_tokens < 0


@pytest.mark.asyncio
async def test_runtime_guard_probe_does_not_retry_failed_decode_request(monkeypatch):
    from motor.coordinator.fault_tolerance.probe.router_probe import InternalRouterProbe

    config = _config()
    config.exception_config.max_retry = 5
    config.exception_config.transport_max_retry = 3
    scheduler = _Scheduler()
    manager = RequestManager(config)
    prefill = _Client("prefill")
    decode = _HTTPErrorClient("decode", 503, {"error": {"message": "unavailable"}})

    @asynccontextmanager
    async def client_for(_router, resource):
        yield prefill if resource.instance.role == PDRole.ROLE_P else decode

    monkeypatch.setattr(UnifiedPDRouter, "_client_for", client_for)
    monkeypatch.setattr(
        "motor.coordinator.router.dispatch.select_router_class", AsyncMock(return_value=UnifiedPDRouter)
    )
    probe = InternalRouterProbe(config, scheduler, manager)
    outcome = await probe.run(
        p_instance_id=None, d_instance_id=2, d_endpoint_id=2, model="m", max_attempts=1, timeout_seconds=1
    )
    assert outcome.failures == 1
    assert len(decode.requests) == 1
    assert config.exception_config.transport_retry_limit == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["recover", "persistent", "no_match", "cancel"])
async def test_decode_retries_only_uncommitted_cas_contention(outcome):
    from motor.coordinator.domain.scheduling import DecodeAllocationContention

    config = _config()
    req = RequestInfo(req_id="busy", req_data={"model": "m"}, api="v1/completions", req_len=3)
    scheduler = _Scheduler()
    router = UnifiedPDRouter(req, config, scheduler=scheduler, request_manager=RequestManager(config))
    router.is_meta = True
    record = AsyncMock(return_value=True)
    router._request_manager.add_req_attempt_workload = record
    success = await scheduler.select_and_allocate(PDRole.ROLE_D, req)
    busy = DecodeAllocationContention("CAS contention")
    responses = {"recover": [busy, success], "persistent": [busy, busy], "no_match": [None], "cancel": [busy]}
    allocate = AsyncMock(side_effect=responses[outcome])
    scheduler.select_and_allocate = allocate

    async def prepare():
        return await router._prepare_attempt_resource(PDRole.ROLE_D, 1, required_engine_type="sglang")

    with patch("motor.coordinator.router.strategies.unified_pd.asyncio.sleep", new_callable=AsyncMock) as sleep:
        if outcome == "recover":
            assert (await prepare()).instance.id == scheduler.d.id
        elif outcome == "cancel":
            sleep.side_effect = asyncio.CancelledError()
            with pytest.raises(asyncio.CancelledError):
                await prepare()
        else:
            with pytest.raises(HTTPException) as error:
                await prepare()
            assert error.value.status_code == 503
            assert ("CAS contention" in error.value.detail) == (outcome == "persistent")
            assert req.state == ReqState.EXCEPTION
            assert req.trace_obj.meta_error_message == error.value.detail
        assert sleep.await_count == int(outcome != "no_match")
    assert allocate.await_count == (2 if outcome in ("recover", "persistent") else 1)
    assert all(call == allocate.await_args_list[0] for call in allocate.await_args_list)
    assert allocate.await_args.kwargs["required_engine_type"] == "sglang"
    assert record.await_count == int(outcome == "recover")
