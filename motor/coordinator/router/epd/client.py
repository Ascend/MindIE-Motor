# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Prepare and consume encoder requests through the router's forwarding path."""

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from motor.coordinator.router.epd.rewrite import (
    META_CODEC_JSON,
    EncodeOutcome,
    build_encoder_request,
    content_uuid,
    extract_media,
    parse_encoder_response,
    rewrite_for_decode,
)

logger = logging.getLogger(__name__)


class EpdEncodeError(RuntimeError):
    """Raised when the encoder instance cannot publish the request's embeddings."""


@dataclass
class PreparedEncode:
    """An encode request plus the identifiers needed to read its response."""

    body: dict[str, Any]
    item_uuids: list[str] = field(default_factory=list)
    transfer_ids: list[str] = field(default_factory=list)


ForwardFn = Callable[[dict[str, Any]], Awaitable[Any]]


class EpdEncodeClient:
    """Encode a multimodal request on a dedicated encoder instance."""

    def __init__(
        self,
        *,
        consumer_zmq: str,
        max_images: int = 8,
        codec: str = META_CODEC_JSON,
        strict: bool = False,
    ) -> None:
        if not consumer_zmq:
            raise ValueError("consumer_zmq is required for EPD encoding")
        if max_images < 1:
            raise ValueError("max_images must be positive")
        self._consumer_zmq = consumer_zmq
        self._max_images = max_images
        self._codec = codec
        self._strict = strict
        self.timings_ms: dict[str, float] = {}

    def prepare(self, original_body: dict[str, Any]) -> PreparedEncode:
        """Build the media-only encode request for ``original_body``."""
        items = extract_media(original_body)
        if not items:
            return PreparedEncode(body={})
        if len(items) > self._max_images:
            raise EpdEncodeError(f"request carries {len(items)} media items, limit is {self._max_images}")

        item_uuids = [content_uuid(item) for item in items]
        transfer_ids = [uuid.uuid4().hex for _ in items]
        body = build_encoder_request(
            original_body,
            items,
            consumer_zmq=self._consumer_zmq,
            item_uuids=item_uuids,
            transfer_ids=transfer_ids,
        )
        return PreparedEncode(body=body, item_uuids=item_uuids, transfer_ids=transfer_ids)

    def consume(self, payload: Any, prepared: PreparedEncode) -> EncodeOutcome:
        """Parse the encoder response into per-item metadata."""
        if not isinstance(payload, dict):
            raise EpdEncodeError("encoder response is not a JSON object")
        return parse_encoder_response(
            payload,
            item_uuids=prepared.item_uuids,
            transfer_ids=prepared.transfer_ids,
        )

    async def run(self, original_body: dict[str, Any], forward: ForwardFn) -> dict[str, Any] | None:
        """Return the metadata-only body, or ``None`` to use the original media."""
        self.timings_ms = {}
        started = time.perf_counter()
        try:
            prepared = self.prepare(original_body)
        except Exception as exc:  # noqa: BLE001 - apply the configured fallback to preparation failures
            return self._degrade("encoder request preparation failed", exc)
        finally:
            self.timings_ms["prepare"] = (time.perf_counter() - started) * 1000
        if not prepared.body:
            return None
        try:
            roundtrip_started = time.perf_counter()
            payload = await forward(prepared.body)
            self.timings_ms["encoder_roundtrip"] = (time.perf_counter() - roundtrip_started) * 1000
            outcome = self.consume(payload, prepared)
        except Exception as exc:  # noqa: BLE001 - degrade on any encoder failure
            return self._degrade("encoder round trip failed", exc)
        if not outcome.complete:
            return self._degrade("encoder output incomplete", EpdEncodeError("incomplete encoder output"))
        try:
            rewrite_started = time.perf_counter()
            rewritten = rewrite_for_decode(original_body, outcome, codec=self._codec)
            self.timings_ms["metadata_rewrite"] = (time.perf_counter() - rewrite_started) * 1000
            self.timings_ms["total"] = (time.perf_counter() - started) * 1000
            return rewritten
        except Exception as exc:  # noqa: BLE001 - apply the configured fallback to metadata failures
            return self._degrade("encoder metadata rewrite failed", exc)

    def _degrade(self, reason: str, exc: Exception) -> None:
        if self._strict:
            raise EpdEncodeError(f"{reason}: {exc}") from exc
        logger.warning("%s (%r); falling back to raw media", reason, exc)
