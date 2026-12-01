# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Unit tests for ``motor/coordinator/models/request.py``.

Scope: pure-Pydantic request lifecycle model, zero external services.

* ``RequestType`` / ``ReqState`` enum value stability (wire contract);
* ``RequestInfo`` required-field validation;
* constructor defaults, including the ``__init__``-stamped ``status[ARRIVE]`` timestamp;
* serialization: ``exclude=True`` internal fields never leak into ``model_dump()``;
* round-trip stability for the serialized subset;
* per-instance isolation of mutable defaults (``status`` dict, token id lists);
* lifecycle helpers: ``effective_entry_api``, ``update_state`` (one
  ``status`` stamp per transition, taken from the clock at that moment),
  ``update_prompt_tokens_details``, ``set_cancel_scope``
  / ``cancel_scope`` / ``is_cancelled`` across the three P/D/E roles;
* ``update_token_id_cache`` accumulation contract: root ``prompt_token_ids``
  first-write-wins, ``choices[0].prompt_token_ids`` fallback, ``choices[0].token_ids``
  append, empty/non-list payload tolerance.
"""

import time
import types

import anyio
import pytest
from pydantic import ValidationError

from motor.common.resources.instance import PDRole
from motor.coordinator.models.constants import OpenAIField
from motor.coordinator.models.request import ReqState, RequestInfo, RequestType


def _minimal_kwargs(**overrides):
    """Minimal valid constructor payload for RequestInfo."""
    base = {
        "req_id": "chat-0001",
        "req_data": {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        "req_len": 16,
        "api": "/v1/chat/completions",
    }
    base.update(overrides)
    return base


def make_request(**overrides):
    return RequestInfo(**_minimal_kwargs(**overrides))


class _CountingScope:
    """Test double for ``anyio.CancelScope`` that counts ``cancel()`` calls."""

    def __init__(self, cancel_called=False):
        self.cancel_called = cancel_called
        self.cancel_calls = 0

    def cancel(self):
        self.cancel_calls += 1
        self.cancel_called = True


class TestRequestType:
    @pytest.mark.parametrize(
        ("member", "value"),
        [
            (RequestType.OPENAI, "openai"),
            (RequestType.ANTHROPIC, "anthropic"),
            (RequestType.TRITON, "triton"),
            (RequestType.TGI, "tgi"),
            (RequestType.VLLM, "vllm"),
            (RequestType.MINDIE, "mindie"),
        ],
    )
    def test_value_stability(self, member, value):
        assert member.value == value

    def test_membership(self):
        # Wire contract freeze: these values cross the process boundary, so
        # adding/removing members is a deliberate protocol change. If this
        # assertion fires, update the count AND the parameter table above
        # together after the upstream contract change.
        assert len(RequestType) == 6


class TestReqState:
    @pytest.mark.parametrize(
        ("member", "value"),
        [
            (ReqState.ARRIVE, "Arrive"),
            (ReqState.E_SCHEDULING, "E_Scheduling"),
            (ReqState.E_ALLOCATED, "E_Allocated"),
            (ReqState.P_SCHEDULING, "P_Scheduling"),
            (ReqState.P_ALLOCATED, "P_Allocated"),
            (ReqState.PREFILL_END, "Prefill End"),
            (ReqState.FIRST_TOKEN_FINISH, "First Token Finish"),
            (ReqState.D_SCHEDULING, "D_Scheduling"),
            (ReqState.D_ALLOCATED, "D_Allocated"),
            (ReqState.DECODE_END, "Decode End"),
            (ReqState.INVALID, "Invalid"),
            (ReqState.TIMEOUT, "Timeout"),
            (ReqState.EXCEPTION, "Exception"),
            (ReqState.RECOMPUTE, "Recompute"),
        ],
    )
    def test_value_stability(self, member, value):
        assert member.value == value

    def test_membership(self):
        # Wire contract freeze (see TestRequestType.test_membership): bump
        # the count and the parameter table together on upstream changes.
        assert len(ReqState) == 14


class TestRequiredFields:
    @pytest.mark.parametrize("missing", ["req_id", "req_data", "req_len", "api"])
    def test_missing_required_rejected(self, missing):
        payload = _minimal_kwargs()
        del payload[missing]
        with pytest.raises(ValidationError) as exc_info:
            RequestInfo(**payload)
        assert missing in str(exc_info.value)

    @pytest.mark.parametrize(
        ("field", "bad_value"),
        [
            ("req_id", 123),
            ("req_data", "not-a-dict"),
            ("req_len", "not-an-int"),
            ("api", ["not", "a", "str"]),
        ],
    )
    def test_wrong_type_rejected(self, field, bad_value):
        with pytest.raises(ValidationError):
            RequestInfo(**_minimal_kwargs(**{field: bad_value}))


class TestDefaults:
    def test_minimal_construction_defaults(self):
        req = make_request()

        assert req.state is ReqState.ARRIVE
        # __init__ stamps the ARRIVE timestamp at construction wall time.
        # rel=0 pins the tolerance to abs seconds (rel*1.7e9 would be minutes).
        assert req.status == {ReqState.ARRIVE: pytest.approx(time.time(), rel=0, abs=1.0)}
        assert req.entry_api == ""
        assert req.recompute_engine_mode is None
        assert req.client_expects_token_ids is False
        assert req.client_expects_chat_shape is False
        assert req.token_ids is None
        assert req.engine_token_ids is None
        assert req.tokenized_requests == []
        assert req.kv_affinity_debug is None
        assert req.kv_routed_dp_rank is None
        assert req.prompt_tokens_details == {}
        assert req.prompt_token_ids == []
        assert req.cached_token_ids == []
        assert req.scheduling_constraint is None
        assert req.agent_hint_info is not None
        assert req.trace_obj is not None

    def test_arrive_timestamp_monotonic(self, monkeypatch):
        # Scripted clock instead of time.sleep(0.001): the old wall-clock
        # version asserted only ">=", so the sleep did not strengthen the
        # check and could still flake if the clock was adjusted backwards.
        ticks = iter([1000.0, 2000.0])
        monkeypatch.setattr(
            "motor.coordinator.models.request.time",
            types.SimpleNamespace(time=lambda: next(ticks)),
        )
        first = make_request()
        second = make_request()
        assert first.status[ReqState.ARRIVE] == 1000.0
        assert second.status[ReqState.ARRIVE] == 2000.0

    def test_explicit_values_kept(self):
        req = make_request(
            entry_api="/v1/completions",
            token_ids=[1, 2, 3],
            prompt_token_ids=[7],
            cached_token_ids=[9],
            prompt_tokens_details={"cached_tokens": 5},
        )
        assert req.entry_api == "/v1/completions"
        assert req.token_ids == [1, 2, 3]
        assert req.prompt_token_ids == [7]
        assert req.cached_token_ids == [9]
        assert req.prompt_tokens_details == {"cached_tokens": 5}


class TestSerialization:
    EXCLUDED = [
        "engine_token_ids",
        "tokenized_requests",
        "kv_affinity_debug",
        "kv_routed_dp_rank",
    ]

    def test_internal_fields_excluded_from_dump(self):
        req = make_request(
            engine_token_ids=[4, 5],
            tokenized_requests=[],
            kv_affinity_debug={(1, 2): (3, 4)},
            kv_routed_dp_rank={(1, 2): 0},
        )
        dumped = req.model_dump()
        for field in self.EXCLUDED:
            assert field not in dumped

    def test_private_attrs_not_in_dump(self):
        req = make_request()
        dumped = req.model_dump()
        # Derive the live private-attr names from the instance so a renamed
        # or newly added PrivateAttr is still checked (static lists go stale).
        private_names = set(req.__pydantic_private__ or {})
        assert {"_p_cancel_scope", "_d_cancel_scope", "_e_cancel_scope"} <= private_names
        assert not [k for k in dumped if k.startswith("_")]
        for name in private_names:
            assert name not in dumped

    def test_dump_contains_wire_fields(self):
        req = make_request()
        dumped = req.model_dump()
        for field in ("req_id", "req_data", "req_len", "token_ids", "api", "entry_api", "state", "status"):
            assert field in dumped

    def test_round_trip_preserves_business_fields(self):
        req = make_request(
            entry_api="/v1/completions",
            client_expects_token_ids=True,
            prompt_tokens_details={"cached_tokens": 3},
        )
        clone = RequestInfo.model_validate(req.model_dump())
        assert clone.req_id == req.req_id
        assert clone.req_data == req.req_data
        assert clone.req_len == req.req_len
        assert clone.api == req.api
        assert clone.entry_api == req.entry_api
        assert clone.client_expects_token_ids is True
        assert clone.prompt_tokens_details == {"cached_tokens": 3}

    def test_round_trip_resets_excluded_fields(self):
        """Fields excluded from serialization come back as defaults after a round trip."""
        req = make_request(engine_token_ids=[4, 5])
        clone = RequestInfo.model_validate(req.model_dump())
        assert clone.engine_token_ids is None


class TestMutableDefaultIsolation:
    def test_status_dict_not_shared(self):
        first = make_request()
        second = make_request()
        first.update_state(ReqState.P_SCHEDULING)
        assert ReqState.P_SCHEDULING in first.status
        assert ReqState.P_SCHEDULING not in second.status

    def test_token_lists_not_shared(self):
        first = make_request()
        second = make_request()
        first.prompt_token_ids.append(1)
        first.cached_token_ids.append(2)
        assert second.prompt_token_ids == []
        assert second.cached_token_ids == []

    def test_nested_details_not_shared(self):
        # Default-value isolation: mutating one instance's nested dict must
        # never leak into another instance built from defaults.
        first = make_request()
        second = make_request()
        first.prompt_tokens_details["k"] = 99
        assert second.prompt_tokens_details == {}

        # Input-object isolation: the same dict handed to two instances must
        # be copied per instance by Pydantic (no shared reference).
        shared = {"k": 1}
        a = make_request(prompt_tokens_details=shared)
        b = make_request(prompt_tokens_details=shared)
        a.prompt_tokens_details["k"] = 99
        assert b.prompt_tokens_details == {"k": 1}


class TestEffectiveEntryApi:
    def test_prefers_entry_api_when_set(self):
        req = make_request(entry_api="/v1/chat/completions")
        assert req.effective_entry_api() == "/v1/chat/completions"

    def test_falls_back_to_api_when_empty(self):
        req = make_request()
        assert req.effective_entry_api() == req.api


class TestUpdateState:
    def test_state_and_status_updated(self):
        req = make_request()
        req.update_state(ReqState.P_ALLOCATED)
        assert req.state is ReqState.P_ALLOCATED
        assert ReqState.P_ALLOCATED in req.status

    def test_status_accumulates_in_order(self):
        # status timestamps come from time.time() (wall clock, can go
        # backwards across calls), so monotonicity across state
        # transitions is NOT asserted here. What is asserted: every state is
        # accumulated exactly once and each stamp falls inside the wall-clock
        # window measured around the transitions.
        before = time.time()
        req = make_request()
        req.update_state(ReqState.P_ALLOCATED)
        req.update_state(ReqState.DECODE_END)
        after = time.time()
        assert set(req.status) == {ReqState.ARRIVE, ReqState.P_ALLOCATED, ReqState.DECODE_END}
        assert all(before <= t <= after for t in req.status.values())

    def test_status_stamps_clock_at_each_transition(self, monkeypatch):
        # Scripted clock: ``request.py`` calls ``time.time()`` in exactly two
        # places (``__init__`` for ARRIVE and ``update_state`` per transition),
        # so feeding distinct values pins which stamp lands on which state.
        # This is stronger than "timestamp > 0" and, being clock-independent,
        # cannot turn flaky when the wall clock is adjusted mid-run.
        ticks = iter([1000.0, 2000.0, 3000.0])
        monkeypatch.setattr(
            "motor.coordinator.models.request.time",
            types.SimpleNamespace(time=lambda: next(ticks)),
        )

        req = make_request()
        req.update_state(ReqState.P_ALLOCATED)
        req.update_state(ReqState.DECODE_END)

        assert req.status == {
            ReqState.ARRIVE: 1000.0,
            ReqState.P_ALLOCATED: 2000.0,
            ReqState.DECODE_END: 3000.0,
        }

    def test_update_prompt_tokens_details_replaces(self):
        # Non-overlapping keys make replace-vs-merge observable: if the
        # implementation switched to ``dict.update`` (merge), "old_only"
        # would survive and this test would fail.
        req = make_request(prompt_tokens_details={"old_only": 1})
        req.update_prompt_tokens_details({"new_only": 2})
        assert req.prompt_tokens_details == {"new_only": 2}
        assert "old_only" not in req.prompt_tokens_details


class TestCancelScopes:
    @pytest.mark.parametrize(
        ("role", "attr"),
        [
            (PDRole.ROLE_P, "_p_cancel_scope"),
            (PDRole.ROLE_D, "_d_cancel_scope"),
            (PDRole.ROLE_E, "_e_cancel_scope"),
        ],
    )
    async def test_set_cancel_scope_routes_by_role(self, role, attr):
        req = make_request()
        scope = anyio.CancelScope()
        req.set_cancel_scope(scope, role)
        assert getattr(req, attr) is scope

    async def test_set_cancel_scope_unknown_role_noop(self):
        req = make_request()
        before = (req._p_cancel_scope, req._d_cancel_scope, req._e_cancel_scope)
        req.set_cancel_scope(anyio.CancelScope(), PDRole.ROLE_U)
        after = (req._p_cancel_scope, req._d_cancel_scope, req._e_cancel_scope)
        assert before == after

    async def test_cancel_scope_cancels_all_live_scopes(self):
        req = make_request()
        scopes = [anyio.CancelScope() for _ in range(3)]
        for scope, role in zip(scopes, [PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_E]):
            req.set_cancel_scope(scope, role)
        req.cancel_scope()
        assert all(scope.cancel_called for scope in scopes)

    async def test_cancel_scope_skips_already_cancelled(self):
        # Counting fakes (instead of real CancelScope) make the "skip" branch
        # observable: anyio's cancel() is idempotent, so with real scopes the
        # guard ``not scope.cancel_called`` could be removed and the test
        # would still pass. Here a re-cancel of the dead scope would bump
        # its call count, and missing the live scope would leave it at 0.
        req = make_request()
        cancelled_scope = _CountingScope(cancel_called=True)
        live_scope = _CountingScope()
        req.set_cancel_scope(cancelled_scope, PDRole.ROLE_P)
        req.set_cancel_scope(live_scope, PDRole.ROLE_D)
        req.cancel_scope()
        assert cancelled_scope.cancel_calls == 0  # skipped, not re-cancelled
        assert live_scope.cancel_calls == 1

    def test_cancel_scope_safe_when_none_set(self):
        make_request().cancel_scope()  # must not raise

    @pytest.mark.parametrize(
        ("role", "expected"),
        [
            (PDRole.ROLE_P, True),
            (PDRole.ROLE_D, True),
            (PDRole.ROLE_E, True),
        ],
    )
    async def test_is_cancelled_true_when_any_scope_cancelled(self, role, expected):
        req = make_request()
        scope = anyio.CancelScope()
        req.set_cancel_scope(scope, role)
        scope.cancel()
        assert req.is_cancelled is expected

    def test_is_cancelled_falsy_when_no_scopes(self):
        # No scopes set: the property's and/or chain falls through to None
        # (falsy). Only the falsy-ness is contractual here - the exact
        # sentinel (None vs False) is an implementation artifact of the
        # short-circuit chain and must not block a one-line bool() fix
        # upstream (tracked separately in the PR discussion).
        assert not make_request().is_cancelled

    async def test_is_cancelled_false_when_scopes_alive(self):
        req = make_request()
        for role in (PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_E):
            req.set_cancel_scope(anyio.CancelScope(), role)
        assert not req.is_cancelled


class TestUpdateTokenIdCache:
    def _choice_chunk(self, choice_fields, **root_fields):
        """Build a stream chunk: root fields plus ``choices[0]`` with the given fields."""
        chunk = dict(root_fields)
        chunk[OpenAIField.CHOICES] = [dict(choice_fields)]
        return chunk

    def test_root_prompt_token_ids_first_write_wins(self):
        req = make_request()
        req.update_token_id_cache({OpenAIField.PROMPT_TOKEN_IDS: [1, 2]})
        req.update_token_id_cache({OpenAIField.PROMPT_TOKEN_IDS: [3, 4]})
        assert req.prompt_token_ids == [1, 2]

    def test_choices_prompt_token_ids_fallback(self):
        req = make_request()
        req.update_token_id_cache(self._choice_chunk({OpenAIField.PROMPT_TOKEN_IDS: [5, 6]}))
        assert req.prompt_token_ids == [5, 6]

    @pytest.mark.parametrize("via_root", [True, False])
    def test_tuple_prompt_token_ids_accepted(self, via_root):
        # The guard is isinstance(pti, (list, tuple)); exercise the tuple
        # arm from both the root field and the choices[0] fallback path.
        req = make_request()
        if via_root:
            req.update_token_id_cache({OpenAIField.PROMPT_TOKEN_IDS: (5, 6)})
        else:
            req.update_token_id_cache(self._choice_chunk({OpenAIField.PROMPT_TOKEN_IDS: (5, 6)}))
        assert req.prompt_token_ids == [5, 6]

    def test_root_takes_precedence_over_choices(self):
        # Root and choices[0] carry different values so the precedence order
        # is actually observable (an empty choices list would pass either way).
        req = make_request()
        chunk = {
            OpenAIField.PROMPT_TOKEN_IDS: [9, 9],
            OpenAIField.CHOICES: [{OpenAIField.PROMPT_TOKEN_IDS: [1, 1]}],
        }
        req.update_token_id_cache(chunk)
        assert req.prompt_token_ids == [9, 9]

    def test_non_list_prompt_token_ids_ignored(self):
        req = make_request()
        req.update_token_id_cache({OpenAIField.PROMPT_TOKEN_IDS: "bad"})
        assert req.prompt_token_ids == []

    def test_choices_token_ids_accumulate(self):
        req = make_request()
        req.update_token_id_cache(self._choice_chunk({OpenAIField.TOKEN_IDS: [1]}))
        req.update_token_id_cache(self._choice_chunk({OpenAIField.TOKEN_IDS: [2, 3]}))
        assert req.cached_token_ids == [1, 2, 3]

    def test_first_choice_only_read(self):
        req = make_request()
        chunk = {
            OpenAIField.CHOICES: [
                {OpenAIField.TOKEN_IDS: [1]},
                {OpenAIField.TOKEN_IDS: [2]},
            ]
        }
        req.update_token_id_cache(chunk)
        assert req.cached_token_ids == [1]

    def test_non_list_token_ids_not_accumulated(self):
        req = make_request()
        req.update_token_id_cache(self._choice_chunk({OpenAIField.TOKEN_IDS: "bad"}))
        assert req.cached_token_ids == []

    def test_empty_payload_is_noop(self):
        req = make_request()
        req.update_token_id_cache({})
        req.update_token_id_cache({OpenAIField.CHOICES: []})
        assert req.prompt_token_ids == []
        assert req.cached_token_ids == []

    def test_non_dict_choice_entry_raises(self):
        """Malformed chunk (choices[0] not a dict) is a contract violation upstream.

        ``update_token_id_cache`` assumes engine-serialized chunks: the
        prompt path guards ``isinstance(choices[0], dict)``, but the
        token-ids path dereferences ``choices[0].get`` unguarded, so a
        non-dict entry raises AttributeError. We pin the fail-fast behavior
        with a message match so a switch to a typed guard (e.g. raising
        ValueError, or skipping malformed entries) is a deliberate,
        visible change rather than a silent one; hardening the production
        code belongs to a separate issue, not this test-only PR.

        The match is limited to the attribute name ``get`` on purpose:
        CPython's surrounding wording ("has no attribute", quoting, any
        future hint suffix) is not part of the language contract and
        changes between versions, so pinning it would turn an interpreter
        upgrade into an unrelated CI failure.
        """
        req = make_request()
        chunk = {OpenAIField.CHOICES: ["not-a-dict"]}
        with pytest.raises(AttributeError, match=r"\bget\b"):
            req.update_token_id_cache(chunk)
        assert req.cached_token_ids == []

    def test_prompt_then_accumulate_combined(self):
        req = make_request()
        req.update_token_id_cache(
            {
                OpenAIField.PROMPT_TOKEN_IDS: [1, 2],
                OpenAIField.CHOICES: [{OpenAIField.TOKEN_IDS: [3]}],
            }
        )
        assert req.prompt_token_ids == [1, 2]
        assert req.cached_token_ids == [3]
