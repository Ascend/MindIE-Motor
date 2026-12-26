# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Unit tests for the body-side AgentHint helpers."""

import pytest

from motor.coordinator.domain.agent_hint_wire import (
    apply_spec_cache_control_to_engine_body,
    extract_priority_from_agent_hint,
    extract_strict_priority_from_agent_hint,
    strict_priority_trusted,
)


@pytest.mark.parametrize(
    "hint, expected",
    [
        (None, None),
        ({}, None),
        ({"priority_control": {"priority": 3}}, 3),
        ({"priority_control": {"priority": {"level": 4}}}, 4),
        ({"priority_control": {"priority": 3}, "priority": {"level": 9}}, 3),
        ({"priority": {"level": 2}}, 2),
        ({"priority": 1}, 1),
        ({"priority_control": {"priority": {"reason": "only"}}, "priority": 5}, 5),
        ({"priority_control": {"priority": True}, "priority": 5}, 5),
        ({"priority_control": {"priority": 2.5}, "priority": 5}, 5),
        ({"priority": True}, None),
        ({"priority": "5"}, None),
        ({"priority": 2.0}, 2),
        ({"priority_control": "bad"}, None),
    ],
)
def test_extract_priority_from_agent_hint(hint, expected):
    """Canonical body priority_control wins, falling back to legacy body priority."""
    assert extract_priority_from_agent_hint(hint) == expected


@pytest.mark.parametrize(
    "hint, expected",
    [
        (None, None),
        ({}, None),
        ({"strict_priority": {"level": 2, "reason": "top"}}, (2, "top")),
        (
            {
                "priority_control": {"strict_priority": {"level": 3, "reason": "nested"}},
                "strict_priority": {"level": 9, "reason": "top"},
            },
            (3, "nested"),
        ),
        (
            {
                "priority_control": {"strict_priority": {"reason": "nested"}},
                "strict_priority": {"level": 4, "reason": "top"},
            },
            (4, "nested"),
        ),
        (
            {
                "priority_control": {"strict_priority": {"level": 3}},
                "strict_priority": {"level": 9, "reason": "top"},
            },
            (3, "top"),
        ),
        ({"priority_control": {"strict_priority": {"level": "high"}}}, None),
    ],
)
def test_extract_strict_priority_from_agent_hint(hint, expected):
    """Canonical strict claim merges per field over the legacy body shape."""
    assert extract_strict_priority_from_agent_hint(hint) == expected


def test_cache_control_translates_ephemeral_range_and_clamps_ttl():
    body = {
        "agent_hint": {
            "cache_control": {"type": "ephemeral", "ttl_s": 12, "range": {"end": 2}},
            "session_id": "s",
        }
    }

    apply_spec_cache_control_to_engine_body(body)

    assert body["agent_hint"]["cache_control"] == {
        "type": "ephemeral",
        "ttl": 60,
        "msg_offset": 2,
    }
    assert body["agent_hint"]["session_id"] == "s"


def test_cache_control_accepts_list_and_legacy_ttl_alias():
    body = {"agent_hint": {"cache_control": [{"type": "ephemeral", "ttl": 600, "range": {"end": 1}}]}}

    apply_spec_cache_control_to_engine_body(body)

    assert body["agent_hint"]["cache_control"] == {
        "type": "ephemeral",
        "ttl": 600,
        "msg_offset": 1,
    }


@pytest.mark.parametrize(
    "cache_control",
    [
        None,
        {"type": "pin", "ttl_s": 600},
        [],
        "garbage",
    ],
)
def test_cache_control_unrepresentable_entries_are_removed(cache_control):
    body = {"agent_hint": {"cache_control": cache_control}}

    apply_spec_cache_control_to_engine_body(body)

    assert "cache_control" not in body["agent_hint"]


@pytest.mark.parametrize(
    "range_data",
    [
        {"unit": "token", "end": 2},
        {"start": 1, "end": 2},
    ],
)
def test_cache_control_unrepresentable_range_keeps_ephemeral_only(range_data):
    body = {"agent_hint": {"cache_control": {"type": "ephemeral", "range": range_data}}}

    apply_spec_cache_control_to_engine_body(body)

    assert body["agent_hint"]["cache_control"] == {"type": "ephemeral"}


def test_cache_control_absent_is_noop():
    body = {"agent_hint": {"session_id": "s"}}

    apply_spec_cache_control_to_engine_body(body)

    assert body == {"agent_hint": {"session_id": "s"}}


def test_cache_control_canonical_range_wins_over_legacy_msg_offset():
    body = {
        "agent_hint": {
            "cache_control": {
                "type": "ephemeral",
                "msg_offset": 5,
                "range": {"unit": "message", "start": 0, "end": 2},
            }
        }
    }

    apply_spec_cache_control_to_engine_body(body)

    assert body["agent_hint"]["cache_control"] == {
        "type": "ephemeral",
        "msg_offset": 2,
    }


def test_cache_control_invalid_ttl_s_uses_default_not_legacy_ttl():
    body = {
        "agent_hint": {
            "cache_control": {
                "type": "ephemeral",
                "ttl_s": "bad",
                "ttl": 600,
                "range": {"end": 2},
            }
        }
    }

    apply_spec_cache_control_to_engine_body(body)

    assert body["agent_hint"]["cache_control"] == {
        "type": "ephemeral",
        "ttl": 300,
        "msg_offset": 2,
    }


@pytest.mark.parametrize(
    "cache_control",
    [
        {"type": "ephemeral", "msg_offset": 0},
        {"type": "ephemeral", "msg_offset": 0, "ttl_s": 600},
        {"type": "ephemeral", "msg_offset": 5, "range": {"unit": "message", "end": 0}},
    ],
)
def test_cache_control_invalid_effective_msg_offset_drops_block(cache_control):
    body = {"agent_hint": {"cache_control": cache_control}}

    apply_spec_cache_control_to_engine_body(body)

    assert "cache_control" not in body["agent_hint"]


@pytest.mark.parametrize(
    "headers, enabled, tokens, expected",
    [
        ({"X-Strict-Priority-Token": "tok"}, True, ["tok"], True),
        ({"x-strict-priority-token": "tok"}, True, ["tok"], True),
        ({"X-Strict-Priority-Token": " bad "}, True, ["tok"], False),
        ({"X-Strict-Priority-Token": "tok"}, False, ["tok"], False),
        ({"X-Strict-Priority-Token": "tok"}, True, [], False),
        ({}, True, ["tok"], False),
        (None, True, ["tok"], False),
    ],
)
def test_strict_priority_trusted_uses_token_header_only_as_credential(headers, enabled, tokens, expected):
    """Strict trust checks only the credential header; the claim itself is in the body."""
    assert strict_priority_trusted(headers, enabled=enabled, tokens=tokens) is expected
