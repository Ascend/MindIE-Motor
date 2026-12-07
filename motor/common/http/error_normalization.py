# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import hmac
import json
import secrets
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal

import httpx
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from motor.common.http.security_utils import sanitize_error_message
from motor.common.logger import get_logger
from motor.common.utils.error import INFER_TIMEOUT, RequestCancelledError

logger = get_logger(__name__)

_NORMALIZATION_ACTIVE: ContextVar[bool] = ContextVar("_normalization_active", default=False)
_PASSTHROUGH_SCOPE_KEY = "_motor_http_error_upstream_passthrough"
_PASSTHROUGH_HEADER = b"x-motor-internal-passthrough"
_MISSING = object()
_MAX_ERROR_BODY = 64 * 1024
_INFERENCE_PATHS = {
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/models",
    "/v1/messages",
    "/v1/messages/count_tokens",
}
_OBSERVABILITY_PATHS = {"/observability/inventory", "/observability/metrics", "/observability/alarms"}
_REPLACED_HEADERS = {
    b"content-type",
    b"content-length",
    b"content-encoding",
    b"content-range",
    b"content-md5",
    b"content-digest",
    b"repr-digest",
    b"digest",
    b"etag",
    b"last-modified",
    b"trailer",
    b"transfer-encoding",
}


@dataclass(frozen=True)
class ErrorInfo:
    http_status: int
    message: str
    param: str | None = None
    error_type: str | None = None
    error_code: int | str | None = None


class UpstreamPassthroughResponse(Response):
    """Response passed through verbatim by HTTPErrorNormalizationMiddleware."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        token = scope.get(_PASSTHROUGH_SCOPE_KEY)

        async def mark_passthrough(message: Message) -> None:
            if isinstance(token, bytes) and token and message["type"] == "http.response.start":
                headers = [
                    (name, value) for name, value in message.get("headers", ()) if name.lower() != _PASSTHROUGH_HEADER
                ]
                headers.append((_PASSTHROUGH_HEADER, token))
                message = {**message, "headers": headers}
            await send(message)

        await super().__call__(scope, receive, mark_passthrough)


def _status_message(status: int) -> str:
    if status == 529:
        return "Service overloaded"
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Request failed"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _parse_json_object(content: str | bytes) -> dict[str, object] | None:
    try:
        text = content.decode("utf-8") if isinstance(content, bytes) else content
        payload = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _extract_fields(
    payload: object, *, preserve_render_error: bool
) -> tuple[str | None, object, str | None, int | str | None, bool]:
    if not isinstance(payload, dict):
        return None, None, None, None, False
    error = payload.get("error")
    detail = payload.get("detail")
    error_fields = error if isinstance(error, dict) else {}
    detail_fields = detail if isinstance(detail, dict) else {}
    known_envelope = (
        isinstance(error, (dict, str)) or isinstance(detail, (dict, str)) or isinstance(payload.get("message"), str)
    )
    candidates = (error_fields.get("message"), detail_fields.get("message"), payload.get("message"), detail)
    message = next((value for value in candidates if isinstance(value, str) and value.strip()), None)

    param = error_fields.get("param")
    if preserve_render_error and not isinstance(error, (dict, str)):
        # Render can unwrap a vLLM engine error into detail before FastAPI serializes it.
        raw_type = detail_fields.get("type")
        raw_code = detail_fields.get("code")
        error_type = (raw_type.strip() or None) if isinstance(raw_type, str) else None
        error_code: int | str | None = None
        if isinstance(raw_code, int) and not isinstance(raw_code, bool):
            error_code = raw_code
        elif isinstance(raw_code, str):
            error_code = raw_code.strip() or None
        if error_type is not None:
            return message, detail_fields.get("param"), error_type, error_code, known_envelope

    return message, param, None, None, known_envelope


def _error_info(status: int, headers: Headers, body: bytearray | None, *, preserve_render_error: bool) -> ErrorInfo:
    """Move the original error text into the unified envelope without rewriting it."""
    fallback = ErrorInfo(status, _status_message(status))
    if not body or any(value.strip().lower() != "identity" for value in headers.getlist("content-encoding")):
        return fallback
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return fallback
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    message: str | None = None
    param: object = None
    error_type: str | None = None
    error_code: int | str | None = None
    known_envelope = False
    if media_type == "application/json" or media_type.endswith("+json"):
        parsed = _parse_json_object(text)
        if parsed is not None:
            message, param, error_type, error_code, known_envelope = _extract_fields(
                parsed, preserve_render_error=preserve_render_error
            )
    if message is None:
        # Recognized envelopes with empty messages fall back to the HTTP status phrase instead of
        # re-embedding raw JSON; unknown JSON shapes and plain-text bodies keep their original text.
        message = _status_message(status) if known_envelope else text.strip()
    if not message:
        return fallback
    return ErrorInfo(status, message, param if isinstance(param, str) else None, error_type, error_code)


def _error_payload(
    status: int,
    message: str,
    *,
    param: str | None = None,
    error_type: str | None = None,
    error_code: int | str | None = None,
) -> dict[str, object]:
    return {
        "error": {
            "message": message,
            "type": error_type or _status_message(status),
            "param": param,
            "code": status if error_code is None else error_code,
        }
    }


async def _send_error(
    send: Send,
    status: int,
    raw_headers: list[tuple[bytes, bytes]],
    body: bytearray | None,
    *,
    preserve_render_error: bool,
) -> None:
    headers = Headers(raw=raw_headers)
    info = _error_info(status, headers, body, preserve_render_error=preserve_render_error)
    payload = _error_payload(
        info.http_status,
        info.message,
        param=info.param,
        error_type=info.error_type,
        error_code=info.error_code,
    )
    response_headers = [(key, value) for key, value in raw_headers if key.lower() not in _REPLACED_HEADERS]
    # ASCII escapes also keep malformed Unicode in an error string from breaking the response.
    content = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("ascii")
    response_headers.extend(
        [(b"content-type", b"application/json"), (b"content-length", str(len(content)).encode("ascii"))]
    )
    await send({"type": "http.response.start", "status": status, "headers": response_headers})
    await send({"type": "http.response.body", "body": content})


def _stream_error_status(error: Exception) -> int:
    if isinstance(error, (httpx.TimeoutException, TimeoutError)) or (
        isinstance(error, RequestCancelledError) and error.reason == INFER_TIMEOUT
    ):
        return 504
    if isinstance(error, httpx.RequestError):
        return 502
    if isinstance(error, HTTPException):
        return error.status_code
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    return 500


def build_sse_error_chunk(
    error: Exception,
    *,
    upstream_status: int | None = None,
    upstream_body: bytes | None = None,
    upstream_truncated: bool = False,
    upstream_synthesized: bool = False,
) -> bytes | None:
    """Format a post-commit SSE error frame when HTTP error normalization is active, or return None."""
    if not _NORMALIZATION_ACTIVE.get():
        return None

    if upstream_status is not None and upstream_body and not upstream_truncated and not upstream_synthesized:
        parsed = _parse_json_object(upstream_body)
        if parsed is not None:
            try:
                compact = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            except ValueError:
                compact = None
            if compact is not None:
                stripped = upstream_body.strip()
                if b"\n" not in stripped and b"\r" not in stripped:
                    return b"data: " + stripped + b"\n\n"
                return b"data: " + compact + b"\n\n"

    code = _stream_error_status(error) if upstream_status is None else upstream_status
    raw_msg: str | None = None
    param: str | None = None
    error_type: str | None = None
    error_code: int | str | None = None
    if isinstance(error, HTTPException):
        if isinstance(error.detail, dict):
            extracted_msg, extracted_param, error_type, error_code, _ = _extract_fields(
                {"detail": error.detail}, preserve_render_error=True
            )
            raw_msg = extracted_msg or ""
            if isinstance(extracted_param, str):
                param = extracted_param
        elif isinstance(error.detail, str):
            raw_msg = error.detail
    if raw_msg is None:
        raw_msg = str(error)
    stripped_msg = raw_msg.strip()
    message = (sanitize_error_message(stripped_msg).strip() if stripped_msg else "") or _status_message(code)
    payload = _error_payload(code, message, param=param, error_type=error_type, error_code=error_code)
    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("ascii")
    return b"data: " + encoded + b"\n\n"


class HTTPErrorNormalizationMiddleware:
    """Translate Motor-internal public HTTP errors while passing upstream engine errors through verbatim."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        endpoint: Literal["inference", "observability"],
        max_error_body_bytes: int | Callable[[], int] = _MAX_ERROR_BODY,
    ) -> None:
        self.app = app
        self.inference = endpoint == "inference"
        self._max_error_body_bytes = max_error_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        root_path = scope.get("root_path", "").rstrip("/")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path) :]
        paths = _INFERENCE_PATHS if self.inference else _OBSERVABILITY_PATHS
        if path not in paths:
            await self.app(scope, receive, send)
            return

        max_body = self.max_error_body_bytes
        passthrough_token = secrets.token_hex(16).encode("ascii") if self.inference else None
        pending: tuple[int, list[tuple[bytes, bytes]]] | None = None
        body = bytearray()
        rewritten = False
        disconnected = False

        async def track_disconnect() -> Message:
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def flush(
            response: tuple[int, list[tuple[bytes, bytes]]] | None, content: bytearray | None = None
        ) -> None:
            nonlocal pending, rewritten
            if response is None:
                return
            status, headers = response
            pending = None
            rewritten = True
            if not disconnected:
                await _send_error(send, status, headers, content, preserve_render_error=self.inference)
            body.clear()

        async def adapt(message: Message) -> None:
            nonlocal pending
            if rewritten:
                return  # Swallow any remaining chunks and trailers for the replaced body.
            kind = message["type"]
            if kind == "http.response.start":
                status = message["status"]
                raw_headers = list(message.get("headers", ()))
                headers: list[tuple[bytes, bytes]] = []
                matched_passthrough = False
                for name, value in raw_headers:
                    if name.lower() == _PASSTHROUGH_HEADER:
                        if passthrough_token is not None and hmac.compare_digest(value, passthrough_token):
                            matched_passthrough = True
                        continue
                    headers.append((name, value))
                if len(headers) != len(raw_headers):
                    message = {**message, "headers": headers}
                if 400 <= status < 600 and not matched_passthrough:
                    pending = status, headers
                    return
            elif pending is not None:
                if kind == "http.response.body":
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > max_body:
                        logger.warning(
                            "Error body for HTTP %d on %s exceeded %d bytes; falling back to status phrase",
                            pending[0],
                            path,
                            max_body,
                        )
                        await flush(pending)
                    else:
                        body.extend(chunk)
                        if not message.get("more_body", False):
                            await flush(pending, body)
                else:
                    # An extension can supply a file or trailers in place of a readable error body.
                    await flush(pending)
                return
            await send(message)

        previous_passthrough = scope.get(_PASSTHROUGH_SCOPE_KEY, _MISSING)
        if passthrough_token is not None:
            scope[_PASSTHROUGH_SCOPE_KEY] = passthrough_token
        token = _NORMALIZATION_ACTIVE.set(self.inference)
        try:
            await self.app(scope, track_disconnect, adapt)
        except Exception as error:
            # Preserve the original exception if a fallback send races a disconnect.
            match pending:
                case (status, _) if not isinstance(error, ClientDisconnect):
                    logger.warning("Incomplete HTTP %d error response on %s: %s", status, path, type(error).__name__)
                    try:
                        await flush(pending)
                    except (OSError, ClientDisconnect) as send_error:
                        logger.warning(
                            "Failed to send fallback HTTP %d error response on %s: %s",
                            status,
                            path,
                            type(send_error).__name__,
                        )
            raise
        else:
            await flush(pending)
        finally:
            if passthrough_token is not None:
                if previous_passthrough is _MISSING:
                    scope.pop(_PASSTHROUGH_SCOPE_KEY, None)
                else:
                    scope[_PASSTHROUGH_SCOPE_KEY] = previous_passthrough
            _NORMALIZATION_ACTIVE.reset(token)

    @property
    def max_error_body_bytes(self) -> int:
        configured_limit = self._max_error_body_bytes
        limit = configured_limit() if callable(configured_limit) else configured_limit
        return max(_MAX_ERROR_BODY, limit)
