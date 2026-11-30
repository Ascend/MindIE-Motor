# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""SSE stream handling, token ID cache, and client-facing response stripping for recompute."""

from __future__ import annotations

import json
from typing import Any

import msgspec

from motor.coordinator.models.constants import OpenAIField

PROMPT_TOKEN_IDS = OpenAIField.PROMPT_TOKEN_IDS.value
TOKEN_IDS = OpenAIField.TOKEN_IDS.value
_JSON_FIELD_TOKEN_IDS = f'"{TOKEN_IDS}"'.encode()
_JSON_FIELD_PROMPT_TOKEN_IDS = f'"{PROMPT_TOKEN_IDS}"'.encode()
_JSON_FIELD_LOGPROBS = b'"logprobs"'
_JSON_WHITESPACE = b" \t\r\n"


def _contains_json_field(chunk: bytes, field: bytes) -> bool:
    """Return whether ``field`` occurs as a JSON object key, not as text content."""
    offset = 0
    while True:
        index = chunk.find(field, offset)
        if index < 0:
            return False
        cursor = index + len(field)
        while cursor < len(chunk) and chunk[cursor] in _JSON_WHITESPACE:
            cursor += 1
        if cursor < len(chunk) and chunk[cursor] == ord(":"):
            return True
        offset = index + 1


def stream_chunk_needs_sampling_parse(chunk: bytes) -> bool:
    """Return True when a chunk may carry precision-sampling fields worth parsing."""
    return (
        _contains_json_field(chunk, _JSON_FIELD_TOKEN_IDS)
        or _contains_json_field(chunk, _JSON_FIELD_PROMPT_TOKEN_IDS)
        or _contains_json_field(chunk, _JSON_FIELD_LOGPROBS)
    )


def _compact_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` to compact UTF-8 JSON bytes (hot path: SSE chunk re-encode).

    Prefer :func:`msgspec.json.encode` over :func:`json.dumps` for lower CPU;
    fall back if the value is not encodable (exotic types).
    """
    try:
        return msgspec.json.encode(obj)
    except Exception:
        return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def parse_stream_chunk_json(chunk: bytes, logger: Any | None = None) -> dict | None:
    """Parse one SSE/data line to JSON; return None if not JSON object."""
    try:
        chunk_str = chunk.decode("utf-8").strip()
    except UnicodeDecodeError:
        if logger is not None:
            logger.debug("Skipping chunk: %s", chunk)
        return None

    if not chunk_str:
        return None

    # Chat/Completions commonly emits a single ``data:`` line per frame.
    # Responses emits named SSE events instead::
    #
    #     event: response.output_text.delta
    #     data: {...}
    #
    # The router receives the complete frame, so locate its data line instead
    # of requiring the frame itself to start with ``data:``.
    data_line = next((line for line in chunk_str.splitlines() if line.startswith("data:")), None)
    if data_line is not None:
        chunk_str = data_line[len("data:") :].lstrip(" ")

    try:
        return json.loads(chunk_str)
    except json.JSONDecodeError:
        if logger is not None:
            logger.debug("Skipping chunk str: %s", chunk_str)
        return None


def strip_openai_token_id_fields_for_client(
    obj: dict,
    *,
    client_return_token_ids: bool = False,
    preserve_chat_token_id_keys: bool = False,
) -> None:
    """Hide unrequested token IDs and normalize the engine stop reason in place."""
    preserve_keys = preserve_chat_token_id_keys and obj.get("object") in ("chat.completion", "chat.completion.chunk")
    if not client_return_token_ids:
        if preserve_keys and OpenAIField.PROMPT_TOKEN_IDS in obj:
            obj[OpenAIField.PROMPT_TOKEN_IDS] = None
        else:
            obj.pop(OpenAIField.PROMPT_TOKEN_IDS, None)
    for ch in obj.get(OpenAIField.CHOICES) or []:
        if isinstance(ch, dict):
            if not client_return_token_ids:
                if preserve_keys and OpenAIField.TOKEN_IDS in ch:
                    ch[OpenAIField.TOKEN_IDS] = None
                else:
                    ch.pop(OpenAIField.TOKEN_IDS, None)
                ch.pop(OpenAIField.PROMPT_TOKEN_IDS, None)
            if ch.get("stop_reason") == "recomputed":
                ch["stop_reason"] = "stop"


def encode_stream_chunk_bytes(original_chunk: bytes, chunk_json: dict) -> bytes:
    """Re-serialize one SSE ``data:`` line or a raw JSON line after in-place edits to ``chunk_json``."""
    original_text = original_chunk.decode("utf-8", errors="replace")
    raw = original_text.strip()
    payload = _compact_json_bytes(chunk_json)
    if any(line.startswith("data:") for line in raw.splitlines()):
        # Preserve named ``event:`` lines and original line endings while
        # replacing only the JSON-bearing data line.
        encoded_lines: list[bytes] = []
        for line in original_text.splitlines(keepends=True):
            line_body = line.rstrip("\r\n")
            line_ending = line[len(line_body) :]
            if line_body.startswith("data:"):
                encoded_lines.append(b"data: " + payload + line_ending.encode())
            else:
                encoded_lines.append(line.encode())
        return b"".join(encoded_lines)
    if raw.startswith("data: "):
        line_b = b"data: " + payload
    else:
        line_b = payload
    if original_chunk.endswith(b"\r\n\r\n"):
        suffix = b"\r\n\r\n"
    elif original_chunk.endswith(b"\n\n"):
        suffix = b"\n\n"
    elif original_chunk.endswith(b"\r\n"):
        suffix = b"\r\n"
    elif original_chunk.endswith(b"\n"):
        suffix = b"\n"
    else:
        suffix = b""
    return line_b + suffix


def update_token_id_cache(request_info: dict, chunk_json: dict) -> None:
    """Accumulate ``return_token_ids`` response fields into ``request_info`` (mutates in place).

    - Root ``prompt_token_ids``: set ``cached_prompt_token_ids`` once (first non-null list).
    - ``choices[0].prompt_token_ids`` (Completion stream): promoted when root is absent.
    - ``choices[0].token_ids``: extend ``cached_output_token_ids`` when a list.
    - ``choices[0].delta.content`` (Chat) or ``choices[0].text`` (Completion):
      accumulate chunks for content-free output structure summarization.
    """
    pti = chunk_json.get(OpenAIField.PROMPT_TOKEN_IDS)
    if pti is None:
        choices = chunk_json.get(OpenAIField.CHOICES) or []
        if choices and isinstance(choices[0], dict):
            pti = choices[0].get(OpenAIField.PROMPT_TOKEN_IDS)
    if isinstance(pti, (list, tuple)) and request_info.get("cached_prompt_token_ids") is None:
        request_info["cached_prompt_token_ids"] = list(pti)

    choices = chunk_json.get(OpenAIField.CHOICES) or []
    if not choices:
        return
    c0 = choices[0]
    token_ids = c0.get(OpenAIField.TOKEN_IDS)
    if isinstance(token_ids, list):
        request_info.setdefault("cached_output_token_ids", []).extend(token_ids)
    # Accumulate output text: Chat API uses delta.content, Completion uses text.
    chunk_text = None
    delta = c0.get(OpenAIField.DELTA)
    if isinstance(delta, dict):
        chunk_text = delta.get(OpenAIField.CONTENT)
    if chunk_text is None:
        chunk_text = c0.get(OpenAIField.TEXT)
    if isinstance(chunk_text, str) and chunk_text:
        request_info.setdefault("cached_output_text_chunks", []).append(chunk_text)


def strip_stream_chunk_bytes_for_client(
    chunk: bytes,
    *,
    client_return_token_ids: bool = False,
    preserve_chat_token_id_keys: bool = False,
) -> bytes:
    """Strip token id fields from one stream chunk (SSE or raw JSON line)."""
    chunk_json = parse_stream_chunk_json(chunk, logger=None)
    if chunk_json is None:
        try:
            text = chunk.decode("utf-8", errors="replace").strip()
        except Exception:
            text = ""
        if "[DONE]" in text:
            return chunk
        return b""
    strip_openai_token_id_fields_for_client(
        chunk_json,
        client_return_token_ids=client_return_token_ids,
        preserve_chat_token_id_keys=preserve_chat_token_id_keys,
    )
    return encode_stream_chunk_bytes(chunk, chunk_json)


def strip_nonstream_response_body_for_client(
    body: dict,
    *,
    client_return_token_ids: bool = False,
    preserve_chat_token_id_keys: bool = False,
) -> None:
    """Strip token id fields from a non-streaming OpenAI-style JSON body (mutates ``body``)."""
    strip_openai_token_id_fields_for_client(
        body,
        client_return_token_ids=client_return_token_ids,
        preserve_chat_token_id_keys=preserve_chat_token_id_keys,
    )
