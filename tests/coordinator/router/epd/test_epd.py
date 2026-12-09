# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Test the EPD wire contract and fallback policy without an engine."""

import asyncio
import base64
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.router.epd import rank
from motor.coordinator.router.epd import rewrite as rw
from motor.coordinator.router.epd.client import EpdEncodeClient, EpdEncodeError


def _body(media_count: int, media_type: str = "image_url") -> dict:
    media = [
        {"type": media_type, media_type: {"url": f"https://example.test/{index}"}, "uuid": "client"}
        for index in range(media_count)
    ]
    return {
        "model": "dsv41",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, *media]}],
        "stream": True,
        "max_tokens": 16,
        "ec_transfer_params": {"client": True},
    }


def _encoder_response(body: dict) -> dict:
    items = body["ec_transfer_params"]["ec_items"]
    return {
        "ec_transfer_params": {
            f"hash-{idx}": {**items[idx], "metadata": {"llm_grid": [[idx + 1, 3]]}}
            for idx in reversed(range(len(items)))
        }
    }


@pytest.mark.parametrize(("media_type", "embed_type"), [("image_url", "image_embeds"), ("video_url", "video_embeds")])
async def test_epd_rewrites_media_using_transfer_ids_and_records_timing(
    monkeypatch: pytest.MonkeyPatch, media_type: str, embed_type: str
) -> None:
    clock = [1.0]
    monkeypatch.setattr("motor.coordinator.router.epd.client.time.perf_counter", lambda: clock[0])
    encoder = EpdEncodeClient(consumer_zmq="tcp://prefill:19019", strict=True)
    body = _body(2, media_type)
    content = body["messages"][0]["content"]

    async def forward(encode_body: dict) -> dict:
        clock[0] += 0.025
        encoded = encode_body["messages"][0]["content"]
        assert [item["type"] for item in encoded] == [media_type, media_type]
        assert [item["uuid"] for item in encoded] == [rw.content_uuid(item) for item in content[1:]]
        assert all(item["uuid"] != "client" for item in encoded)
        assert encode_body["ec_transfer_params"]["consumer_zmq"] == "tcp://prefill:19019"
        assert "max_tokens" not in encode_body and encode_body["stream"] is False
        return _encoder_response(encode_body)

    rewritten = await encoder.run(body, forward)
    assert rewritten is not None
    output = rewritten["messages"][0]["content"]
    assert output[0] == content[0] and body == _body(2, media_type)
    for idx, entry in enumerate(output[1:]):
        assert entry == {
            "type": embed_type,
            embed_type: {"llm_grid": [idx + 1, 3]},
            "uuid": rw.content_uuid(content[idx + 1]),
        }
    assert [item["mm_hash"] for item in rewritten["ec_transfer_params"]["ec_items"]] == ["hash-0", "hash-1"]
    assert encoder.timings_ms["encoder_roundtrip"] == pytest.approx(25)
    assert encoder.timings_ms["total"] == pytest.approx(25)


async def test_epd_text_does_not_call_encoder() -> None:
    forward = AsyncMock()
    encoder = EpdEncodeClient(consumer_zmq="tcp://prefill:19019", strict=True)
    assert await encoder.run(_body(0), forward) is None
    forward.assert_not_awaited()


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("image-limit", "limit is 1"),
        ("prepare-error", "request preparation failed"),
        ("transport", "round trip failed"),
        ("missing-id", "output incomplete"),
        ("invalid-metadata", "output incomplete"),
        ("missing-torch", "metadata rewrite failed"),
    ],
)
async def test_epd_applies_failure_policy(
    monkeypatch: pytest.MonkeyPatch, strict: bool, failure: str, error: str
) -> None:
    max_images = 1 if failure == "image-limit" else 2
    codec = rw.META_CODEC_BASE64_TENSOR if failure == "missing-torch" else rw.META_CODEC_JSON
    if failure == "prepare-error":
        monkeypatch.setattr(
            "motor.coordinator.router.epd.client.content_uuid", Mock(side_effect=RuntimeError("hash backend failed"))
        )
    elif failure == "missing-torch":
        monkeypatch.setitem(sys.modules, "torch", None)

    async def forward(body: dict) -> dict:
        if failure == "transport":
            raise RuntimeError("encoder down")
        payload = _encoder_response(body)
        if failure == "missing-id":
            entries = payload["ec_transfer_params"]
            payload["ec_transfer_params"] = {"unknown-hash": {}, "hash-1": entries["hash-1"]}
        if failure == "invalid-metadata":
            payload["ec_transfer_params"]["hash-0"]["metadata"] = None
        return payload

    send = AsyncMock(side_effect=forward)
    encoder = EpdEncodeClient(consumer_zmq="tcp://prefill:19019", max_images=max_images, codec=codec, strict=strict)
    encoder.timings_ms["total"] = 100.0
    if strict:
        with pytest.raises(EpdEncodeError, match=error):
            await encoder.run(_body(2), send)
    else:
        assert await encoder.run(_body(2), send) is None
    if failure in {"image-limit", "prepare-error"}:
        send.assert_not_awaited()
        assert set(encoder.timings_ms) == {"prepare"}
    else:
        send.assert_awaited_once()


async def test_epd_propagates_encoder_cancellation() -> None:
    encoder = EpdEncodeClient(consumer_zmq="tcp://prefill:19019")
    forward = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await encoder.run(_body(1), forward)


def test_single_image_without_transfer_id_preserves_legacy_response() -> None:
    payload = {"ec_transfer_params": {"cached-hash": {"metadata": {"llm_grid": [[2, 3]]}}}}
    outcome = rw.parse_encoder_response(payload, item_uuids=["image"], transfer_ids=["requested"])
    assert outcome.complete
    assert outcome.items[0].mm_hash == "cached-hash" and outcome.items[0].transfer_id is None


def test_base64_tensor_codec_serializes_flat_integer_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    tensor = Mock(return_value="tensor")
    torch = SimpleNamespace(long=object(), tensor=tensor, save=lambda _, stream: stream.write(b"tensor-bytes"))
    monkeypatch.setitem(sys.modules, "torch", torch)
    encoded = rw.encode_metadata({"llm_grid": [[2, 3]]}, rw.META_CODEC_BASE64_TENSOR)
    tensor.assert_called_once_with([2, 3], dtype=torch.long)
    assert base64.b64decode(encoded["llm_grid"]) == b"tensor-bytes"


@pytest.mark.parametrize(
    ("host", "wire_host"),
    [("prefill", "prefill"), ("2001:db8::1", "[2001:db8::1]"), ("[2001:db8::1]", "[2001:db8::1]")],
)
def test_ec_address_formats_host_and_offsets_rank_by_tp_size(host: str, wire_host: str) -> None:
    address = rank.resolve_consumer_zmq(explicit="", ip=host, base_port=19019, rank=2, tp_size=4)
    assert address == f"tcp://{wire_host}:19027"


def test_ec_address_honors_explicit_url_and_rejects_missing_host() -> None:
    explicit = "tcp://prefill:19019"
    assert rank.resolve_consumer_zmq(explicit=explicit, ip="", base_port=0, rank=0, tp_size=1) == explicit
    with pytest.raises(ValueError, match="consumer EC ip is required"):
        rank.resolve_consumer_zmq(explicit="", ip="", base_port=19019, rank=0, tp_size=1)


@pytest.mark.parametrize(("base_port", "dp_rank"), [(0, 1), (65536, 0), (65535, 1)])
def test_ec_address_rejects_invalid_base_or_offset_port(base_port: int, dp_rank: int) -> None:
    with pytest.raises(ValueError, match="consumer EC port"):
        rank.resolve_consumer_zmq(explicit="", ip="prefill", base_port=base_port, rank=dp_rank, tp_size=1)


@pytest.mark.parametrize("tp_size", [0, -1])
def test_ec_address_rejects_nonpositive_tp_size_for_nonzero_rank(tp_size: int) -> None:
    with pytest.raises(ValueError, match="TP size"):
        rank.resolve_consumer_zmq(explicit="", ip="prefill", base_port=19019, rank=1, tp_size=tp_size)


def test_media_uuid_preserves_existing_url_hash_and_canonicalizes_structured_input() -> None:
    url = "https://example.test/image"
    url_item = {"type": "image_url", "image_url": {"url": url}}
    assert rw.content_uuid(url_item) == hashlib.sha256(url.encode()).hexdigest()

    item = {"type": "image_url", "image_url": {"url": {"b": 2, "a": 1}}}
    reordered = {"image_url": {"url": {"a": 1, "b": 2}}, "type": "image_url"}
    assert rw.content_uuid(item) == rw.content_uuid(reordered)


def test_epd_configuration_loads_from_user_json(tmp_path: Path) -> None:
    assert not CoordinatorConfig().epd_config.enabled
    settings = {
        "enabled": True,
        "strict": True,
        "consumer_ec_ip": "prefill",
        "p_dp_size": 4,
        "meta_codec": "base64-tensor",
    }
    path = tmp_path / "user_config.json"
    path.write_text(json.dumps({"motor_coordinator_config": {"epd_config": settings}}), encoding="utf-8")
    epd = CoordinatorConfig.from_json(str(path)).epd_config
    assert {key: getattr(epd, key) for key in settings} == settings
