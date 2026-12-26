# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of MulanPSL2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Unit tests for agent hint parsing and normalization."""

import base64
import json
import logging
import pytest
from pydantic import ValidationError

from motor.coordinator.domain.agent_hint import (
    CacheControl,
    ContextEdit,
    SessionControl,
    agent_hint_implies_manage_request,
    apply_session_control_autofill,
    ensure_minimum_messages_for_session_edits,
    parse_agent_hint,
    parse_manage_request,
    session_control_implies_manage_request,
)
from motor.coordinator.domain.session_identity import (
    SOURCE_AGENT_HINT,
    SOURCE_CLAUDE_CODE,
    SOURCE_CODEX,
    SOURCE_DSH,
    SOURCE_OPENCODE,
    SOURCE_RESPONSES_CLIENT_METADATA,
    SOURCE_RESPONSES_CONVERSATION,
)


def test_parse_agent_hint_resolves_header_ids_and_preserves_extensions():
    """Body flat IDs take precedence over x-session-id fallback headers; extensions stay available."""
    hint = parse_agent_hint(
        {"agent_hint": {"session_id": "body-session", "extension": {"enabled": True}}},
        headers={"x-session-id": "header-session", "x-parent-session-id": "header-parent"},
    )

    assert hint.session_id == "body-session"
    assert hint.parent_session_id == "header-parent"
    assert hint.session_source == SOURCE_AGENT_HINT
    assert hint.raw_extra == {"extension": {"enabled": True}}


def test_parse_agent_hint_preserves_nested_extension_fields():
    """Unknown fields inside known blocks stay addressable by dotted path."""
    hint = parse_agent_hint(
        {
            "messages": [],
            "agent_hint": {
                "session": {"session_id": "s-ext", "vendor_flag": True},
                "context_management": {
                    "manage_request": True,
                    "edits": [{"type": "offload", "target": "session", "vendor_edit": 7}],
                    "vendor_policy": "keep",
                },
            },
        },
    )

    assert hint.session_id == "s-ext"
    assert hint.raw_extra["session.vendor_flag"] is True
    assert hint.raw_extra["context_management.vendor_policy"] == "keep"
    assert hint.raw_extra["context_management.edits[0].vendor_edit"] == 7


def test_parse_agent_hint_complements_single_session_id():
    """A single valid identifier is mirrored to the missing identifier field."""
    hint = parse_agent_hint({"agent_hint": {"parent_session_id": "session-1"}})

    assert (hint.session_id, hint.parent_session_id) == ("session-1", "session-1")


@pytest.mark.parametrize(
    "ttl, expected",
    [("not-a-number", 300), (0, 60), (7200, 3600), (600, 600)],
)
def test_cache_control_normalizes_ttl(ttl, expected):
    """TTL input is converted to an integer and clamped to the supported range."""
    assert CacheControl(ttl=ttl).ttl == expected


def test_parse_agent_hint_drops_invalid_cache_offset_and_server_fields():
    """Message offsets outside the request are rejected and server coordinates are ignored."""
    hint = parse_agent_hint(
        {
            "messages": [{"role": "user"}],
            "agent_hint": {
                "session_id": "s",
                "cache_control": {"msg_offset": 2, "block_offset": 99},
            },
        }
    )

    assert hint.cache_control is None


def test_parse_agent_hint_filters_invalid_context_edits_by_message_and_tool_bounds():
    """Only edits with valid half-open ranges for their target are retained."""
    hint = parse_agent_hint(
        {
            "messages": [{"role": "user"}, {"role": "assistant"}],
            "tools": [{"type": "function"}],
            "agent_hint": {
                "session_id": "s",
                "context_management": {
                    "edits": [
                        {"type": "offload", "start": 0, "end": 1},
                        {"type": "evict", "target": "tools", "start": 0, "end": 1},
                        {"type": "prefetch", "start": 2, "end": 2},
                        {"type": "offload", "start": 0, "end": 2, "target": "tools"},
                    ]
                },
            },
        }
    )

    assert hint.context_management is not None
    assert [(edit.type, edit.target) for edit in hint.context_management.edits] == [
        ("offload", "session"),
        ("evict", "tools"),
    ]


def test_context_edit_requires_supported_type():
    """Unsupported context operations fail schema validation rather than being executed."""
    with pytest.raises(ValidationError):
        ContextEdit(type="delete")


def test_ensure_minimum_messages_injects_session_edit_messages():
    """Management session edits receive safe placeholder messages when the body omits them."""
    request_json = {"agent_hint": {"context_management": {"manage_request": True, "edits": [{"type": "evict"}]}}}
    req_data = {}

    ensure_minimum_messages_for_session_edits(request_json, req_data)

    assert len(request_json["messages"]) == 2
    assert req_data["messages"] is request_json["messages"]
    assert [message["role"] for message in request_json["messages"]] == ["system", "user"]


@pytest.mark.parametrize(
    "api, initial, expected",
    [
        ("/v1/responses", {}, [{"role": "user", "content": "context management messages"}]),
        ("/v1/responses", {"input": ""}, "context management messages"),
        ("/v1/responses", {"input": []}, [{"role": "user", "content": "context management messages"}]),
        ("/v1/messages", {}, [{"role": "user", "content": "context management messages"}]),
        ("/v1/messages", {"messages": []}, [{"role": "user", "content": "context management messages"}]),
    ],
)
def test_ensure_minimum_messages_uses_api_specific_payload(api, initial, expected):
    """Responses and Anthropic bodies receive only their own minimal message shape."""
    request_json = {
        **initial,
        "agent_hint": {"context_management": {"manage_request": True, "edits": [{"type": "evict"}]}},
    }
    req_data = dict(request_json)

    ensure_minimum_messages_for_session_edits(request_json, req_data, api=api)

    field = "input" if api.endswith("/responses") else "messages"
    assert request_json[field] == expected
    assert req_data[field] == expected


def test_ensure_minimum_messages_never_injects_into_completions():
    """Legacy completions must not gain a chat messages field."""
    request_json = {
        "prompt": "hello",
        "agent_hint": {"context_management": {"manage_request": True, "edits": [{"type": "evict"}]}},
    }
    req_data = dict(request_json)

    ensure_minimum_messages_for_session_edits(request_json, req_data, api="/v1/completions")

    assert "messages" not in request_json
    assert "messages" not in req_data


def test_ensure_minimum_messages_does_not_change_non_management_request():
    """Ordinary requests and non-session edits keep their original message payload."""
    messages = [{"role": "user", "content": "hello"}]
    request_json = {
        "messages": messages,
        "agent_hint": {"context_management": {"manage_request": False, "edits": [{"type": "evict"}]}},
    }
    req_data = {"messages": messages}

    ensure_minimum_messages_for_session_edits(request_json, req_data)

    assert request_json["messages"] == messages
    assert req_data["messages"] == messages


def test_session_control_requires_supported_type():
    """Unsupported session lifecycle operations fail schema validation."""
    with pytest.raises(ValidationError):
        SessionControl(type="restart")


@pytest.mark.parametrize(
    "sc_type, expected_edit_type",
    [
        ("pause", "offload"),
        ("stop", "evict"),
        ("compact", "evict"),
        ("resume", "prefetch"),
    ],
)
def test_apply_session_control_autofill_injects_context_management(sc_type, expected_edit_type):
    """pause/stop/compact/resume translate into a session-targeted manage-request."""
    request_json = {"agent_hint": {"session_control": {"type": sc_type}}}

    apply_session_control_autofill(request_json)

    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": expected_edit_type, "target": "session"}],
    }
    assert request_json["agent_hint"]["session_control"] == {"type": sc_type}


def test_apply_session_control_autofill_start_injects_nothing():
    """'start' only declares a session start; no context management is synthesized."""
    request_json = {"agent_hint": {"session_control": {"type": "start"}}}

    apply_session_control_autofill(request_json)

    assert "context_management" not in request_json["agent_hint"]
    assert request_json["agent_hint"]["session_control"] == {"type": "start"}


def test_apply_session_control_autofill_body_session_state_fallback():
    """Nested body session.state drives autofill when no explicit control exists."""
    request_json = {"agent_hint": {"session": {"state": "resume"}}}

    apply_session_control_autofill(request_json)

    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "prefetch", "target": "session"}],
    }


@pytest.mark.parametrize(
    "session_control",
    [
        {"type": "start"},
        {"type": "pause"},
        {"type": "restart"},
        {"type": None},
        "garbage",
    ],
)
def test_apply_session_control_autofill_canonical_state_wins_over_legacy(session_control):
    request_json = {
        "agent_hint": {
            "session": {"state": "stop"},
            "session_control": session_control,
        }
    }

    apply_session_control_autofill(request_json)

    assert "session_control" not in request_json["agent_hint"]
    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "evict", "target": "session"}],
    }


def test_apply_session_control_autofill_canonical_start_drops_legacy_stop():
    request_json = {
        "agent_hint": {
            "session": {"state": "start"},
            "session_control": {"type": "stop"},
        }
    }

    apply_session_control_autofill(request_json)

    assert "session_control" not in request_json["agent_hint"]
    assert "context_management" not in request_json["agent_hint"]


@pytest.mark.parametrize("state", [{"vendor": "x"}, ["resume"]])
def test_apply_session_control_autofill_ignores_non_string_body_state(state):
    """Malformed session.state must be treated as absent, not crash membership checks."""
    request_json = {"agent_hint": {"session": {"state": state}}}

    apply_session_control_autofill(request_json)

    assert "session_control" not in request_json["agent_hint"]
    assert "context_management" not in request_json["agent_hint"]


def test_apply_session_control_autofill_conflict_keeps_context_management():
    """Legacy semantics: explicit session-targeted context_management wins."""
    request_json = {
        "agent_hint": {
            "session_control": {"type": "stop"},
            "context_management": {"manage_request": True, "edits": [{"type": "offload"}]},
        }
    }

    apply_session_control_autofill(request_json)

    assert "session_control" not in request_json["agent_hint"]
    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "offload"}],
    }


@pytest.mark.parametrize(
    "cm_value",
    [
        {},
        None,
        {"manage_request": True},  # no usable edits -> _parse_context_management returns None
        {"manage_request": False},  # no edits -> _parse_context_management returns None
        {
            "manage_request": False,
            "edits": [{"type": "evict", "target": "session"}],
        },  # explicitly inactive context_management must not block session_control
        "garbage",
        42,
    ],
)
def test_apply_session_control_autofill_invalid_cm_preserves_session_control(cm_value):
    """Invalid / empty / non-dict context_management must NOT block session_control autofill.

    Regression: previously, presence of the ``context_management`` key alone
    triggered the CONFLICT branch and dropped ``session_control``, leaving a
    non-empty ``messages`` request to be executed as plain inference while the
    client intent (e.g. ``stop``) was silently ignored.
    """
    request_json = {
        "agent_hint": {
            "session_control": {"type": "stop"},
            "context_management": cm_value,
        }
    }

    apply_session_control_autofill(request_json)

    # session_control must be honored: autofill injected a session-targeted evict edit
    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "evict", "target": "session"}],
    }
    # the original session_control hint is preserved (consistent with the
    # ACTIONABLE branch for a session_control-only request)
    assert request_json["agent_hint"]["session_control"] == {"type": "stop"}


@pytest.mark.parametrize("manage_request", [True, False])
def test_apply_session_control_autofill_preserves_non_session_context_edits(manage_request):
    """Lifecycle autofill must extend, not overwrite, explicit non-session edits."""
    original_edit = {"type": "evict", "target": "messages", "vendor": 7}
    request_json = {
        "agent_hint": {
            "session_control": {"type": "pause"},
            "context_management": {
                "manage_request": manage_request,
                "edits": [original_edit],
                "vendor_policy": "keep",
            },
        }
    }

    apply_session_control_autofill(request_json)

    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [original_edit, {"type": "offload", "target": "session"}],
        "vendor_policy": "keep",
    }


def test_apply_session_control_autofill_preserves_fields_without_edits_list():
    """Malformed edits must not discard unrelated explicit context_management fields."""
    request_json = {
        "agent_hint": {
            "session_control": {"type": "pause"},
            "context_management": {
                "manage_request": False,
                "edits": "invalid",
                "vendor_policy": "keep",
            },
        }
    }

    apply_session_control_autofill(request_json)

    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "offload", "target": "session"}],
        "vendor_policy": "keep",
    }


def test_apply_session_control_autofill_dedupes_existing_session_edit():
    """Repeating an inactive session edit must not duplicate it after enablement."""
    request_json = {
        "agent_hint": {
            "session_control": {"type": "stop"},
            "context_management": {
                "manage_request": False,
                "edits": [{"type": "evict", "target": "session", "vendor": 7}],
            },
        }
    }

    apply_session_control_autofill(request_json)

    assert request_json["agent_hint"]["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "evict", "target": "session", "vendor": 7}],
    }


def test_apply_session_control_autofill_drops_invalid_type():
    """Unsupported types are dropped instead of being executed."""
    request_json = {"agent_hint": {"session_control": {"type": "restart"}}}

    apply_session_control_autofill(request_json)

    assert "session_control" not in request_json["agent_hint"]
    assert "context_management" not in request_json["agent_hint"]


@pytest.mark.parametrize(
    "sc_data",
    [
        {"type": None},
        {"type": 42},
        {},
    ],
)
def test_apply_session_control_autofill_drops_malformed_type(sc_data):
    """Missing / None / non-string type degrades to a dropped hint, never a crash."""
    request_json = {"agent_hint": {"session_control": sc_data}}

    apply_session_control_autofill(request_json)

    assert "session_control" not in request_json["agent_hint"]
    assert "context_management" not in request_json["agent_hint"]


def test_apply_session_control_autofill_logs_type(caplog):
    """Every valid session_control request must log the resolved type and raw session_id."""
    request_json = {
        "agent_hint": {
            "session_id": "s-001",
            "session_control": {"type": "pause"},
        }
    }

    with caplog.at_level("INFO", logger="motor.coordinator.domain.agent_hint"):
        apply_session_control_autofill(request_json)

    assert "session_control.type=pause" in caplog.text
    assert "session_id=s-001" in caplog.text


def test_apply_session_control_autofill_logs_type_without_session_id(caplog):
    """Missing session_id is rendered as None; do not crash and keep the field name."""
    request_json = {"agent_hint": {"session_control": {"type": "pause"}}}

    with caplog.at_level("INFO", logger="motor.coordinator.domain.agent_hint"):
        apply_session_control_autofill(request_json)

    assert "session_control.type=pause" in caplog.text
    assert "session_id=None" in caplog.text


def test_apply_session_control_autofill_ignores_missing_or_malformed():
    """Requests without a dict session_control are left untouched."""
    no_agent_hint = {"messages": []}
    apply_session_control_autofill(no_agent_hint)
    assert no_agent_hint == {"messages": []}

    non_dict = {"agent_hint": {"session_control": "pause"}}
    apply_session_control_autofill(non_dict)
    assert "session_control" not in non_dict["agent_hint"]
    assert "context_management" not in non_dict["agent_hint"]


@pytest.mark.parametrize(
    "agent_hint, expected",
    [
        ({"session_control": {"type": "pause"}}, True),
        ({"session_control": {"type": "stop"}}, True),
        ({"session_control": {"type": "compact"}}, True),
        ({"session_control": {"type": "resume"}}, True),
        ({"session_control": {"type": "start"}}, False),
        ({"session_control": {"type": "restart"}}, False),
        ({"session_control": {"type": None}}, False),
        ({"session_control": {"type": 42}}, False),
        ({"session_control": {}}, False),
        ({"session_control": "pause"}, False),
        ({}, False),
        # raw context_management without a session-targeted edit does NOT block session_control
        # (the cm would be dropped downstream anyway); session_control must still imply a manage-request.
        ({"session_control": {"type": "stop"}, "context_management": {"manage_request": True}}, True),
        (
            {
                "session_control": {"type": "stop"},
                "context_management": {"manage_request": False, "edits": [{"type": "evict", "target": "session"}]},
            },
            True,
        ),
        ({"session_control": {"type": "stop"}, "context_management": {}}, True),
        ({"session_control": {"type": "stop"}, "context_management": None}, True),
        ({"session_control": {"type": "stop"}, "context_management": "garbage"}, True),
        # a valid session-targeted manage request still wins via mutual exclusion
        (
            {
                "session_control": {"type": "stop"},
                "context_management": {"manage_request": True, "edits": [{"type": "offload"}]},
            },
            False,
        ),
    ],
)
def test_session_control_implies_manage_request(agent_hint, expected):
    """Only pause/stop/compact/resume (without a valid raw context_management) imply a manage-request."""
    assert session_control_implies_manage_request(agent_hint) is expected


@pytest.mark.parametrize(
    "agent_hint, expected",
    [
        # explicit context_management path
        ({"context_management": {"manage_request": True, "edits": [{"type": "evict", "target": "session"}]}}, True),
        ({"context_management": {"manage_request": True, "edits": [{"type": "evict"}]}}, True),
        ({"context_management": {"manage_request": True, "edits": [{"type": "evict", "target": "messages"}]}}, False),
        ({"context_management": {"manage_request": False, "edits": [{"type": "evict", "target": "session"}]}}, False),
        ({"context_management": {"manage_request": True}}, False),
        # session_control path
        ({"session_control": {"type": "pause"}}, True),
        ({"session_control": {"type": "stop"}}, True),
        ({"session_control": {"type": "start"}}, False),
        ({"session_control": {"type": "restart"}}, False),
        # invalid / empty raw cm is NOT a conflict; session_control still implies a manage-request
        (
            {
                "session_control": {"type": "stop"},
                "context_management": {"manage_request": True, "edits": []},
            },
            True,
        ),
        ({"session_control": "pause"}, False),
        # normalized nested lifecycle state is also actionable
        ({"session": {"state": "pause"}}, True),
        ({"session": {"state": "start"}}, False),
        ({"session": {"state": ["stop"]}}, False),
        ({}, False),
    ],
)
def test_agent_hint_implies_manage_request(agent_hint, expected):
    """The single predicate covers both the explicit cm path and the session_control path."""
    assert agent_hint_implies_manage_request(agent_hint) is expected


def test_negative_latency_sensitivity_is_warned_once(caplog):
    """The legacy slot must not be parsed and warned about a second time."""
    with caplog.at_level(logging.WARNING):
        hint = parse_agent_hint({"agent_hint": {"latency_control": {"latency_sensitivity": -5}}})

    assert hint.latency_control is None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "latency_control.latency_sensitivity=-5" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_parse_agent_hint_session_control_after_autofill():
    """Dispatch order (autofill then parse) populates both session_control and context_management."""
    request_json = {"agent_hint": {"session_id": "s", "session_control": {"type": "resume"}}}

    apply_session_control_autofill(request_json)
    hint = parse_agent_hint(request_json)

    assert hint.session_control is not None
    assert hint.session_control.type == "resume"
    assert hint.context_management is not None
    assert hint.context_management.manage_request is True
    assert [(edit.type, edit.target) for edit in hint.context_management.edits] == [("prefetch", "session")]
    assert "session_control" not in hint.raw_extra


def test_parse_agent_hint_drops_invalid_session_control():
    """parse_agent_hint alone drops session_control with an unsupported type."""
    hint = parse_agent_hint({"agent_hint": {"session_control": {"type": "nope"}}})

    assert hint.session_control is None
    assert hint.context_management is None


def test_session_control_autofill_then_minimum_messages_injection():
    """Autofill must run before message injection so empty session-control requests get placeholders."""
    request_json = {"agent_hint": {"session_control": {"type": "stop"}}}
    req_data = request_json.copy()

    apply_session_control_autofill(request_json)
    ensure_minimum_messages_for_session_edits(request_json, req_data)

    assert len(request_json["messages"]) == 2
    assert [message["role"] for message in request_json["messages"]] == ["system", "user"]


def test_parse_agent_hint_resolves_lowercase_headers_from_real_request():
    """Regression: Starlette normalizes header keys to lowercase; parse_agent_hint
    must read lowercase keys (matches the real Request.headers path used in dispatch).
    """
    from starlette.datastructures import Headers

    # Simulate exactly what dispatch.py passes: dict(raw_request.headers).
    # ASGI servers (uvicorn/hypercorn) deliver lowercase header bytes.
    raw_request_headers = Headers(raw=[(b"x-session-id", b"req-sess"), (b"x-parent-session-id", b"req-parent")])
    headers_dict = dict(raw_request_headers)

    hint = parse_agent_hint({"agent_hint": {}}, headers=headers_dict)

    assert hint.session_id == "req-sess"
    assert hint.parent_session_id == "req-parent"
    assert hint.session_source == "opencode"


def test_parse_agent_hint_resolves_claude_child_identity():
    hint = parse_agent_hint(
        {"messages": []},
        headers={
            "x-claude-code-session-id": "claude-root",
            "x-claude-code-agent-id": "claude-child",
            "x-claude-code-parent-agent-id": "claude-parent",
        },
    )

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (
        "claude-child",
        "claude-parent",
        SOURCE_CLAUDE_CODE,
    )


@pytest.mark.parametrize(
    "headers, session_id, source",
    [
        ({"x-claude-code-session-id": "claude-root"}, "claude-root", SOURCE_CLAUDE_CODE),
        ({"thread-id": "codex-root"}, "codex-root", SOURCE_CODEX),
        ({"x-deepseek-harness-session-id": "dsh-root"}, "dsh-root", SOURCE_DSH),
    ],
)
def test_parse_agent_hint_native_root_ignores_unrelated_legacy_parent(headers, session_id, source, caplog):
    caplog.set_level(logging.WARNING, logger="motor.coordinator.domain.agent_hint")
    hint = parse_agent_hint({"messages": []}, headers={**headers, "x-parent-session-id": "legacy-parent"})

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (session_id, session_id, source)
    assert not any("parent_session_id is invalid" in record.getMessage() for record in caplog.records)


def test_parse_agent_hint_opencode_keeps_protocol_parent():
    hint = parse_agent_hint(
        {"messages": []},
        headers={"x-session-id": "opencode-child", "x-parent-session-id": "opencode-root"},
    )

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (
        "opencode-child",
        "opencode-root",
        SOURCE_OPENCODE,
    )


@pytest.mark.parametrize(
    "headers, expected",
    [
        (
            {
                "x-claude-code-session-id": "claude-root",
                "x-claude-code-agent-id": "claude-child",
                "x-claude-code-parent-agent-id": "claude-parent",
                "x-parent-session-id": "legacy-parent",
            },
            ("claude-child", "claude-parent", SOURCE_CLAUDE_CODE),
        ),
        (
            {
                "thread-id": "codex-child",
                "x-codex-parent-thread-id": "codex-root",
                "x-parent-session-id": "legacy-parent",
            },
            ("codex-child", "codex-root", SOURCE_CODEX),
        ),
    ],
)
def test_parse_agent_hint_native_child_uses_harness_parent(headers, expected):
    hint = parse_agent_hint({"messages": []}, headers=headers)

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == expected


def test_parse_agent_hint_body_hint_wins_over_native_harness():
    hint = parse_agent_hint(
        {"agent_hint": {"session_id": "explicit-session"}},
        headers={"thread-id": "codex-session"},
    )

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (
        "explicit-session",
        "explicit-session",
        SOURCE_AGENT_HINT,
    )


def test_parse_agent_hint_responses_conversation_id():
    hint = parse_agent_hint(
        {"conversation_params": {"conversation_id": "responses-conversation"}},
        headers={"thread-id": "codex-session"},
        request_path="/v1/responses",
    )

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (
        "responses-conversation",
        "responses-conversation",
        SOURCE_RESPONSES_CONVERSATION,
    )


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"thread_id": "metadata-thread", "session_id": "metadata-session"}, "metadata-thread"),
        ({"session_id": "metadata-session"}, "metadata-session"),
    ],
)
def test_parse_agent_hint_responses_client_metadata(metadata, expected):
    hint = parse_agent_hint({"client_metadata": metadata}, request_path="/v1/responses")

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (
        expected,
        expected,
        SOURCE_RESPONSES_CLIENT_METADATA,
    )


def test_parse_agent_hint_ignores_responses_body_on_non_responses_path():
    hint = parse_agent_hint(
        {"conversation_params": {"conversation_id": "responses-conversation"}},
        request_path="/foo/v1/responses",
    )

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (None, None, None)


@pytest.mark.parametrize("value", ["s" * 257, "bad\nsession", "bad\x00session"])
def test_parse_agent_hint_ignores_invalid_native_session_id(value):
    hint = parse_agent_hint({"messages": []}, headers={"thread-id": value})

    assert hint.session_id is None
    assert hint.parent_session_id is None
    assert hint.session_source is None


@pytest.mark.parametrize(
    "request_json, headers",
    [
        ({"agent_hint": {"session_id": "s" * 257}}, None),
        ({"messages": []}, {"x-session-id": "bad\nsession"}),
        ({"messages": []}, {"x-claude-code-session-id": "bad\x00session"}),
    ],
)
def test_parse_agent_hint_validates_body_and_header_session_sources(request_json, headers):
    hint = parse_agent_hint(request_json, headers=headers)

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (None, None, None)


def test_parse_agent_hint_accepts_256_byte_multibyte_session_id():
    session_id = "中" * 85 + "a"

    hint = parse_agent_hint({"messages": []}, headers={"thread-id": session_id})

    assert (hint.session_id, hint.session_source) == (session_id, SOURCE_CODEX)


def test_parse_agent_hint_warns_on_invalid_responses_body_identity(caplog):
    caplog.set_level(logging.WARNING, logger="motor.coordinator.domain.agent_hint")

    hint = parse_agent_hint(
        {"conversation_params": {"conversation_id": "s" * 257}},
        request_path="/v1/responses",
    )

    assert (hint.session_id, hint.parent_session_id, hint.session_source) == (None, None, None)
    assert any("both missing/empty/non-string" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "value, expected",
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("true", True),
        ("false", False),
        ("True", True),
        ("FALSE", False),
        ("TrUe", True),
        (None, False),
        ("", False),
        ("yes", False),
        (2, False),
        (1.5, False),
        ([], False),
    ],
)
def test_parse_manage_request_accepts_bool_int_and_string(value, expected):
    """JSON bool / 0-1 int / case-insensitive 'true'/'false' parse to bool; everything else falls back to False."""
    assert parse_manage_request(value) is expected


# ---------------------------------------------------------------------------
# Normalized protocol: canonical blocks arrive in the request body's
# ``agent_hint`` object; legacy flat body fields remain compatibility inputs.
# ---------------------------------------------------------------------------

FULL_SPEC_SESSION = {
    "session_id": "s-child",
    "parent_session_id": "s-parent",
    "derivation": {"relation": "spawn", "join": "sync"},
    "agent_type": "researcher",
    "call_index": 2,
    "epoch": 0,
}


def test_body_spec_session_block_populates_hint():
    """The nested body session block lands in session_hint and drives flat IDs."""
    hint = parse_agent_hint({"agent_hint": {"session": FULL_SPEC_SESSION}})

    assert hint.session_id == "s-child"
    assert hint.parent_session_id == "s-parent"
    assert hint.session_hint is not None
    assert hint.session_hint.agent_type == "researcher"
    assert hint.session_hint.call_index == 2
    assert hint.session_hint.epoch == 0
    assert hint.session_hint.derivation is not None
    assert hint.session_hint.derivation.relation == "spawn"
    assert hint.session_hint.derivation.join == "sync"
    assert hint.session_hint.derivation.fork_point is None


def test_body_nested_ids_win_over_legacy_flat_ids():
    """Canonical body nested session{} wins over a legacy flat body ID."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "session_id": "flat-session",
                "session": {**FULL_SPEC_SESSION, "session_id": "nested-session"},
            }
        }
    )

    assert hint.session_id == "nested-session"
    assert hint.parent_session_id == "s-parent"
    assert hint.session_hint is not None
    assert hint.session_hint.agent_type == "researcher"


def test_body_partial_nested_session_falls_back_to_flat_ids():
    """A nested block without IDs (status-event shape) falls back to flat body fields."""
    hint = parse_agent_hint(
        {"agent_hint": {"session_id": "flat-session", "session": {"agent_type": "researcher", "call_index": 3}}}
    )

    assert hint.session_id == "flat-session"
    assert hint.session_hint is not None
    assert hint.session_hint.agent_type == "researcher"
    assert hint.session_hint.call_index == 3


def test_body_session_hint_still_uses_legacy_header_id_fallback():
    """x-session-id remains a legacy session-ID fallback when the body has no ID."""
    hint = parse_agent_hint(
        {"agent_hint": {"session": {"agent_type": "researcher"}}},
        headers={"x-session-id": "header-session"},
    )

    assert hint.session_id == "header-session"
    assert hint.parent_session_id == "header-session"


def test_parse_agent_hint_ignores_x_agent_hint_header():
    """The legacy protocol header is not decoded; the normalized payload is body-only."""
    encoded = base64.urlsafe_b64encode(
        json.dumps({"session": {"session_id": "header-session"}, "priority": 5}).encode()
    ).decode()

    hint = parse_agent_hint({"agent_hint": {}}, headers={"x-agent-hint": encoded})

    assert hint.session_id is None
    assert hint.priority_control is None


def test_body_derivation_defaults_and_fork_point():
    """join defaults to sync; fork_point passes through for fork relations."""
    hint = parse_agent_hint(
        {"agent_hint": {"session": {"session_id": "s", "derivation": {"relation": "fork", "fork_point": 5}}}}
    )

    assert hint.session_hint is not None
    derivation = hint.session_hint.derivation
    assert derivation is not None
    assert derivation.relation == "fork"
    assert derivation.join == "sync"
    assert derivation.fork_point == 5


def test_body_normalizes_dirty_session_numbers():
    """Negative / non-numeric call_index, epoch and fork_point are unset, not rejected."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "session": {
                    "session_id": "s",
                    "call_index": 0,
                    "epoch": "x",
                    "derivation": {"relation": "fork", "fork_point": -1},
                }
            }
        }
    )

    assert hint.session_hint is not None
    assert hint.session_hint.call_index is None
    assert hint.session_hint.epoch is None
    assert hint.session_hint.derivation is not None
    assert hint.session_hint.derivation.fork_point is None


def test_body_agent_status_full_and_invalid_state():
    """agent_status parses tools; deprecated aliases normalize; unknown drops."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "agent_status": {
                    "state": "tool",
                    "state_since_ms": 1790000000000,
                    "reason": "await_tool",
                    "tools": [{"name": "web_search", "call_id": "call-1", "child_session_id": "s-child"}],
                }
            }
        }
    )

    assert hint.agent_status is not None
    assert hint.agent_status.state == "pause"
    assert hint.agent_status.reason == "await_tool"
    assert hint.agent_status.tools[0].name == "web_search"
    assert hint.agent_status.tools[0].child_session_id == "s-child"

    resumed = parse_agent_hint({"agent_hint": {"agent_status": {"state": "resume"}}})
    assert resumed.agent_status is not None
    assert resumed.agent_status.state == "resume"

    suspended = parse_agent_hint({"agent_hint": {"agent_status": {"state": "suspend"}}})
    assert suspended.agent_status is not None
    assert suspended.agent_status.state == "pause"

    invalid = parse_agent_hint({"agent_hint": {"agent_status": {"state": "waiting"}}})
    assert invalid.agent_status is None


def test_body_prediction_fields_and_bounds():
    """prediction parses numeric estimates; negative values and bad prob are unset."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "prediction": {
                    "remaining_calls": 3,
                    "output_tokens": 420,
                    "interval_ms": 11800,
                    "latency_ms": -5,
                    "next_action": {
                        "state": "tool",
                        "tools": [{"name": "web_search", "expected_duration_s": 8}],
                        "prob": 1.5,
                    },
                }
            }
        }
    )

    assert hint.prediction is not None
    assert hint.prediction.remaining_calls == 3
    assert hint.prediction.output_tokens == 420
    assert hint.prediction.interval_ms == 11800
    assert hint.prediction.latency_ms is None
    assert hint.prediction.next_action is not None
    assert hint.prediction.next_action.state == "tool"
    assert hint.prediction.next_action.prob is None
    assert hint.prediction.next_action.tools[0].expected_duration_s == 8

    empty = parse_agent_hint({"agent_hint": {"prediction": {"output_tokens": "NaN"}}})
    assert empty.prediction is None


def test_body_strict_priority_is_stored_and_malformed_is_dropped():
    """strict_priority parses into PriorityHint; malformed levels are unset."""
    hint = parse_agent_hint({"agent_hint": {"strict_priority": {"level": 3, "reason": "critical_path"}}})

    assert hint.strict_priority is not None
    assert hint.strict_priority.level == 3
    assert hint.strict_priority.reason == "critical_path"

    malformed = parse_agent_hint({"agent_hint": {"strict_priority": {"level": "high"}}})
    assert malformed.strict_priority is None


def test_body_priority_control_wins_over_top_level_legacy_fields():
    """Canonical priority_control wins over legacy top-level priority fields."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "priority_control": {
                    "priority": {"level": 5},
                    "strict_priority": {"level": 4, "reason": "normalized"},
                },
                "priority": {"level": 1, "reason": "legacy"},
                "strict_priority": {"level": 2, "reason": "top_level"},
            }
        }
    )

    assert hint.priority_control is not None
    assert hint.priority_control.priority == 5
    assert hint.priority_control.reason == "legacy"
    assert hint.strict_priority is not None
    assert hint.strict_priority.level == 4
    assert hint.strict_priority.reason == "normalized"


def test_body_priority_control_partial_fields_fall_back_per_field():
    """Canonical partial fields keep legacy missing fields per field."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "priority_control": {"priority": 1, "reason": "canonical"},
                "priority": {"level": 9, "reason": "legacy"},
            }
        }
    )

    assert hint.priority_control is not None
    assert hint.priority_control.priority == 1
    assert hint.priority_control.reason == "canonical"


def test_body_strict_priority_partial_fields_fall_back_per_field():
    """Canonical strict_priority fields win independently; top-level fills missing fields."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "priority_control": {"strict_priority": {"reason": "canonical"}},
                "strict_priority": {"level": 1, "reason": "legacy"},
            }
        }
    )

    assert hint.strict_priority is not None
    assert hint.strict_priority.level == 1
    assert hint.strict_priority.reason == "canonical"


def test_body_spec_blocks_all_parse_from_body():
    """Every normalized block is read from the body without a header payload."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "session": {**FULL_SPEC_SESSION, "state": "append"},
                "agent_status": {"state": "running"},
                "prediction": {"output_tokens": 1},
                "strict_priority": {"level": 1},
                "priority": {"level": 1},
            }
        }
    )

    assert hint.session_hint is not None
    assert hint.session_hint.state == "append"
    assert hint.agent_status is not None
    assert hint.agent_status.state == "running"
    assert hint.prediction is not None
    assert hint.prediction.output_tokens == 1
    assert hint.strict_priority is not None
    assert hint.strict_priority.level == 1
    assert {"session", "agent_status", "prediction", "strict_priority", "priority"}.isdisjoint(hint.raw_extra)


def test_body_cache_control_ephemeral_with_message_range_and_extensions():
    """ephemeral + range{end=1} maps to msg_offset=1; extension fields remain addressable."""
    hint = parse_agent_hint(
        {
            "messages": [{"role": "system"}, {"role": "user"}],
            "agent_hint": {
                "cache_control": {
                    "type": "ephemeral",
                    "range": {"end": 1, "vendor_range": "keep"},
                    "vendor_flag": True,
                }
            },
        }
    )

    assert hint.cache_control is not None
    assert hint.cache_control.type == "ephemeral"
    assert hint.cache_control.msg_offset == 1
    assert hint.cache_control.range_unit == "message"
    assert "cache_control.range" not in hint.raw_extra
    assert "cache_control.ttl_s" not in hint.raw_extra
    assert hint.raw_extra["cache_control.vendor_flag"] is True
    assert hint.raw_extra["cache_control.range.vendor_range"] == "keep"


def test_body_cache_control_pin_is_rejected():
    """The deprecated cache_control.type=pin is no longer supported."""
    hint = parse_agent_hint({"agent_hint": {"cache_control": {"type": "pin", "ttl_s": 600}}})
    assert hint.cache_control is None


def test_body_cache_control_ttl_s_wins_over_ttl_and_list_uses_first():
    """ttl_s wins over ttl; a list uses the first entry."""
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "cache_control": [
                    {"type": "ephemeral", "ttl_s": 600, "ttl": 60},
                    {"type": "ephemeral", "ttl_s": 60},
                ]
            }
        }
    )

    assert hint.cache_control is not None
    assert hint.cache_control.type == "ephemeral"
    assert hint.cache_control.ttl == 600


def test_body_cache_control_unknown_unit_drops_range():
    """message is the only range.unit; other units drop the range and keep the hint."""
    without_messages = parse_agent_hint(
        {"agent_hint": {"cache_control": {"type": "ephemeral", "range": {"unit": "token", "start": 0, "end": 512}}}}
    )
    assert without_messages.cache_control is not None
    assert without_messages.cache_control.type == "ephemeral"
    assert without_messages.cache_control.range_unit is None
    assert without_messages.cache_control.range_start is None
    assert without_messages.cache_control.range_end is None
    assert without_messages.cache_control.msg_offset is None

    with_messages = parse_agent_hint(
        {
            "messages": [{"role": "user", "content": "hi"} for _ in range(3)],
            "agent_hint": {"cache_control": {"type": "ephemeral", "range": {"unit": "token", "end": 512}}},
        }
    )
    assert with_messages.cache_control is not None
    assert with_messages.cache_control.type == "ephemeral"
    assert with_messages.cache_control.range_unit is None
    assert with_messages.cache_control.msg_offset == 3


@pytest.mark.parametrize(
    "cache_control, ttl, explicit",
    [
        ({"type": "ephemeral"}, 300, False),
        ({"type": "ephemeral", "ttl_s": 60}, 60, True),
        ({"type": "ephemeral", "ttl": 600}, 600, True),
        ({"type": "ephemeral", "ttl_s": 300}, 300, True),
    ],
)
def test_body_cache_control_ttl_explicit_tracks_client_intent(cache_control, ttl, explicit):
    """ttl defaults to 300; only ttl_explicit separates asked from defaulted."""
    hint = parse_agent_hint({"agent_hint": {"cache_control": cache_control}})
    assert hint.cache_control is not None
    assert hint.cache_control.ttl == ttl
    assert hint.cache_control.ttl_explicit is explicit


def test_ttl_explicit_is_derived_only_and_never_serialized():
    """The flag is server-side bookkeeping; it must not leak into the engine payload."""
    hint = parse_agent_hint({"agent_hint": {"cache_control": {"type": "ephemeral", "ttl_s": 60}}})

    assert hint.cache_control is not None
    assert hint.cache_control.ttl_explicit is True
    assert "ttl_explicit" not in hint.cache_control.model_dump()


def test_body_cache_control_range_with_start_is_dropped():
    """unit=message with start>0 is unsupported: the range is dropped, not the hint."""
    hint = parse_agent_hint({"agent_hint": {"cache_control": {"type": "ephemeral", "range": {"start": 2, "end": 5}}}})

    assert hint.cache_control is not None
    assert hint.cache_control.type == "ephemeral"
    assert hint.cache_control.range_unit is None
    assert hint.cache_control.msg_offset is None


def test_body_cache_control_without_range_defaults_msg_offset_to_message_count():
    """An unset msg_offset still defaults to len(messages) when messages are present."""
    messages = [{"role": "user", "content": "hi"} for _ in range(3)]
    hint = parse_agent_hint({"messages": messages, "agent_hint": {"cache_control": {"type": "ephemeral"}}})

    assert hint.cache_control is not None
    assert hint.cache_control.range_unit is None
    assert hint.cache_control.msg_offset == 3


def test_body_cache_control_ttl_s_clamps_like_ttl():
    """A body ttl_s below the minimum clamps to 60."""
    hint = parse_agent_hint({"agent_hint": {"cache_control": {"type": "ephemeral", "ttl_s": 12, "range": {"end": 2}}}})

    assert hint.cache_control is not None
    assert hint.cache_control.ttl == 60
    assert hint.cache_control.msg_offset == 2


def test_body_cache_control_canonical_range_wins_over_legacy_msg_offset():
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "cache_control": {
                    "type": "ephemeral",
                    "msg_offset": 5,
                    "range": {"unit": "message", "start": 0, "end": 2},
                }
            }
        }
    )

    assert hint.cache_control is not None
    assert hint.cache_control.msg_offset == 2
    assert hint.cache_control.range_end == 2


def test_body_cache_control_invalid_ttl_s_uses_default_not_legacy_ttl():
    hint = parse_agent_hint(
        {
            "agent_hint": {
                "cache_control": {
                    "type": "ephemeral",
                    "ttl_s": "bad",
                    "ttl": 600,
                    "range": {"end": 2},
                }
            }
        }
    )

    assert hint.cache_control is not None
    assert hint.cache_control.ttl == 300
    assert hint.cache_control.msg_offset == 2


@pytest.mark.parametrize(
    "cache_control",
    [
        {"type": "ephemeral", "msg_offset": 0},
        {"type": "ephemeral", "msg_offset": 0, "ttl_s": 600},
        {"type": "ephemeral", "msg_offset": 5, "range": {"unit": "message", "end": 0}},
    ],
)
def test_body_cache_control_invalid_effective_msg_offset_drops_block(cache_control):
    hint = parse_agent_hint({"agent_hint": {"cache_control": cache_control}})

    assert hint.cache_control is None


@pytest.mark.parametrize(
    "priority, expected",
    [
        (True, None),
        ("5", None),
        (2.5, None),
        (2.0, 2),
        (2, 2),
    ],
)
def test_body_top_level_scalar_priority_uses_strict_integer_rules(priority, expected):
    hint = parse_agent_hint({"agent_hint": {"priority": priority}})

    if expected is None:
        assert hint.priority_control is None
    else:
        assert hint.priority_control is not None
        assert hint.priority_control.priority == expected


def test_server_only_cache_fields_are_stripped_from_body():
    """Client-supplied block_offset is stripped from the body cache block."""
    hint = parse_agent_hint(
        {"agent_hint": {"cache_control": {"type": "ephemeral", "block_offset": 99, "range": {"end": 1}}}}
    )

    assert hint.cache_control is not None
    assert hint.cache_control.block_offset is None


def test_apply_strict_priority_trust_strips_untrusted():
    """Without a valid token the strict claim is removed entirely."""
    from motor.coordinator.domain.agent_hint import AgentHintInfo, PriorityHint, apply_strict_priority_trust

    info = AgentHintInfo(strict_priority=PriorityHint(level=3, reason="critical_path"))
    applied = apply_strict_priority_trust(info, {}, None)
    assert applied is False
    assert info.strict_priority is None
    assert info.strict_priority_trusted is False


def test_apply_strict_priority_trust_keeps_trusted():
    """Enabled + matching token keeps and marks the strict claim."""
    from motor.config.coordinator import StrictPriorityConfig
    from motor.coordinator.domain.agent_hint import AgentHintInfo, PriorityHint, apply_strict_priority_trust

    info = AgentHintInfo(strict_priority=PriorityHint(level=3, reason="critical_path"))
    cfg = StrictPriorityConfig(enabled=True, tokens=["tok-1"])
    applied = apply_strict_priority_trust(info, {"x-strict-priority-token": "tok-1"}, cfg)
    assert applied is True
    assert info.strict_priority is not None
    assert info.strict_priority_trusted is True


def test_malformed_prediction_tool_entry_never_raises():
    """A non-string tool name degrades to drop, never a parse exception."""
    hint = parse_agent_hint(
        {"agent_hint": {"prediction": {"next_action": {"state": "tool", "tools": [{"name": 1}, {"name": "ok"}]}}}}
    )
    assert hint.prediction is not None
    names = [tool.name for tool in hint.prediction.next_action.tools]
    assert names == ["ok"]


@pytest.mark.parametrize(
    "agent_hint",
    [
        {"priority": {"level": 1e999}},
        {"strict_priority": {"level": 1e999}},
        {"cache_control": {"type": "ephemeral", "range": {"unit": "message", "end": 1e999}}},
        {"prediction": {"remaining_calls": 1e999}},
        {"prediction": {"next_action": {"state": "tool", "tools": [{"name": "t", "expected_duration_s": 1e999}]}}},
        {"agent_status": {"state": "tool", "state_since_ms": 1e999}},
        {"session": {"session_id": "s", "call_index": 1e999}},
        {"session": {"session_id": "s", "epoch": 1e999}},
        {"session": {"session_id": "s", "derivation": {"fork_point": 1e999}}},
        {"context_management": {"edits": [{"type": "offload", "start": 1e999}]}},
    ],
)
def test_non_finite_numbers_never_raise(agent_hint):
    """json 1e999 decodes to inf; every numeric entry point rejects it without raising."""
    hint = parse_agent_hint({"agent_hint": agent_hint})
    assert hint is not None
