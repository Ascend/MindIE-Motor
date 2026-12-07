# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
from dataclasses import dataclass

import httpx
from fastapi import HTTPException, status
from fastapi.responses import JSONResponse, Response

from motor.common.http.error_normalization import UpstreamPassthroughResponse, build_sse_error_chunk
from motor.common.logger import get_logger

logger = get_logger(__name__)

RETRYABLE_UPSTREAM_STATUS_CODES = frozenset(
    {
        status.HTTP_408_REQUEST_TIMEOUT,
        status.HTTP_425_TOO_EARLY,
        status.HTTP_429_TOO_MANY_REQUESTS,
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        status.HTTP_502_BAD_GATEWAY,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        status.HTTP_504_GATEWAY_TIMEOUT,
    }
)
FORWARDED_ERROR_HEADERS = frozenset({"content-type", "retry-after"})
_REQUEST_ID_HEADERS = ("request-id", "x-request-id")
_FALLBACK_ERROR_HEADERS = frozenset({"retry-after", *_REQUEST_ID_HEADERS})
ERROR_MESSAGE_PREVIEW_BYTES = 1024


@dataclass
class UpstreamHTTPError(Exception):
    """HTTP error returned by an inference engine."""

    status_code: int
    body: bytes
    headers: dict[str, str]
    phase: str
    # True when ``body`` was capped at ``upstream_error_body_max_bytes`` and the engine's error
    # was larger, so ``body`` may be cut mid-payload and must not be forwarded verbatim.
    truncated: bool = False
    # True when Motor synthesized this error locally (for example, an engine protocol mismatch)
    # rather than forwarding an HTTP error body received from the upstream engine.
    synthesized: bool = False

    def __str__(self) -> str:
        preview = self.body[:ERROR_MESSAGE_PREVIEW_BYTES]
        text = preview.decode("utf-8", errors="replace").strip()
        if len(self.body) > ERROR_MESSAGE_PREVIEW_BYTES:
            text = f"{text}..."
        if text:
            return f"Upstream {self.phase} request failed with HTTP {self.status_code}: {text}"
        return f"Upstream {self.phase} request failed with HTTP {self.status_code}"

    @classmethod
    def from_response(
        cls,
        response: httpx.Response,
        *,
        body: bytes,
        phase: str,
        truncated: bool = False,
    ) -> "UpstreamHTTPError":
        headers = {
            name.lower(): value for name, value in response.headers.items() if name.lower() in FORWARDED_ERROR_HEADERS
        }
        # HTTPX joins repeated headers in items(), but a request ID must retain its original value.
        invalid_id = False
        get_list = getattr(response.headers, "get_list", None)
        for name in _REQUEST_ID_HEADERS:
            values = (
                get_list(name)
                if callable(get_list)
                else [value for key, value in response.headers.items() if key.lower() == name]
            )
            for value in values:
                stripped = value.strip()
                if value.isascii() and value.isprintable() and stripped:
                    headers.setdefault(name, stripped)
                else:
                    invalid_id = True
        if invalid_id:
            logger.warning("Discarded invalid upstream request ID for %s HTTP %d", phase, response.status_code)
        return cls(
            status_code=response.status_code,
            body=body,
            headers=headers,
            phase=phase,
            truncated=truncated,
        )


def is_cb_reportable_failure(error: BaseException) -> bool:
    """Return True if the error is an instance-side fault that should count toward the circuit breaker.

    HTTP 4xx errors are client errors (e.g. input too long → 400, bad params → 422) and must NOT
    penalize the instance.  HTTP 5xx errors indicate instance health issues.
    Connection-level errors always indicate instance issues.

    Native engines classify request-validation failures as 4xx and engine faults as 5xx.
    The coordinator therefore only needs to inspect the upstream status code.
    """
    if isinstance(error, UpstreamHTTPError):
        return error.status_code >= 500
    if isinstance(error, HTTPException):
        return False
    return True


def is_retryable_upstream_error(error: BaseException) -> bool:
    if isinstance(error, UpstreamHTTPError):
        return error.status_code in RETRYABLE_UPSTREAM_STATUS_CODES
    if isinstance(error, asyncio.CancelledError):
        return False
    return isinstance(
        error,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
            httpx.WriteError,
            httpx.WriteTimeout,
        ),
    )


async def read_bounded_response_body(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """Read a streamed response body up to the given decoded-byte limit.

    Return the bytes read and whether the response exceeded the limit.
    """
    limit = max(limit, 0)
    probe_limit = limit + 1
    body = bytearray()
    chunk_size = min(8192, probe_limit)
    if isinstance(response, httpx.Response):
        chunks = response.aiter_bytes(chunk_size=chunk_size)
    else:
        # Compatibility for lightweight response doubles used by router tests.
        chunks = response.aiter_bytes()
    async for chunk in chunks:
        if not chunk:
            continue
        remaining = probe_limit - len(body)
        body.extend(chunk[:remaining])
        if len(body) >= probe_limit:
            return bytes(body[:limit]), True
    return bytes(body), False


def render_sse_error_chunk(error: Exception) -> bytes | None:
    """Build a post-commit SSE error frame when HTTP error normalization is active."""
    if isinstance(error, UpstreamHTTPError):
        return build_sse_error_chunk(
            error,
            upstream_status=error.status_code,
            upstream_body=error.body,
            upstream_truncated=error.truncated,
            upstream_synthesized=error.synthesized,
        )
    return build_sse_error_chunk(error)


def render_upstream_error(error: UpstreamHTTPError) -> Response:
    # Forward the engine's error body verbatim only when it is complete. A truncated body (engine
    # error exceeded upstream_error_body_max_bytes) may be cut mid-JSON, so forwarding it under the
    # engine's content-type would hand the client an invalid payload; fall back to a self-contained
    # JSON error that still preserves the upstream status code and a bounded preview.
    if error.body and not error.truncated:
        response_cls = Response if error.synthesized else UpstreamPassthroughResponse
        return response_cls(
            content=error.body,
            status_code=error.status_code,
            headers=dict(error.headers),
        )
    return JSONResponse(
        status_code=error.status_code,
        headers={
            name.lower(): value for name, value in error.headers.items() if name.lower() in _FALLBACK_ERROR_HEADERS
        },
        content={
            "error": {
                "message": str(error),
                "type": "upstream_http_error",
                "code": error.status_code,
            }
        },
    )


def render_transport_error(error: httpx.RequestError) -> JSONResponse:
    status_code = (
        status.HTTP_504_GATEWAY_TIMEOUT if isinstance(error, httpx.TimeoutException) else status.HTTP_502_BAD_GATEWAY
    )
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": str(error),
                "type": type(error).__name__,
                "code": status_code,
            }
        },
    )
