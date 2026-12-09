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
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from motor.common.resources.instance import PDRole
from motor.config.coordinator import EpdConfig
from motor.coordinator.domain import InstanceReadiness
from motor.coordinator.models.request import RequestInfo
from motor.coordinator.router.strategies.base import BaseRouter
from motor.coordinator.router.strategies.pd_hybrid import PDHybridRouter
from motor.coordinator.router.strategies.unified_pd import EngineRequest, UnifiedPDRouter


@pytest.mark.parametrize(
    ("role", "replay", "encoded"),
    [
        (PDRole.ROLE_P, False, True),
        (PDRole.ROLE_P, True, True),
        (PDRole.ROLE_D, False, True),
        (PDRole.ROLE_P, False, False),
        (PDRole.ROLE_D, False, False),
    ],
)
def test_ec_handles_only_reach_native_prefill(role: PDRole, replay: bool, encoded: bool) -> None:
    original = {"messages": [{"type": "image_url"}], "ec_transfer_params": {"client": True}}
    metadata = {"messages": [{"type": "image_embeds"}], "ec_transfer_params": {}}
    selected = UnifiedPDRouter._select_attempt_body(original, metadata if encoded else None, role, replay)
    source = metadata if (encoded and role == PDRole.ROLE_P and not replay) else original
    expected = metadata if source is metadata else {"messages": original["messages"]}
    assert selected == expected
    if encoded:
        selected["messages"][0]["type"] = "changed"
        assert source["messages"][0]["type"] != "changed"
    assert original["ec_transfer_params"] == {"client": True}


@pytest.mark.parametrize("replay", [False, True])
async def test_native_prefill_pins_ec_rank_except_on_raw_replay(replay: bool) -> None:
    router = object.__new__(UnifiedPDRouter)
    router._epd_dp_rank = 2
    router._epd_prefill_body = {}
    router._active_retry_plan = object() if replay else None
    router.config = SimpleNamespace(exception_config=SimpleNamespace(first_token_timeout=5))
    router.forward_request = AsyncMock()
    client = object()
    request = EngineRequest(api="/v1/chat/completions", body={})
    assert router._tokenized_handoff_prefill_request(SimpleNamespace()) is None
    await router._forward_prefill(request, client)
    headers = {} if replay else {"extra_headers": {"X-data-parallel-rank": "2"}}
    router.forward_request.assert_awaited_once_with(request.api, request.body, client, 5, **headers)


@pytest.mark.parametrize(
    ("media_type", "strict", "reject"),
    [
        ("image_url", True, True),
        ("image_url", False, False),
        ("text", True, False),
    ],
)
async def test_encoder_absence_respects_explicit_epd_policy(media_type: str, strict: bool, reject: bool) -> None:
    router = object.__new__(UnifiedPDRouter)
    router.config = SimpleNamespace(epd_config=SimpleNamespace(enabled=True, strict=strict))
    router.req_info = SimpleNamespace(req_data={"messages": [{"content": [{"type": media_type}]}]})
    router._scheduler = SimpleNamespace(has_required_instances=AsyncMock(return_value=InstanceReadiness.REQUIRED_MET))
    if reject:
        with pytest.raises(HTTPException) as error:
            await router._check_can_encode()
        assert error.value.status_code == 503
    else:
        assert await router._check_can_encode() is False
    assert router._scheduler.has_required_instances.await_count == (media_type == "image_url")


async def test_epd_rejects_trigger_before_sending_to_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    router = object.__new__(UnifiedPDRouter)
    router._pd_cluster_uses_trigger = AsyncMock(return_value=True)
    encode = AsyncMock()
    monkeypatch.setattr(BaseRouter, "_do_encode_epd", encode)
    with pytest.raises(HTTPException) as error:
        await router._do_encode_epd(SimpleNamespace())
    assert error.value.status_code == 503
    encode.assert_not_awaited()


@pytest.mark.parametrize(
    ("epd_enabled", "readiness", "legacy_encode"),
    [
        (True, InstanceReadiness.REQUIRED_MET, False),
        (True, InstanceReadiness.ENCODE_PREFILL, False),
        (False, InstanceReadiness.ENCODE_PREFILL, True),
    ],
)
async def test_hybrid_skips_epd_encode(
    epd_enabled: bool,
    readiness: InstanceReadiness,
    legacy_encode: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = object.__new__(PDHybridRouter)
    router.is_meta = False
    messages = [{"content": [{"type": "image_url", "image_url": {"url": "test"}}]}]
    router.req_info = SimpleNamespace(req_data={"messages": messages}, req_id="hybrid", trace_obj=Mock())
    router.config = SimpleNamespace(
        epd_config=SimpleNamespace(enabled=epd_enabled, strict=True),
        exception_config=SimpleNamespace(transport_retry_limit=1, infer_timeout=5),
    )
    router._scheduler = SimpleNamespace(has_required_instances=AsyncMock(return_value=readiness))
    router._do_encode_epd = AsyncMock()
    router._forward_encode = AsyncMock()
    monkeypatch.setattr("motor.coordinator.router.strategies.base.TracerManager", MagicMock())

    await router.do_encode()

    router._do_encode_epd.assert_not_awaited()
    assert router._forward_encode.await_count == int(legacy_encode)
    if legacy_encode:
        assert router._forward_encode.await_args.args[0]["messages"] == messages


@pytest.mark.parametrize("epd_enabled", [False, True])
@pytest.mark.parametrize("stream_fallback", [False, True])
async def test_hybrid_strips_client_ec_handles_when_epd_enabled(epd_enabled: bool, stream_fallback: bool) -> None:
    original = {"messages": [{"content": [{"type": "image_url"}]}], "ec_transfer_params": {"client": True}}
    router = object.__new__(PDHybridRouter)
    router.req_info = SimpleNamespace(req_data=original, api="/v1/chat/completions", trace_obj=Mock())
    router.config = SimpleNamespace(
        epd_config=SimpleNamespace(enabled=epd_enabled),
        exception_config=SimpleNamespace(reschedule_enabled=False),
    )
    if stream_fallback:

        async def forward(*args: object, **kwargs: object) -> AsyncIterator[bytes]:
            yield b"chunk"

        router.logger = Mock()
        router._trace_span = MagicMock()
        router.do_encode = AsyncMock()
        router._init_hybrid_sampling_state = Mock(return_value={})
        router._stream_inference_attempt = Mock(side_effect=forward)
        router._report_cb = AsyncMock()
        chunks = [
            chunk async for chunk in router.stream_fallback_from_existing_context(req_data=original, attempt_id=1)
        ]
        assert chunks == [b"chunk"]
        sent = router._stream_inference_attempt.call_args.args[0]
    else:
        router._generate_post = AsyncMock()
        await router.handle_request()
        sent = router._generate_post.await_args.args[0]

    expected = {"messages": original["messages"]} if epd_enabled else original
    assert sent == expected
    assert original["ec_transfer_params"] == {"client": True}


async def test_scoped_encode_cancellation_returns_without_response() -> None:
    @asynccontextmanager
    async def lease(*args: object) -> AsyncIterator[object]:
        yield object()

    router = object.__new__(UnifiedPDRouter)
    router.req_info = SimpleNamespace(api="/v1/chat/completions", set_cancel_scope=Mock())
    router._manage_resource_context = lease
    router._manage_client_context = lease

    async def cancel_request(*args: object) -> None:
        scope, role = router.req_info.set_cancel_scope.call_args.args
        assert role == PDRole.ROLE_E
        scope.cancel()
        await asyncio.sleep(0)
        pytest.fail("encoder request should have been canceled")

    router.forward_request = cancel_request
    assert await router._forward_encode({}, 5) is None


async def test_encoder_transport_retry_keeps_request_active_during_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def lease(*args: object) -> AsyncIterator[object]:
        yield object()

    router = object.__new__(UnifiedPDRouter)
    epd_config = EpdConfig(enabled=True, strict=True, consumer_zmq="tcp://prefill:19019")
    router.config = SimpleNamespace(epd_config=epd_config, exception_config=SimpleNamespace(transport_retry_limit=2))
    router.req_info = RequestInfo(
        api="v1/chat/completions",
        req_id="epd-retry",
        req_data={"messages": [{"content": [{"type": "image_url", "image_url": {"url": "test"}}]}]},
        req_len=2,
    )
    router.is_meta = False
    router.logger = Mock()
    router._scheduler = SimpleNamespace(
        has_required_instances=AsyncMock(return_value=InstanceReadiness.REQUIRED_MET_EPD)
    )
    router._pd_cluster_uses_trigger = AsyncMock(return_value=False)
    router._manage_resource_context = lease
    router._manage_client_context = lease
    monkeypatch.setattr("motor.coordinator.router.strategies.base.TracerManager", MagicMock())

    attempts = 0

    async def forward(_api: str, body: dict, _client: object, _timeout: int) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadError("encoder connection reset")
        (item,) = body["ec_transfer_params"]["ec_items"]
        return httpx.Response(200, json={"ec_transfer_params": {"hash": {**item, "metadata": {"llm_grid": [1]}}}})

    cancelled_during_backoff: list[bool] = []

    async def backoff(_delay: float) -> None:
        cancelled_during_backoff.append(router.req_info.is_cancelled)

    router.forward_request = forward
    monkeypatch.setattr("motor.coordinator.router.strategies.base.asyncio.sleep", backoff)

    await router.do_encode()

    assert attempts == 2
    assert cancelled_during_backoff == [False]
    assert not router.req_info.is_cancelled
    assert router._epd_prefill_body["ec_transfer_params"]["ec_items"][0]["mm_hash"] == "hash"
