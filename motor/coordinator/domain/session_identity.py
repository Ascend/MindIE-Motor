# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Resolve request session identity from mainstream harness protocols."""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MAX_SESSION_ID_BYTES = 256

HEADER_SESSION_ID = "x-session-id"
HEADER_PARENT_SESSION_ID = "x-parent-session-id"
HEADER_CLAUDE_SESSION_ID = "x-claude-code-session-id"
HEADER_CLAUDE_AGENT_ID = "x-claude-code-agent-id"
HEADER_CLAUDE_PARENT_AGENT_ID = "x-claude-code-parent-agent-id"
HEADER_CODEX_THREAD_ID = "thread-id"
HEADER_CODEX_PARENT_THREAD_ID = "x-codex-parent-thread-id"
HEADER_DSH_SESSION_ID = "x-deepseek-harness-session-id"

SOURCE_AGENT_HINT = "agent_hint"
SOURCE_X_AGENT_HINT = "x-agent-hint"
SOURCE_CLAUDE_CODE = "claude_code"
SOURCE_CODEX = "codex"
SOURCE_DSH = "dsh"
SOURCE_OPENCODE = "opencode"
SOURCE_RESPONSES_CONVERSATION = "responses_conversation"
SOURCE_RESPONSES_CLIENT_METADATA = "responses_client_metadata"
SOURCE_PARENT_HEADER = "x-parent-session-id"

_SESSION_HEADER_NAMES = frozenset(
    {
        HEADER_SESSION_ID,
        HEADER_PARENT_SESSION_ID,
        HEADER_CLAUDE_SESSION_ID,
        HEADER_CLAUDE_AGENT_ID,
        HEADER_CLAUDE_PARENT_AGENT_ID,
        HEADER_CODEX_THREAD_ID,
        HEADER_CODEX_PARENT_THREAD_ID,
        HEADER_DSH_SESSION_ID,
    }
)


@dataclass(frozen=True, slots=True)
class NativeSessionIdentity:
    """Session identity normalized from one mainstream harness protocol."""

    session_id: str
    parent_session_id: str | None
    source: str


def is_valid_session_id(value: Any) -> bool:
    """Reject malformed identifiers without failing the request."""
    if not isinstance(value, str) or not value.strip():
        return False
    if len(value) > MAX_SESSION_ID_BYTES:
        return False
    if any(unicodedata.category(char) == "Cc" for char in value):
        return False
    try:
        return len(value.encode("utf-8")) <= MAX_SESSION_ID_BYTES
    except UnicodeEncodeError:
        return False


def _normalized_headers(headers: Mapping | None) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        return {}
    normalized: dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        normalized.setdefault(name.lower(), value.strip())
    return normalized


def valid_session_header_value(headers: Mapping | None, name: str) -> str | None:
    """Return a trimmed, valid header value or None."""
    value = _normalized_headers(headers).get(name.lower())
    return value if is_valid_session_id(value) else None


def has_session_identity_headers(headers: Mapping | None) -> bool:
    """Whether the request attempted to carry any supported session identity header."""
    if not isinstance(headers, Mapping):
        return False
    for name, value in headers.items():
        if isinstance(name, str) and name.lower() in _SESSION_HEADER_NAMES and isinstance(value, str) and value.strip():
            return True
    return False


def has_native_session_identity_input(
    headers: Mapping | None,
    request_json: Any,
    request_path: str | None = None,
) -> bool:
    """Whether the request attempted a supported native session identity."""
    if has_session_identity_headers(headers):
        return True
    if not _is_responses_path(request_path) or not isinstance(request_json, dict):
        return False
    for section, fields in (
        ("conversation_params", ("conversation_id",)),
        ("client_metadata", ("thread_id", "session_id")),
    ):
        data = request_json.get(section)
        if isinstance(data, dict) and any(data.get(field) is not None for field in fields):
            return True
    return False


def _different_parent(parent: str | None, session_id: str) -> str | None:
    return parent if parent is not None and parent != session_id else None


def _extract_claude_code(normalized: dict[str, str]) -> NativeSessionIdentity | None:
    root = normalized.get(HEADER_CLAUDE_SESSION_ID)
    if not is_valid_session_id(root):
        return None
    child = normalized.get(HEADER_CLAUDE_AGENT_ID)
    session_id = child if is_valid_session_id(child) and child != root else root
    if session_id == root:
        return NativeSessionIdentity(root, None, SOURCE_CLAUDE_CODE)
    parent = normalized.get(HEADER_CLAUDE_PARENT_AGENT_ID)
    parent = _different_parent(parent if is_valid_session_id(parent) else None, session_id)
    return NativeSessionIdentity(session_id, parent or root, SOURCE_CLAUDE_CODE)


def _extract_codex(normalized: dict[str, str]) -> NativeSessionIdentity | None:
    session_id = normalized.get(HEADER_CODEX_THREAD_ID)
    if not is_valid_session_id(session_id):
        return None
    parent = normalized.get(HEADER_CODEX_PARENT_THREAD_ID)
    parent = _different_parent(parent if is_valid_session_id(parent) else None, session_id)
    return NativeSessionIdentity(session_id, parent, SOURCE_CODEX)


def _extract_dsh(normalized: dict[str, str]) -> NativeSessionIdentity | None:
    session_id = normalized.get(HEADER_DSH_SESSION_ID)
    if not is_valid_session_id(session_id):
        return None
    return NativeSessionIdentity(session_id, None, SOURCE_DSH)


def _extract_opencode(normalized: dict[str, str]) -> NativeSessionIdentity | None:
    session_id = normalized.get(HEADER_SESSION_ID)
    if not is_valid_session_id(session_id):
        return None
    parent = normalized.get(HEADER_PARENT_SESSION_ID)
    parent = _different_parent(parent if is_valid_session_id(parent) else None, session_id)
    return NativeSessionIdentity(session_id, parent, SOURCE_OPENCODE)


def _is_responses_path(request_path: str | None) -> bool:
    if not isinstance(request_path, str):
        return False
    return request_path.strip().strip("/") == "v1/responses"


def _responses_body_value(request_json: Any, section: str, field: str) -> str | None:
    if not isinstance(request_json, dict):
        return None
    data = request_json.get(section)
    if not isinstance(data, dict):
        return None
    value = data.get(field)
    return value if is_valid_session_id(value) else None


def extract_native_session_identity(
    headers: Mapping | None,
    request_json: Any,
    request_path: str | None = None,
) -> NativeSessionIdentity | None:
    """Extract one complete native identity using deterministic harness priority."""
    normalized = _normalized_headers(headers)
    responses_request = _is_responses_path(request_path)

    if responses_request:
        conversation_id = _responses_body_value(request_json, "conversation_params", "conversation_id")
        if conversation_id is not None:
            return NativeSessionIdentity(conversation_id, None, SOURCE_RESPONSES_CONVERSATION)

    for extractor in (_extract_claude_code, _extract_codex, _extract_dsh, _extract_opencode):
        identity = extractor(normalized)
        if identity is not None:
            return identity

    if responses_request:
        thread_id = _responses_body_value(request_json, "client_metadata", "thread_id")
        if thread_id is not None:
            return NativeSessionIdentity(thread_id, None, SOURCE_RESPONSES_CLIENT_METADATA)
        metadata_session_id = _responses_body_value(request_json, "client_metadata", "session_id")
        if metadata_session_id is not None:
            return NativeSessionIdentity(metadata_session_id, None, SOURCE_RESPONSES_CLIENT_METADATA)

    return None
