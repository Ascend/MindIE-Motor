# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for native harness session identity extraction and validation."""

import pytest

from motor.coordinator.domain.session_identity import (
    MAX_SESSION_ID_BYTES,
    SOURCE_CLAUDE_CODE,
    SOURCE_CODEX,
    SOURCE_DSH,
    SOURCE_OPENCODE,
    SOURCE_RESPONSES_CLIENT_METADATA,
    SOURCE_RESPONSES_CONVERSATION,
    extract_native_session_identity,
    has_native_session_identity_input,
    is_valid_session_id,
)


def test_claude_code_root_identity():
    identity = extract_native_session_identity({"x-claude-code-session-id": "claude-root"}, {})

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "claude-root",
        None,
        SOURCE_CLAUDE_CODE,
    )


def test_claude_code_child_uses_agent_id_and_parent_agent_id():
    identity = extract_native_session_identity(
        {
            "x-claude-code-session-id": "claude-root",
            "x-claude-code-agent-id": "claude-child",
            "x-claude-code-parent-agent-id": "claude-parent",
        },
        {},
    )

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "claude-child",
        "claude-parent",
        SOURCE_CLAUDE_CODE,
    )


def test_claude_code_child_infers_root_parent_when_parent_header_missing():
    identity = extract_native_session_identity(
        {
            "x-claude-code-session-id": "claude-root",
            "x-claude-code-agent-id": "claude-child",
        },
        {},
    )

    assert identity is not None
    assert identity.session_id == "claude-child"
    assert identity.parent_session_id == "claude-root"


@pytest.mark.parametrize(
    "headers",
    [
        {"x-claude-code-session-id": "claude-root", "x-claude-code-parent-agent-id": "claude-parent"},
        {
            "x-claude-code-session-id": "claude-root",
            "x-claude-code-agent-id": "claude-root",
            "x-claude-code-parent-agent-id": "claude-parent",
        },
    ],
)
def test_claude_code_root_ignores_parent_agent_header(headers):
    identity = extract_native_session_identity(headers, {})

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "claude-root",
        None,
        SOURCE_CLAUDE_CODE,
    )


def test_codex_root_and_child_identity():
    root = extract_native_session_identity({"thread-id": "codex-root"}, {})
    child = extract_native_session_identity(
        {"thread-id": "codex-child", "x-codex-parent-thread-id": "codex-root"},
        {},
    )

    assert root is not None
    assert (root.session_id, root.parent_session_id, root.source) == ("codex-root", None, SOURCE_CODEX)
    assert child is not None
    assert (child.session_id, child.parent_session_id, child.source) == (
        "codex-child",
        "codex-root",
        SOURCE_CODEX,
    )


def test_dsh_native_identity():
    identity = extract_native_session_identity({"x-deepseek-harness-session-id": "dsh-session"}, {})

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "dsh-session",
        None,
        SOURCE_DSH,
    )


def test_opencode_identity():
    identity = extract_native_session_identity(
        {"x-session-id": "opencode-child", "x-parent-session-id": "opencode-root"},
        {},
    )

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "opencode-child",
        "opencode-root",
        SOURCE_OPENCODE,
    )


def test_native_source_priority_is_deterministic():
    headers = {
        "x-claude-code-session-id": "claude",
        "thread-id": "codex",
        "x-deepseek-harness-session-id": "dsh",
        "x-session-id": "opencode",
    }

    identity = extract_native_session_identity(headers, {})

    assert identity is not None
    assert (identity.session_id, identity.source) == ("claude", SOURCE_CLAUDE_CODE)

    del headers["x-claude-code-session-id"]
    identity = extract_native_session_identity(headers, {})
    assert identity is not None and (identity.session_id, identity.source) == ("codex", SOURCE_CODEX)

    del headers["thread-id"]
    identity = extract_native_session_identity(headers, {})
    assert identity is not None and (identity.session_id, identity.source) == ("dsh", SOURCE_DSH)

    del headers["x-deepseek-harness-session-id"]
    identity = extract_native_session_identity(headers, {})
    assert identity is not None and (identity.session_id, identity.source) == ("opencode", SOURCE_OPENCODE)


@pytest.mark.parametrize("path", ["/v1/responses", "v1/responses", "/v1/responses/"])
def test_responses_body_conversation_id_beats_native_headers(path):
    payload = {
        "conversation_params": {"conversation_id": "responses-conversation"},
        "client_metadata": {"thread_id": "metadata-thread", "session_id": "metadata-session"},
    }
    headers = {"thread-id": "codex-thread", "x-session-id": "opencode-session"}

    identity = extract_native_session_identity(headers, payload, path)

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "responses-conversation",
        None,
        SOURCE_RESPONSES_CONVERSATION,
    )


def test_responses_header_beats_client_metadata():
    payload = {"client_metadata": {"thread_id": "metadata-thread"}}

    identity = extract_native_session_identity({"thread-id": "codex-thread"}, payload, "/v1/responses")

    assert identity is not None
    assert (identity.session_id, identity.source) == ("codex-thread", SOURCE_CODEX)


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"thread_id": "metadata-thread", "session_id": "metadata-session"}, "metadata-thread"),
        ({"session_id": "metadata-session"}, "metadata-session"),
    ],
)
def test_responses_client_metadata_fallbacks(metadata, expected):
    identity = extract_native_session_identity({}, {"client_metadata": metadata}, "/v1/responses")

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        expected,
        None,
        SOURCE_RESPONSES_CLIENT_METADATA,
    )


def test_responses_body_fields_are_ignored_for_non_responses_path():
    payload = {
        "conversation_params": {"conversation_id": "responses-conversation"},
        "client_metadata": {"thread_id": "metadata-thread"},
    }

    assert extract_native_session_identity({}, payload, "/v1/chat/completions") is None
    assert extract_native_session_identity({}, payload, "/foo/v1/responses") is None


def test_responses_invalid_conversation_id_falls_back_to_native_header():
    payload = {"conversation_params": {"conversation_id": "s" * (MAX_SESSION_ID_BYTES + 1)}}

    identity = extract_native_session_identity({"thread-id": "codex-thread"}, payload, "/v1/responses")

    assert identity is not None
    assert (identity.session_id, identity.parent_session_id, identity.source) == (
        "codex-thread",
        None,
        SOURCE_CODEX,
    )


def test_native_session_identity_input_detects_responses_attempts():
    assert has_native_session_identity_input({"thread-id": "codex"}, {}, "/v1/chat/completions")
    assert has_native_session_identity_input({}, {"conversation_params": {"conversation_id": ""}}, "/v1/responses")
    assert has_native_session_identity_input({}, {"client_metadata": {"thread_id": 123}}, "/v1/responses")
    assert not has_native_session_identity_input(
        {}, {"conversation_params": {"conversation_id": None}}, "/v1/responses"
    )
    assert not has_native_session_identity_input({}, {"client_metadata": {}}, "/v1/responses")
    assert not has_native_session_identity_input(
        {},
        {"conversation_params": {"conversation_id": "ignored"}},
        "/v1/chat/completions",
    )


@pytest.mark.parametrize(
    "value, expected",
    [
        ("session-1", True),
        ("s" * MAX_SESSION_ID_BYTES, True),
        ("中" * 85, True),
        ("s" * (MAX_SESSION_ID_BYTES + 1), False),
        ("中" * 86, False),
        ("", False),
        ("   ", False),
        ("line\nbreak", False),
        ("nul\x00byte", False),
        (None, False),
        (123, False),
    ],
)
def test_session_id_validation(value, expected):
    assert is_valid_session_id(value) is expected
