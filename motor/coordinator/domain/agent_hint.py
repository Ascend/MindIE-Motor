# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""AgentHint for the request layer.

Defines the Pydantic schemas that parse and validate the ``agent_hint`` block
on incoming requests — session/parent-session identifiers, cache control,
context management, session control, latency control, and priority control —
and exposes the translator that converts ``CacheControl.msg_offset`` and
``ContextEdit.start/end`` from message-level indices into PagedAttention block
coordinates consumed by the scheduler.
"""

import copy
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

from motor.common.logger import get_logger
from motor.coordinator.domain.agent_hint_limits import (
    CACHE_TTL_DEFAULT as _CACHE_TTL_DEFAULT,
    CACHE_TTL_MAX as _CACHE_TTL_MAX,
    CACHE_TTL_MIN as _CACHE_TTL_MIN,
    parse_strict_int as _as_int,
)
from motor.coordinator.domain.session_identity import (
    HEADER_PARENT_SESSION_ID,
    SOURCE_AGENT_HINT,
    SOURCE_PARENT_HEADER,
    extract_native_session_identity,
    has_native_session_identity_input,
    is_valid_session_id,
    valid_session_header_value,
)

logger = get_logger(__name__)


_AGENT_HINT_KNOWN_FIELDS = frozenset(
    {
        "session_id",
        "parent_session_id",
        "session",
        "cache_control",
        "context_management",
        "session_control",
        "latency_control",
        "priority_control",
        "priority",
        "agent_status",
        "prediction",
        "strict_priority",
    }
)
_CACHE_TYPE_ALLOWED = frozenset({"ephemeral"})
_CACHE_TYPE_DEFAULT = "ephemeral"
_CACHE_MSG_OFFSET_DEFAULT = None
_CACHE_RANGE_UNITS_ALLOWED = frozenset({"message"})
_CACHE_RANGE_UNIT_DEFAULT = "message"
_SESSION_RELATIONS_ALLOWED = frozenset({"fork", "spawn", "handoff"})
_SESSION_JOINS_ALLOWED = frozenset({"sync", "async"})
_SESSION_JOIN_DEFAULT = "sync"
# Canonical lifecycle states. ``tool``/``suspend`` are kept as deprecated
# wire aliases so older harnesses keep working; they normalize to ``pause``.
_AGENT_STATUS_STATES_ALLOWED = frozenset({"pause", "resume", "running", "finalize"})
_AGENT_STATUS_STATE_ALIASES = {"tool": "pause", "suspend": "pause"}
# Prediction keeps the historical state vocabulary: it is a forecast field,
# not the session lifecycle contract.
_AGENT_STATES_ALLOWED = frozenset({"running", "tool", "pause", "suspend", "finalize"})
_EDIT_TYPES_ALLOWED = frozenset({"offload", "prefetch", "evict"})
_EDIT_TARGETS_ALLOWED = frozenset({"session", "messages", "tools"})
_EDIT_TARGET_DEFAULT = "session"
# Normalized session lifecycle states carried by the body ``agent_hint.session`` block.
_SESSION_STATES_ALLOWED = frozenset({"start", "pause", "resume", "stop", "compact", "append"})
_SESSION_STATE_DEFAULT = None
_SESSION_CONTROL_TYPES_ALLOWED = frozenset({"start", "pause", "stop", "compact", "resume"})
_SESSION_CONTROL_EDIT_TYPES = {
    "pause": "offload",
    "stop": "evict",
    "compact": "evict",
    "resume": "prefetch",
}
_CACHE_SERVER_ONLY_FIELDS = frozenset({"block_offset", "intra_block_offset", "token_offset"})
_EDIT_SERVER_ONLY_FIELDS = frozenset(
    {
        "block_start",
        "block_intra_start",
        "start_token",
        "block_end",
        "block_intra_end",
        "end_token",
    }
)


class CacheControl(BaseModel):
    """KV cache control.

    The body ``agent_hint.cache_control`` block accepts both the canonical form
    (``ttl_s`` plus ``range``) and the legacy form (``ttl`` plus
    ``msg_offset``); both produce ``type='ephemeral'``. The canonical
    ``range_*`` fields are derived from ``range`` (``unit=message`` maps onto
    ``msg_offset``). ``message`` is the only ``range.unit`` the protocol
    defines, so any other unit drops the range (see
    ``_normalize_spec_range``).
    """

    type: str = Field(default=_CACHE_TYPE_DEFAULT, description="Cache type; only 'ephemeral' is supported.")
    ttl: int = Field(default=_CACHE_TTL_DEFAULT, description="Cache TTL in seconds; clamped to [60, 3600].")
    msg_offset: int | None = Field(
        default=_CACHE_MSG_OFFSET_DEFAULT,
        description=(
            "1-based message index at which cache_control takes effect; None means no effect point is "
            "available (e.g. the request carried no messages), so no block coordinate is produced."
        ),
    )
    range_start: int | None = Field(
        default=None,
        description="Effective range start (inclusive); from spec range.start, default 0.",
    )
    range_end: int | None = Field(
        default=None,
        description="Effective range end (exclusive); from spec range.end. For unit=message drives msg_offset.",
    )
    range_unit: str | None = Field(
        default=None,
        description="Effective range unit; 'message' is the only protocol value. None when no range was supplied.",
    )
    # Server-side derived flag (never serialized into the engine payload): ``ttl`` has a
    # spec default of 300, so only this flag distinguishes "the client asked for a
    # retention" from "the client said nothing and we filled the default". The cache
    # lifecycle only acts on explicit retention (design 20261015-03 §7 D1).
    ttl_explicit: bool = Field(
        default=False,
        exclude=True,
        description="True when the client explicitly supplied ttl/ttl_s; derived at parse time.",
    )
    block_offset: int | None = Field(
        default=None,
        description="Block index (token_idx // block_size); filled by attach_block_offsets server-side.",
    )
    intra_block_offset: int | None = Field(
        default=None,
        description="Intra-block offset (token_idx % block_size); filled by attach_block_offsets server-side.",
    )
    token_offset: int | None = Field(
        default=None,
        description="Cumulative token count (= block_offset*block_size + intra_block_offset); filled by attach_block_offsets server-side.",
    )

    @field_validator("type", mode="before")
    @classmethod
    def _validate_type(cls, value: Any) -> str:
        if value is None or (isinstance(value, str) and value == ""):
            return _CACHE_TYPE_DEFAULT
        value = str(value)
        if value not in _CACHE_TYPE_ALLOWED:
            logger.warning(
                "Invalid cache_control.type=%r; dropping cache_control (allowed: %s).",
                value,
                sorted(_CACHE_TYPE_ALLOWED),
            )
            raise ValueError(f"unsupported cache_control.type: {value!r}")
        return value

    @field_validator("ttl", mode="before")
    @classmethod
    def _validate_ttl(cls, value: Any) -> int:
        value = _finite_int(value, "cache_control.ttl", default=None)
        if value is None:
            logger.warning(
                "Invalid cache_control.ttl=%s; using default %s",
                value,
                _CACHE_TTL_DEFAULT,
            )
            return _CACHE_TTL_DEFAULT
        if value < _CACHE_TTL_MIN or value > _CACHE_TTL_MAX:
            clamped = max(_CACHE_TTL_MIN, min(_CACHE_TTL_MAX, value))
            logger.warning(
                "cache_control.ttl=%s out of range [%s, %s]; clamped to %s",
                value,
                _CACHE_TTL_MIN,
                _CACHE_TTL_MAX,
                clamped,
            )
            return clamped
        return value

    @field_validator("msg_offset", mode="before")
    @classmethod
    def _validate_msg_offset(cls, value: Any) -> int | None:
        if value is None:
            return None
        parsed = _as_int(value)
        if parsed is None:
            logger.warning(
                "Invalid cache_control.msg_offset=%s; treating as unset (None).",
                value,
            )
        return parsed


class ContextEdit(BaseModel):
    """Context edit operation."""

    type: str = Field(..., description="One of 'offload' / 'prefetch' / 'evict'; must be specified explicitly.")
    start: int | None = Field(default=None, description="Inclusive start msg index; None = 0.")
    end: int | None = Field(
        default=None,
        description="Exclusive end msg index (Python-slice convention: edits cover messages[start:end]); None = len(messages) (include all).",
    )
    target: str = Field(
        default=_EDIT_TARGET_DEFAULT,
        description="What to operate on; 'session' (default) / 'messages' / 'tools'.",
    )
    block_start: int | None = Field(
        default=None,
        description="block_idx for start message index; filled by server.",
    )
    block_intra_start: int | None = Field(
        default=None,
        description="intra_block_offset for start message index; filled by server.",
    )
    start_token: int | None = Field(
        default=None,
        description="token_idx for start message index; filled by server.",
    )
    block_end: int | None = Field(
        default=None,
        description="block_idx for end message index; filled by server.",
    )
    block_intra_end: int | None = Field(
        default=None,
        description="intra_block_offset for end message index; filled by server.",
    )
    end_token: int | None = Field(
        default=None,
        description="token_idx for end message index; filled by server.",
    )

    @field_validator("type", mode="before")
    @classmethod
    def _validate_type(cls, value: Any) -> str:
        value = str(value)
        if value not in _EDIT_TYPES_ALLOWED:
            logger.warning(
                "Unsupported context_edit.type=%r; expected one of %s. Dropping edit.",
                value,
                sorted(_EDIT_TYPES_ALLOWED),
            )
            raise ValueError(f"unsupported context_edit.type: {value!r}")
        return value

    @field_validator("start", mode="before")
    @classmethod
    def _validate_start(cls, value: Any) -> int | None:
        if value is None:
            return None
        value = _finite_int(value, "context_edit.start")
        if value is None:
            logger.warning("Invalid context_edit.start=%s; using default %s", value, None)
            return None
        if value < 0:
            logger.warning("context_edit.start=%s less than %s", value, 0)
        return value

    @field_validator("end", mode="before")
    @classmethod
    def _validate_end(cls, value: Any) -> int | None:
        if value is None:
            return None
        value = _finite_int(value, "context_edit.end")
        if value is None:
            logger.warning("Invalid context_edit.end=%s; using default %s", value, None)
            return None
        if value < 0:
            logger.warning("context_edit.end=%s less than %s", value, 0)
        return value

    @field_validator("target", mode="before")
    @classmethod
    def _validate_target(cls, value: Any) -> str:
        if value is None:
            return _EDIT_TARGET_DEFAULT
        value = str(value)
        if value not in _EDIT_TARGETS_ALLOWED:
            logger.warning(
                "Invalid context_edit.target=%r; using default %r.",
                value,
                _EDIT_TARGET_DEFAULT,
            )
            return _EDIT_TARGET_DEFAULT
        return value


def parse_manage_request(value: Any) -> bool:
    """Parse a raw `manage_request` value into bool.

    Accepts JSON bool, 0/1 integers, and case-insensitive 'true'/'false' strings.
    Any other type falls back to False (with a warning logged).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    logger.warning(
        "Invalid context_management.manage_request=%r; using False",
        value,
    )
    return False


class ContextManagement(BaseModel):
    """Context management."""

    manage_request: bool = Field(
        default=False,
        description=(
            "True if this is a KVC management request; the request body itself "
            "is not executed, only the context edits are processed."
        ),
    )
    edits: list[ContextEdit] = Field(default_factory=list, description="List of context edit operations.")

    @field_validator("manage_request", mode="before")
    @classmethod
    def _validate_manage_request(cls, value: Any) -> bool:
        return parse_manage_request(value)


class SessionControl(BaseModel):
    """Session-level lifecycle control.

    ``type`` is one of 'start' / 'pause' / 'stop' / 'compact' / 'resume'.
    pause / stop / compact / resume are translated into a session-targeted
    context_management manage-request by apply_session_control_autofill;
    'start' carries no context semantics.
    """

    type: str = Field(..., description="One of 'start' / 'pause' / 'stop' / 'compact' / 'resume'.")

    @field_validator("type", mode="before")
    @classmethod
    def _validate_type(cls, value: Any) -> str:
        value = str(value)
        if value not in _SESSION_CONTROL_TYPES_ALLOWED:
            logger.warning(
                "Unsupported session_control.type=%r; expected one of %s. Dropping session_control.",
                value,
                sorted(_SESSION_CONTROL_TYPES_ALLOWED),
            )
            raise ValueError(f"unsupported session_control.type: {value!r}")
        return value


class PriorityHint(BaseModel):
    """Normalized priority block (``priority_control.priority`` / ``strict_priority``)."""

    level: int | None = Field(default=None, description="Priority level; higher value means higher priority.")
    reason: str | None = Field(default=None, description="Reason the level was set, e.g. 'critical_path'.")


class PriorityControl(BaseModel):
    """Priority hint. ``priority`` remains an int for legacy consumers; the
    normalized ``{level, reason}`` form is flattened into these two fields.
    ``strict_priority`` is kept nested because it has its own trust gate.
    """

    priority: int | None = Field(default=None, description="Priority hint; higher value means higher priority.")
    reason: str | None = Field(
        default=None, description="Why the level was set, e.g. 'user_waiting' (E3: retained for audit)."
    )
    strict_priority: PriorityHint | None = Field(default=None, description="Strict priority block, if supplied.")


class PredictionTool(BaseModel):
    """Predicted tool invocation (spec ``prediction.next_action.tools[]``)."""

    name: str | None = Field(default=None, description="Predicted tool name.")
    expected_duration_s: int | None = Field(default=None, description="Expected tool duration in seconds.")


class PredictionNextAction(BaseModel):
    """Predicted next action (spec ``prediction.next_action``)."""

    state: str | None = Field(default=None, description="Predicted next state; see agent_status states.")
    tools: list[PredictionTool] = Field(default_factory=list, description="Predicted tools with expected durations.")
    prob: float | None = Field(default=None, description="Probability of the next action, in [0, 1].")

    @field_validator("state", mode="before")
    @classmethod
    def _validate_state(cls, value: Any) -> str | None:
        if value is None:
            return None
        value = str(value)
        if value not in _AGENT_STATES_ALLOWED:
            logger.warning(
                "Invalid prediction.next_action.state=%r; expected one of %s. Dropping next_action.state.",
                value,
                sorted(_AGENT_STATES_ALLOWED),
            )
            return None
        return value

    @field_validator("prob", mode="before")
    @classmethod
    def _validate_prob(cls, value: Any) -> float | None:
        if value is None:
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            logger.warning("Invalid prediction.next_action.prob=%s; treating as unset (None).", value)
            return None
        if not 0.0 <= value <= 1.0:
            logger.warning("prediction.next_action.prob=%s out of [0, 1]; treating as unset (None).", value)
            return None
        return value


class LatencyControl(BaseModel):
    """Normalized latency/SLO hint.

    ``latency_sensitivity`` is retained for legacy body clients; the other
    fields follow the normalized body protocol.
    """

    latency_sensitivity: int | None = Field(default=None, description="Latency sensitivity hint (ms).")
    remaining_calls: int | None = Field(default=None, description="Estimated remaining calls after this one.")
    output_tokens: int | None = Field(default=None, description="Estimated output tokens for this call.")
    interval_ms: int | None = Field(default=None, description="Estimated gap to the next call in ms.")
    latency_ms: int | None = Field(default=None, description="Estimated duration of this call in ms.")
    latency_sensitive: int | None = Field(default=None, description="Latency sensitivity level.")
    next_action: PredictionNextAction | None = Field(default=None, description="Predicted next action.")


class DerivationHint(BaseModel):
    """How a session was derived from its parent (spec ``session.derivation``)."""

    relation: str = Field(..., description="One of 'fork' / 'spawn' / 'handoff'.")
    join: str = Field(
        default=_SESSION_JOIN_DEFAULT,
        description="'sync' (parent waits for the child) or 'async'; default 'sync'.",
    )
    fork_point: int | None = Field(
        default=None,
        description="For 'fork': child inherits parent messages [0, fork_point); None = not applicable.",
    )

    @field_validator("relation", mode="before")
    @classmethod
    def _validate_relation(cls, value: Any) -> str:
        value = str(value)
        if value not in _SESSION_RELATIONS_ALLOWED:
            logger.warning(
                "Invalid session.derivation.relation=%r; expected one of %s. Dropping derivation.",
                value,
                sorted(_SESSION_RELATIONS_ALLOWED),
            )
            raise ValueError(f"unsupported derivation.relation: {value!r}")
        return value

    @field_validator("join", mode="before")
    @classmethod
    def _validate_join(cls, value: Any) -> str:
        if value is None or (isinstance(value, str) and value == ""):
            return _SESSION_JOIN_DEFAULT
        value = str(value)
        if value not in _SESSION_JOINS_ALLOWED:
            logger.warning(
                "Invalid session.derivation.join=%r; expected one of %s. Using default %r.",
                value,
                sorted(_SESSION_JOINS_ALLOWED),
                _SESSION_JOIN_DEFAULT,
            )
            return _SESSION_JOIN_DEFAULT
        return value

    @field_validator("fork_point", mode="before")
    @classmethod
    def _validate_fork_point(cls, value: Any) -> int | None:
        if value is None:
            return None
        value = _finite_int(value, "session.derivation.fork_point")
        if value is None:
            logger.warning("Invalid session.derivation.fork_point=%s; treating as unset (None).", value)
            return None
        if value < 0:
            logger.warning("session.derivation.fork_point=%s less than 0; treating as unset (None).", value)
            return None
        return value


class SessionHint(BaseModel):
    """Normalized ``session`` block inside body ``agent_hint``.

    session_id / parent_session_id come from the body view: nested session
    fields override flat body fields, then native harness identity and legacy
    ``x-parent-session-id`` provide the fallback. The remaining fields
    (derivation / agent_type / call_index / epoch / state) are consumed by the
    scheduler and lifecycle controller.
    """

    session_id: str | None = Field(default=None, description="Session ID; stable within one context.")
    parent_session_id: str | None = Field(default=None, description="Parent session ID; None for a root session.")
    derivation: DerivationHint | None = Field(default=None, description="Derivation relation to the parent session.")
    agent_type: str | None = Field(default=None, description="Agent type identifier.")
    call_index: int | None = Field(default=None, description="Call ordinal within the session, starting at 1.")
    epoch: int | None = Field(
        default=None,
        description="Context version; incremented after context rewrite/compaction.",
    )
    state: str | None = Field(
        default=_SESSION_STATE_DEFAULT,
        description="Normalized lifecycle state: start/pause/resume/stop/compact/append.",
    )

    @field_validator("state", mode="before")
    @classmethod
    def _validate_state(cls, value: Any) -> str | None:
        if value is None:
            return _SESSION_STATE_DEFAULT
        value = str(value)
        if value not in _SESSION_STATES_ALLOWED:
            logger.warning(
                "Invalid session.state=%r; expected one of %s. Treating as unset.",
                value,
                sorted(_SESSION_STATES_ALLOWED),
            )
            return _SESSION_STATE_DEFAULT
        return value

    @field_validator("call_index", mode="before")
    @classmethod
    def _validate_call_index(cls, value: Any) -> int | None:
        if value is None:
            return None
        value = _finite_int(value, "session.call_index")
        if value is None:
            logger.warning("Invalid session.call_index=%s; treating as unset (None).", value)
            return None
        if value < 1:
            logger.warning("session.call_index=%s less than 1; treating as unset (None).", value)
            return None
        return value

    @field_validator("epoch", mode="before")
    @classmethod
    def _validate_epoch(cls, value: Any) -> int | None:
        if value is None:
            return None
        value = _finite_int(value, "session.epoch")
        if value is None:
            logger.warning("Invalid session.epoch=%s; treating as unset (None).", value)
            return None
        if value < 0:
            logger.warning("session.epoch=%s less than 0; treating as unset (None).", value)
            return None
        return value


class AgentStatusTool(BaseModel):
    """Tool an agent is waiting on while paused (spec ``agent_status.tools[]``)."""

    name: str | None = Field(default=None, description="Tool name; 'agent:<agent_type>' when waiting on a child agent.")
    call_id: str | None = Field(default=None, description="Tool call ID.")
    child_session_id: str | None = Field(default=None, description="Child session ID when waiting on a child agent.")


class AgentStatusHint(BaseModel):
    """Legacy agent lifecycle status (``agent_status``).

    Normalized requests carry lifecycle state in ``session.state``. This block
    remains a legacy request-body fallback and is not the primary in-band
    control channel.
    """

    state: str = Field(..., description="One of 'pause' / 'resume' / 'running' / 'finalize'.")
    state_since_ms: int | None = Field(default=None, description="Unix ms timestamp when the state was entered.")
    reason: str | None = Field(default=None, description="State reason, e.g. 'await_tool', 'human_approval'.")
    tools: list[AgentStatusTool] = Field(default_factory=list, description="Tools awaited while paused.")

    @field_validator("state_since_ms", mode="before")
    @classmethod
    def _validate_state_since_ms(cls, value: Any) -> int | None:
        return _finite_int(value, "agent_status.state_since_ms")

    @field_validator("state", mode="before")
    @classmethod
    def _validate_state(cls, value: Any) -> str:
        value = str(value)
        normalized = _AGENT_STATUS_STATE_ALIASES.get(value, value)
        if normalized not in _AGENT_STATUS_STATES_ALLOWED:
            logger.warning(
                "Invalid agent_status.state=%r; expected one of %s. Dropping agent_status.",
                value,
                sorted(_AGENT_STATUS_STATES_ALLOWED),
            )
            raise ValueError(f"unsupported agent_status.state: {value!r}")
        if normalized != value:
            logger.debug("agent_status.state=%r normalized to %r (deprecated alias).", value, normalized)
        return normalized


class PredictionHint(BaseModel):
    """Statistical prediction of the remaining agent workload (spec ``prediction``).

    Stored for forward compatibility; Phase 5 consumes output_tokens /
    remaining_calls (demand estimation) and interval_ms / next_action
    (predictive warm-up). ``latency_ms`` additionally keeps its existing
    latency_control mapping (wire layer).
    """

    remaining_calls: int | None = Field(default=None, description="Estimated remaining calls after this one.")
    output_tokens: int | None = Field(default=None, description="Estimated output tokens for this call.")
    interval_ms: int | None = Field(
        default=None, description="Estimated gap between this call's end and the next start."
    )
    latency_ms: int | None = Field(default=None, description="Estimated duration of this call.")
    remaining_time_ms: int | None = Field(default=None, description="Estimated remaining time until the session ends.")
    expected_resume_s: int | None = Field(
        default=None,
        description="Estimated seconds until resume after 'pause' / 'suspend'.",
    )
    next_action: PredictionNextAction | None = Field(default=None, description="Predicted next action.")

    @field_validator(
        "remaining_calls",
        "output_tokens",
        "interval_ms",
        "latency_ms",
        "remaining_time_ms",
        "expected_resume_s",
        mode="before",
    )
    @classmethod
    def _validate_non_negative_int(cls, value: Any) -> int | None:
        if value is None:
            return None
        value = _finite_int(value, "prediction value")
        if value is None:
            logger.warning("Invalid prediction value=%s; treating as unset (None).", value)
            return None
        if value < 0:
            logger.warning("prediction value=%s less than 0; treating as unset (None).", value)
            return None
        return value


class AgentHintInfo(BaseModel):
    """
    Structured info parsed from the OpenAI request's agent_hint.

    In the minimal version, only session_id / parent_session_id / cache_control
    are consumed by the Scheduler. context_management / latency_control /
    priority_control are parsed and populated for forward compatibility but
    do not currently drive scheduling decisions.
    """

    session_id: str | None = Field(default=None, description="Session ID; supplied by client or auto-generated.")
    parent_session_id: str | None = Field(
        default=None, description="Parent session ID; usually the main agent's session."
    )
    session_source: str | None = Field(
        default=None,
        description="Internal source used to resolve the session identity (never sent to the engine).",
    )
    session_hint: SessionHint | None = Field(
        default=None,
        description="Normalized session block inside the body agent_hint.",
    )
    cache_control: CacheControl | None = Field(default=None, description="KV cache control hint.")
    context_management: ContextManagement | None = Field(
        default=None, description="Context management hint; edits may be session-targeted manage requests."
    )
    session_control: SessionControl | None = Field(
        default=None,
        description=(
            "Legacy session-level lifecycle control. After "
            "apply_session_control_autofill, session_control is translated into "
            "context_management; consumers act on context_management only."
        ),
    )
    latency_control: LatencyControl | None = Field(default=None, description="Normalized latency and next-action hint.")
    priority_control: PriorityControl | None = Field(
        default=None, description="Normalized priority hint (nested or legacy flat form)."
    )
    agent_status: AgentStatusHint | None = Field(
        default=None,
        description="Legacy agent lifecycle status; normalized state is session.state.",
    )
    prediction: PredictionHint | None = Field(
        default=None,
        description="Workload prediction; parsed and stored (Phase 5 consumes).",
    )
    strict_priority_trusted: bool = Field(
        default=False,
        description="WP-E2: True only when strict_priority survived the entry trust gate.",
    )
    strict_priority: PriorityHint | None = Field(
        default=None,
        description=(
            "Strict priority from priority_control.strict_priority; trust-gated before any scheduling decision."
        ),
    )
    raw_extra: dict | None = Field(
        default_factory=dict, description="Pass-through dict for unrecognized extension fields in agent_hint."
    )


def _normalize_spec_range(
    data: dict,
    msg_offset: int | None,
) -> tuple[int | None, int | None, str | None, int | None]:
    """Map spec ``cache_control.range`` onto range_* fields and (maybe) msg_offset.

    Returns ``(range_start, range_end, range_unit, derived_msg_offset)``:

    - ``unit=message`` with ``start`` absent/0: ``range.end`` (exclusive end of
      messages [0, end)) maps to ``msg_offset=end`` (1-based effective start) so
      the existing block-coordinate translation chain applies unchanged.
    - ``start > 0`` is not supported yet: the range is dropped with a WARNING.
    - Any other ``unit`` is rejected (``message`` is the only value the protocol
      defines): the range is dropped with a WARNING, so no effect point is derived
      from it and the declaration falls back to the no-range default.

    Canonical ``range.end`` wins over a coexisting legacy ``msg_offset``.
    """
    if not isinstance(data, dict):
        return None, None, None, None
    unit_raw = data.get("unit")
    unit = _CACHE_RANGE_UNIT_DEFAULT if unit_raw is None else str(unit_raw)
    if unit not in _CACHE_RANGE_UNITS_ALLOWED:
        logger.warning(
            "Invalid cache_control.range.unit=%r; expected one of %s. Dropping range.",
            unit_raw,
            sorted(_CACHE_RANGE_UNITS_ALLOWED),
        )
        return None, None, None, None

    def _to_int(key: str) -> int | None:
        value = data.get(key)
        if value is None:
            return None
        value = _finite_int(value, f"cache_control.range.{key}")
        if value is None:
            logger.warning("Invalid cache_control.range.%s=%s; treating as unset.", key, data.get(key))
            return None
        if value < 0:
            logger.warning("cache_control.range.%s=%s less than 0; treating as unset.", key, value)
            return None
        return value

    range_start = _to_int("start")
    range_end = _to_int("end")
    derived_msg_offset = None
    # Only "message" passes the whitelist check above.
    if range_start not in (None, 0):
        logger.warning(
            "cache_control.range.start=%s with unit=message is not supported yet; dropping range.",
            range_start,
        )
        return None, None, None, None
    if range_end is not None:
        # [0, end) messages == effective from 1-based message `end`.
        derived_msg_offset = range_end
    if msg_offset is not None and derived_msg_offset is not None and msg_offset != derived_msg_offset:
        logger.info(
            "cache_control has both msg_offset=%s and range(message) end=%s; range.end wins.",
            msg_offset,
            derived_msg_offset,
        )
    return range_start, range_end, unit, derived_msg_offset


def _finalize_cache_control(
    cache_control: CacheControl,
    messages: list | None,
) -> CacheControl | None:
    """Shared msg_offset defaulting and bounds check for both cache_control sources.

    An unset ``msg_offset`` means no range narrowed the declaration, so it defaults to the
    whole conversation (``len(messages)``), matching the legacy contract. Ranges that cannot
    be interpreted are dropped upstream by ``_normalize_spec_range``, which therefore also
    falls back to this same whole-conversation default.
    """
    n = len(messages) if isinstance(messages, list) else None
    msg_offset = cache_control.msg_offset
    if msg_offset is None:
        if n is not None and n > 0:
            cache_control.msg_offset = n
    else:
        if msg_offset < 1:
            logger.warning(
                "cache_control.msg_offset=%s out of range [1, %s]; dropping cache_control.",
                msg_offset,
                (n) if n is not None else "len(messages)",
            )
            return None
        if n is not None and msg_offset > n:
            logger.warning(
                "cache_control.msg_offset=%s out of range [0, %s]; dropping cache_control.",
                msg_offset,
                n,
            )
            return None
    return cache_control


def _parse_spec_cache_control(
    data: Any,
    messages: list | None = None,
) -> CacheControl | None:
    """Parse body ``cache_control`` in canonical or legacy form.

    Canonical fields are ``type=ephemeral``, ``ttl_s`` (preferred over legacy
    ``ttl``) and ``range{start,end,unit}`` (``unit=message``, the only protocol
    value, maps onto the legacy ``msg_offset`` translation; any other unit drops
    the range). The same block also accepts legacy ``ttl``/``msg_offset``.
    """
    if isinstance(data, list):
        if not data:
            return None
        if len(data) > 1:
            logger.warning(
                "agent_hint carries %d cache_control entries; using the first (multi-entry not supported yet).",
                len(data),
            )
        data = data[0]
    if data is None:
        return None
    if not isinstance(data, dict):
        logger.warning(
            "agent_hint.cache_control is not a dict (got %s); ignoring.",
            type(data).__name__,
        )
        return None
    data = {k: v for k, v in data.items() if k not in _CACHE_SERVER_ONLY_FIELDS}
    ttl_s = data.pop("ttl_s", None)
    # Explicit retention means the client sent either alias; a bare ``type`` keeps the
    # default TTL but stays out of the lifecycle.
    ttl_explicit = ttl_s is not None or "ttl" in data
    if ttl_s is not None:
        # Spec-preferred alias wins over a coexisting legacy `ttl`.
        data["ttl"] = ttl_s
    range_data = data.pop("range", None)
    try:
        cache_control = CacheControl(**data)
    except Exception as e:
        logger.warning("Failed to parse cache_control: %s", e)
        return None
    cache_control.ttl_explicit = ttl_explicit

    range_start, range_end, range_unit, derived_msg_offset = _normalize_spec_range(range_data, cache_control.msg_offset)
    cache_control.range_start = range_start
    cache_control.range_end = range_end
    cache_control.range_unit = range_unit
    if derived_msg_offset is not None:
        cache_control.msg_offset = derived_msg_offset
    return _finalize_cache_control(cache_control, messages)


def _validate_edit_indices(
    edit: ContextEdit,
    messages: list | None,
    tools: list | None = None,
) -> bool:
    """
    Validate ContextEdit.start / ContextEdit.end:

    - start / end must be >= 0.
    - Bounds:
        * target="tools": [0, len(tools)].
        * otherwise: [0, len(messages)].
    - start < end when both are non-None; start >= end is invalid.

    Returns False (with WARNING) when any check fails; callers should drop
    the entry.
    """
    msg_count: int | None
    if isinstance(messages, list):
        msg_count = len(messages)
    else:
        msg_count = None

    # target="tools" validates indices against len(tools), not len(messages).
    if edit.target == "tools" and isinstance(tools, list):
        bound = len(tools)
        bound_name = "len(tools)"
        use_tools_bound = True
    else:
        bound = msg_count
        bound_name = "len(messages)"
        use_tools_bound = False

    start = edit.start
    end = edit.end
    dropped = False

    if start is not None and start < 0:
        logger.warning(
            "context_edit.start=%s less than 0; dropping edit (type=%s, target=%s).",
            start,
            edit.type,
            edit.target,
        )
        dropped = True
    if end is not None and end < 0:
        logger.warning(
            "context_edit.end=%s less than 0; dropping edit (type=%s, target=%s).",
            end,
            edit.type,
            edit.target,
        )
        dropped = True

    if bound is not None:
        if start is not None and start > bound:
            logger.warning(
                "context_edit.start=%s > %s=%s; dropping edit (type=%s, target=%s).",
                start,
                bound_name,
                bound,
                edit.type,
                edit.target,
            )
            dropped = True
        if end is not None and end > bound:
            logger.warning(
                "context_edit.end=%s > %s=%s; dropping edit (type=%s, target=%s).",
                end,
                bound_name,
                bound,
                edit.type,
                edit.target,
            )
            dropped = True

    if start is not None and end is not None and start >= end:
        logger.warning(
            "context_edit.start=%s >= end=%s; dropping edit (type=%s, target=%s).",
            start,
            end,
            edit.type,
            edit.target,
        )
        dropped = True

    # target="tools" with empty tools: bounds are meaningless; warn here for parity
    # with the offset translator, which also short-circuits.
    if use_tools_bound and bound == 0:
        logger.warning(
            "context_edit target='tools' but tools is empty; edit (type=%s) will be a no-op downstream.",
            edit.type,
        )

    return not dropped


def _parse_context_management(
    data: Any,
    messages: list | None = None,
    tools: list | None = None,
) -> ContextManagement | None:
    if not isinstance(data, dict):
        return None
    try:
        try:
            manage_request = parse_manage_request(data.get("manage_request", False))
        except TypeError:
            manage_request = False

        edits_raw = data.get("edits") or []
        edits: list[ContextEdit] = []
        for entry in edits_raw:
            if not isinstance(entry, dict):
                logger.warning(
                    "Ignoring non-dict context_management.edits entry: %r",
                    entry,
                )
                continue
            forged = sorted(k for k in entry if k in _EDIT_SERVER_ONLY_FIELDS)
            if forged:
                logger.warning(
                    "context_management.edits entry contains server-only "
                    "offset field(s) %s; dropping entire edit (type=%r) to "
                    "prevent client forgery.",
                    forged,
                    entry.get("type"),
                )
                continue
            try:
                edit = ContextEdit(**entry)
            except Exception as exc:
                logger.warning(
                    "Failed to parse context_management.edits entry: %s",
                    exc,
                )
                continue

            if not _validate_edit_indices(edit, messages, tools):
                continue
            edits.append(edit)

        if not manage_request and not edits:
            return None

        if manage_request and not edits:
            logger.warning(
                "context_management.manage_request=true with no usable edits; "
                "dropping context_management (set to None)."
            )
            return None
        return ContextManagement(manage_request=manage_request, edits=edits)
    except Exception as exc:
        logger.warning("Failed to parse context_management: %s", exc)
        return None


def _parse_session_control(data: Any) -> SessionControl | None:
    if not isinstance(data, dict):
        return None
    try:
        return SessionControl(type=data.get("type"))
    except ValidationError as exc:
        logger.warning("Failed to parse session_control: %s", exc)
        return None


class _SessionIntentSource(Enum):
    """Which hint field supplies the effective session-lifecycle intent."""

    ABSENT = auto()
    EXPLICIT = auto()
    CANONICAL = auto()
    LEGACY = auto()


@dataclass(frozen=True)
class _SessionIntent:
    """Shared session-lifecycle classification for validation and autofill."""

    source: _SessionIntentSource
    action: str | None = None
    raw_type: Any = None


def _resolve_session_intent(agent_hint_data: Any) -> _SessionIntent:
    """Resolve session intent with precedence explicit CM > session.state > legacy.

    A valid canonical ``session.state`` wins over any legacy ``session_control``
    value, including malformed or conflicting ones. Only a genuinely invalid
    or absent canonical state falls back to the legacy field.
    """
    if not isinstance(agent_hint_data, dict):
        return _SessionIntent(_SessionIntentSource.ABSENT)

    if _has_manage_request_session_edit(agent_hint_data):
        return _SessionIntent(_SessionIntentSource.EXPLICIT, action="explicit")

    session = agent_hint_data.get("session")
    state = session.get("state") if isinstance(session, dict) else None
    if isinstance(state, str) and state in _SESSION_STATES_ALLOWED:
        action = state if state in _SESSION_CONTROL_EDIT_TYPES else None
        return _SessionIntent(_SessionIntentSource.CANONICAL, action=action, raw_type=state)

    if "session_control" not in agent_hint_data:
        return _SessionIntent(_SessionIntentSource.ABSENT)
    sc_data = agent_hint_data.get("session_control")
    if not isinstance(sc_data, dict):
        return _SessionIntent(_SessionIntentSource.LEGACY)
    raw_type = sc_data.get("type")
    type_value = str(raw_type) if raw_type is not None else ""
    if type_value not in _SESSION_CONTROL_TYPES_ALLOWED:
        return _SessionIntent(_SessionIntentSource.LEGACY, raw_type=raw_type)
    action = type_value if type_value in _SESSION_CONTROL_EDIT_TYPES else None
    return _SessionIntent(_SessionIntentSource.LEGACY, action=action, raw_type=raw_type)


def _append_session_edit(agent_hint: dict, action: str) -> None:
    edit = {"type": _SESSION_CONTROL_EDIT_TYPES[action], "target": "session"}
    existing = agent_hint.get("context_management")
    if isinstance(existing, dict):
        merged = dict(existing)
        raw_edits = existing.get("edits")
        edits = list(raw_edits) if isinstance(raw_edits, list) else []
        if not any(
            isinstance(item, dict)
            and item.get("type") == edit["type"]
            and item.get("target", _EDIT_TARGET_DEFAULT) == _EDIT_TARGET_DEFAULT
            for item in edits
        ):
            edits.append(edit)
        merged["manage_request"] = True
        merged["edits"] = edits
        agent_hint["context_management"] = merged
    else:
        agent_hint["context_management"] = {
            "manage_request": True,
            "edits": [edit],
        }


def apply_session_control_autofill(request_json: dict) -> None:
    """Translate session lifecycle intent into agent_hint.context_management.

    Precedence is a valid session-targeted context_management, then a valid
    canonical ``session.state``, then legacy ``session_control``. Canonical
    intent never writes a synthetic legacy ``session_control`` back into the
    request. pause / stop / compact / resume inject offload / evict / evict /
    prefetch only when no explicit session edit already exists.
    """
    if not isinstance(request_json, dict):
        return
    agent_hint = request_json.get("agent_hint")
    if not isinstance(agent_hint, dict):
        return

    intent = _resolve_session_intent(agent_hint)
    raw_session_id = agent_hint.get("session_id")

    if intent.source is _SessionIntentSource.ABSENT:
        return

    if intent.source is _SessionIntentSource.EXPLICIT:
        if "session_control" in agent_hint:
            logger.warning(
                "agent_hint contains both session_control and context_management; "
                "keeping context_management and dropping session_control. session_id=%s",
                raw_session_id,
            )
            agent_hint.pop("session_control", None)
        return

    if intent.source is _SessionIntentSource.CANONICAL:
        if "session_control" in agent_hint:
            logger.warning(
                "agent_hint contains both session.state=%r and session_control; "
                "keeping session.state and dropping session_control. session_id=%s",
                intent.raw_type,
                raw_session_id,
            )
            agent_hint.pop("session_control", None)
        if intent.action is not None:
            _append_session_edit(agent_hint, intent.action)
        return

    if "session_control" not in agent_hint:
        return
    sc_data = agent_hint.get("session_control")
    if not isinstance(sc_data, dict):
        logger.warning(
            "agent_hint.session_control=%r is not a dict; dropping session_control. session_id=%s",
            sc_data,
            raw_session_id,
        )
        agent_hint.pop("session_control", None)
        return

    raw_type = sc_data.get("type")
    type_value = str(raw_type) if raw_type is not None else ""
    if type_value not in _SESSION_CONTROL_TYPES_ALLOWED:
        logger.warning(
            "Unsupported session_control.type=%r; expected one of %s. Dropping session_control. session_id=%s",
            raw_type,
            sorted(_SESSION_CONTROL_TYPES_ALLOWED),
            raw_session_id,
        )
        agent_hint.pop("session_control", None)
        return

    logger.info(
        "session_control.type=%s session_id=%s (raw, resolved later by parse_agent_hint)",
        type_value,
        raw_session_id,
    )
    if intent.action is not None:
        _append_session_edit(agent_hint, intent.action)


def session_control_implies_manage_request(agent_hint_data: Any) -> bool:
    """Return True when legacy session_control is the effective actionable intent."""
    intent = _resolve_session_intent(agent_hint_data)
    return intent.source is _SessionIntentSource.LEGACY and intent.action is not None


def _has_manage_request_session_edit(agent_hint_data: Any) -> bool:
    """Return True when raw context_management is a manage-request with a session-targeted edit.

    An edit is considered 'session-targeted' when its `target` field is either
    explicitly 'session' or absent (the V1.1 default is 'session' — see
    _EDIT_TARGET_DEFAULT). Malformed substructures are treated as 'no session
    edit' so that API validation keeps rejecting such bodies.
    """
    if not isinstance(agent_hint_data, dict):
        return False
    context_management = agent_hint_data.get("context_management")
    if not isinstance(context_management, dict):
        return False
    if not parse_manage_request(context_management.get("manage_request", False)):
        return False
    edits = context_management.get("edits")
    if not isinstance(edits, list):
        return False
    return any(isinstance(edit, dict) and edit.get("target", "session") == "session" for edit in edits)


def _session_state_implies_manage_request(agent_hint_data: Any) -> bool:
    """Return True when canonical session.state is the effective actionable intent."""
    intent = _resolve_session_intent(agent_hint_data)
    return intent.source is _SessionIntentSource.CANONICAL and intent.action is not None


def agent_hint_implies_manage_request(agent_hint_data: Any) -> bool:
    """Return True when the effective resolved session intent needs management.

    Uses the same precedence as autofill: an explicit session-targeted
    context_management wins over canonical session.state, which wins over the
    legacy session_control field.
    """
    return _resolve_session_intent(agent_hint_data).action is not None


def _parse_priority_control(data: Any) -> PriorityControl | None:
    """Parse normalized or legacy priority_control; None when nothing usable.

    Normalized form: ``{"priority": {"level": 3, "reason": "..."},
    "strict_priority": {"level": 3, "reason": "..."}}``. Legacy body form:
    ``{"priority": 3, "reason": "..."}``. Both are flattened to the existing
    int/reason fields so scheduler consumers keep their contract.
    """
    if not isinstance(data, dict):
        return None
    priority_value = data.get("priority")
    reason = None
    level = None
    if isinstance(priority_value, dict):
        priority_hint = _parse_priority_hint(priority_value)
        if priority_hint is not None:
            level = priority_hint.level
            reason = priority_hint.reason
    elif priority_value is not None:
        level = _finite_int(priority_value, "priority_control.priority")
        reason_value = data.get("reason")
        reason = reason_value if isinstance(reason_value, str) else None
    else:
        reason_value = data.get("reason")
        reason = reason_value if isinstance(reason_value, str) else None

    strict_priority = _parse_priority_hint(data.get("strict_priority"))
    if level is None and reason is None and strict_priority is None:
        return None
    return PriorityControl(priority=level, reason=reason, strict_priority=strict_priority)


def _parse_next_action(data: Any) -> PredictionNextAction | None:
    """Parse a ``next_action`` block shared by prediction and latency_control."""
    if not isinstance(data, dict):
        return None
    tools: list[PredictionTool] = []
    tools_data = data.get("tools")
    if isinstance(tools_data, list):
        for entry in tools_data:
            if not isinstance(entry, dict):
                logger.warning("Ignoring non-dict next_action.tools entry: %r", entry)
                continue
            expected_duration_s = entry.get("expected_duration_s")
            if expected_duration_s is not None:
                expected_duration_s = max(
                    0, _finite_int(expected_duration_s, "next_action.tools[].expected_duration_s") or 0
                )
            try:
                tools.append(PredictionTool(name=entry.get("name"), expected_duration_s=expected_duration_s))
            except ValidationError as exc:
                logger.warning("Invalid next_action.tools entry %r; dropping the entry: %s", entry, exc)
    elif tools_data is not None:
        logger.warning("next_action.tools=%r is not a list; dropping tools.", tools_data)
    try:
        return PredictionNextAction(state=data.get("state"), prob=data.get("prob"), tools=tools)
    except Exception as e:
        logger.warning("Failed to parse next_action: %s", e)
        return None


def _parse_latency_control(data: Any) -> LatencyControl | None:
    """Parse normalized latency_control with legacy ``latency_sensitivity`` fallback."""
    if not isinstance(data, dict):
        return None
    fields = (
        "remaining_calls",
        "output_tokens",
        "interval_ms",
        "latency_ms",
        "latency_sensitive",
        "latency_sensitivity",
    )
    parsed: dict[str, int | None] = {}
    for key in fields:
        value = data.get(key)
        if value is None:
            parsed[key] = None
            continue
        number = _finite_int(value, f"latency_control.{key}")
        if number is not None and number < 0:
            logger.warning("latency_control.%s=%s less than 0; treating as unset.", key, number)
            number = None
        parsed[key] = number
    if parsed["latency_sensitivity"] is None and parsed["latency_ms"] is not None:
        # Normalized protocol uses latency_ms; existing scheduler consumers read
        # latency_sensitivity, so expose the same value through the legacy slot.
        parsed["latency_sensitivity"] = parsed["latency_ms"]
    next_action = _parse_next_action(data.get("next_action"))
    if all(value is None for value in parsed.values()) and next_action is None:
        return None
    return LatencyControl(**parsed, next_action=next_action)


def apply_strict_priority_trust(
    agent_hint_info: "AgentHintInfo",
    headers: dict | None,
    strict_config: Any,
) -> bool:
    """Entry trust gate for Agent Hint `strict_priority` (WP-E2).

    A trusted claim (strict channel enabled + matching
    ``X-Strict-Priority-Token``) is kept and marked; anything else is
    STRIPPED (set to None) with a WARNING so no consumer can act on an
    untrusted client declaration. Returns True when a trusted strict
    priority is present after the gate.

    ``strict_config`` is the coordinator ``StrictPriorityConfig`` (duck-typed:
    ``enabled: bool``, ``tokens: list[str]``); None/absent disables the channel.
    """
    if agent_hint_info is None or agent_hint_info.strict_priority is None:
        return False
    from motor.coordinator.domain.agent_hint_wire import strict_priority_trusted

    enabled = bool(getattr(strict_config, "enabled", False))
    tokens = list(getattr(strict_config, "tokens", None) or [])
    if not strict_priority_trusted(headers, enabled=enabled, tokens=tokens):
        logger.warning(
            "strict_priority dropped (untrusted source): level=%s reason=%s",
            agent_hint_info.strict_priority.level,
            agent_hint_info.strict_priority.reason,
        )
        agent_hint_info.strict_priority = None
        if agent_hint_info.priority_control is not None:
            agent_hint_info.priority_control.strict_priority = None
        agent_hint_info.strict_priority_trusted = False
        return False
    agent_hint_info.strict_priority_trusted = True
    return True


def _finite_int(value: Any, field: str, default: Any = None) -> Any:
    """Convert ``value`` defensively with the middleware's strict JSON integer rules.

    Booleans, numeric strings, fractional and non-finite numbers are rejected so
    the same wire value cannot parse differently on the rate-limit and scheduler
    paths. A malformed optional hint warns and returns ``default``.
    """
    if value is None:
        return default
    parsed = _as_int(value)
    if parsed is None:
        logger.warning("Invalid %s=%r; treating as unset.", field, value)
        return default
    return parsed


def _parse_priority_hint(data: Any) -> PriorityHint | None:
    """Parse spec-form ``{level, reason}``; None for absent/malformed input."""
    if not isinstance(data, dict):
        return None
    level = data.get("level")
    if level is not None:
        level = _finite_int(level, "priority.level")
    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        logger.warning("Invalid priority reason=%r; treating as unset.", reason)
        reason = None
    if level is None and reason is None:
        return None
    return PriorityHint(level=level, reason=reason)


def _priority_hint_from_control(priority_value: Any, reason_value: Any = None) -> PriorityHint | None:
    """Parse one priority_control priority source in normalized or legacy form."""
    if isinstance(priority_value, dict):
        parsed = _parse_priority_hint(priority_value)
        if parsed is not None and parsed.reason is None and isinstance(reason_value, str):
            return PriorityHint(level=parsed.level, reason=reason_value)
        return parsed
    level = None
    if priority_value is not None:
        level = _finite_int(priority_value, "priority_control.priority")
    reason = reason_value if isinstance(reason_value, str) else None
    if level is None and reason is None:
        return None
    return PriorityHint(level=level, reason=reason)


def _merge_priority_hints(*sources: PriorityHint | None) -> PriorityHint | None:
    """Merge priority hints per field; earlier sources win over later fallbacks."""
    level = next((source.level for source in sources if source is not None and source.level is not None), None)
    reason = next((source.reason for source in sources if source is not None and source.reason is not None), None)
    if level is None and reason is None:
        return None
    return PriorityHint(level=level, reason=reason)


def _parse_session_hint(data: Any) -> SessionHint | None:
    """Parse the nested spec ``session{}`` block; None for absent/invalid input."""
    if not isinstance(data, dict):
        return None
    if not data:
        return None
    derivation = None
    derivation_data = data.get("derivation")
    if isinstance(derivation_data, dict) and derivation_data:
        try:
            derivation = DerivationHint(**derivation_data)
        except Exception as e:
            logger.warning("Failed to parse session.derivation: %s", e)
    elif derivation_data is not None:
        logger.warning("session.derivation=%r is not a dict; dropping derivation.", derivation_data)

    def _optional_str(key: str) -> str | None:
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            logger.warning("Invalid session.%s=%r; treating as unset.", key, value)
            return None
        return value

    try:
        return SessionHint(
            session_id=_optional_str("session_id"),
            parent_session_id=_optional_str("parent_session_id"),
            derivation=derivation,
            agent_type=_optional_str("agent_type"),
            call_index=data.get("call_index"),
            epoch=data.get("epoch"),
            state=data.get("state"),
        )
    except Exception as e:
        logger.warning("Failed to parse session hint: %s", e)
        return None


def _parse_agent_status(data: Any) -> AgentStatusHint | None:
    """Parse spec ``agent_status``; None for absent/invalid input (never raises)."""
    if not isinstance(data, dict) or not data:
        return None
    tools_data = data.get("tools")
    tools: list[AgentStatusTool] = []
    if isinstance(tools_data, list):
        for entry in tools_data:
            if not isinstance(entry, dict):
                logger.warning("Ignoring non-dict agent_status.tools entry: %r", entry)
                continue
            try:
                tools.append(
                    AgentStatusTool(
                        name=entry.get("name"),
                        call_id=entry.get("call_id"),
                        child_session_id=entry.get("child_session_id"),
                    )
                )
            except Exception as e:
                logger.warning("Failed to parse agent_status.tools entry: %s", e)
    elif tools_data is not None:
        logger.warning("agent_status.tools=%r is not a list; dropping tools.", tools_data)
    try:
        return AgentStatusHint(
            state=data.get("state"),
            state_since_ms=data.get("state_since_ms"),
            reason=data.get("reason"),
            tools=tools,
        )
    except Exception as e:
        logger.warning("Failed to parse agent_status: %s", e)
        return None


def _parse_prediction(data: Any) -> PredictionHint | None:
    """Parse spec ``prediction``; None for absent/invalid input (never raises)."""
    if not isinstance(data, dict) or not data:
        return None
    next_action = None
    next_action_data = data.get("next_action")
    if isinstance(next_action_data, dict):
        tools: list[PredictionTool] = []
        tools_data = next_action_data.get("tools")
        if isinstance(tools_data, list):
            for entry in tools_data:
                if not isinstance(entry, dict):
                    logger.warning("Ignoring non-dict prediction.next_action.tools entry: %r", entry)
                    continue
                expected_duration_s = entry.get("expected_duration_s")
                if expected_duration_s is not None:
                    expected_duration_s = max(
                        0, _finite_int(expected_duration_s, "prediction.next_action.tools[].expected_duration_s") or 0
                    )
                try:
                    tools.append(PredictionTool(name=entry.get("name"), expected_duration_s=expected_duration_s))
                except ValidationError as exc:
                    logger.warning("Invalid prediction.next_action.tools entry %r; dropping the entry: %s", entry, exc)
        elif tools_data is not None:
            logger.warning("prediction.next_action.tools=%r is not a list; dropping tools.", tools_data)
        try:
            next_action = PredictionNextAction(
                state=next_action_data.get("state"),
                prob=next_action_data.get("prob"),
                tools=tools,
            )
        except Exception as e:
            logger.warning("Failed to parse prediction.next_action: %s", e)
    elif next_action_data is not None:
        logger.warning("prediction.next_action=%r is not a dict; dropping next_action.", next_action_data)
    try:
        prediction = PredictionHint(
            remaining_calls=data.get("remaining_calls"),
            output_tokens=data.get("output_tokens"),
            interval_ms=data.get("interval_ms"),
            latency_ms=data.get("latency_ms"),
            remaining_time_ms=data.get("remaining_time_ms"),
            expected_resume_s=data.get("expected_resume_s"),
            next_action=next_action,
        )
    except Exception as e:
        logger.warning("Failed to parse prediction: %s", e)
        return None
    if prediction.model_dump(exclude_none=True) == {}:
        # Every supplied value was invalid/unset: collapse to None instead of
        # keeping an empty shell the scheduler would have to reason about.
        return None
    return prediction


def _is_valid_session_id(value: Any) -> bool:
    """Valid session id: non-empty, bounded UTF-8 and control-character free."""
    return is_valid_session_id(value)


def _resolve_session_ids(
    agent_hint_data: Any,
    headers: dict | None = None,
    nested: "SessionHint | None" = None,
    request_json: dict | None = None,
    request_path: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """
    Resolve and normalize session_id / parent_session_id.

    Per-field priority:
      1. The nested ``session{}`` block in the body ``agent_hint`` (canonical).
      2. The flat field in body ``agent_hint`` (legacy compatibility fallback).
      3. Native harness identity (Responses body, Claude Code, Codex, DSH,
         OpenCode) normalized as one complete source.
      4. Legacy x-parent-session-id fallback when no native harness session
         identity was selected.

    The normalized protocol is body-only; step 3 keeps the pre-normalization
    session-id headers working for clients that have not moved them into the
    body yet.

    Complement rule (single-agent clients typically send only one):
      - Only session_id valid         -> parent_session_id := session_id.
      - Only parent_session_id valid  -> session_id := parent_session_id.
      - Both valid                    -> keep as-is (parent/child hierarchy is
                                         the client's decision).
      - Both invalid                  -> normalize to None; do not generate IDs.
                                         If the client attempted to send them
                                         (body key present, nested session
                                         present or headers present), emit a
                                         WARNING.

    Returns:
        (session_id, parent_session_id, session_source): both ids are non-empty
        strings or both None; source is the resolved identity origin or None.
    """
    # Non-dict agent_hint (e.g. str/list): treat as empty dict to keep .get safe.
    if not isinstance(agent_hint_data, dict):
        agent_hint_data = {}

    nested_session_id = nested.session_id if nested is not None else None
    nested_parent_session_id = nested.parent_session_id if nested is not None else None
    flat_session_id = agent_hint_data.get("session_id")
    flat_parent_session_id = agent_hint_data.get("parent_session_id")
    session_id = nested_session_id if _is_valid_session_id(nested_session_id) else flat_session_id
    parent_session_id = (
        nested_parent_session_id if _is_valid_session_id(nested_parent_session_id) else flat_parent_session_id
    )
    # Distinguish "client didn't send" from "client sent but invalid"; only the
    # latter (or present headers) should warn — avoids log spam on plain
    # requests without agent_hint.
    body_has_any_session_id = (
        "session_id" in agent_hint_data
        or "parent_session_id" in agent_hint_data
        or (nested is not None and (nested.session_id is not None or nested.parent_session_id is not None))
    )

    native_identity = extract_native_session_identity(headers, request_json, request_path)
    session_source = None
    parent_source = None

    if _is_valid_session_id(session_id):
        session_source = SOURCE_AGENT_HINT
    else:
        session_id = None

    if _is_valid_session_id(parent_session_id):
        parent_source = SOURCE_AGENT_HINT
    else:
        parent_session_id = None

    native_session_used = False
    if session_id is None and native_identity is not None:
        session_id = native_identity.session_id
        session_source = native_identity.source
        native_session_used = True

    if parent_session_id is None:
        if native_session_used:
            if native_identity is not None and native_identity.parent_session_id is not None:
                parent_session_id = native_identity.parent_session_id
                parent_source = native_identity.source
        else:
            header_parent = valid_session_header_value(headers, HEADER_PARENT_SESSION_ID)
            if header_parent is not None:
                parent_session_id = header_parent
                parent_source = SOURCE_PARENT_HEADER

    # Apply complement rule to fill in any missing field.
    session_valid = _is_valid_session_id(session_id)
    parent_valid = _is_valid_session_id(parent_session_id)
    if session_valid and not parent_valid:
        if not native_session_used:
            logger.warning("parent_session_id is invalid(missing/empty/non-string), set parent_session_id = session_id")
        parent_session_id = session_id
    elif parent_valid and not session_valid:
        logger.warning("session_id is invalid(missing/empty/non-string), set session_id = parent_session_id")
        session_id = parent_session_id
        if session_source is None:
            session_source = parent_source
    elif not session_valid and not parent_valid:
        # Neither field has a usable value: normalize to None (overwrites dirty
        # values such as empty strings or non-strings).
        if (
            body_has_any_session_id
            or native_identity is not None
            or has_native_session_identity_input(headers, request_json, request_path)
        ):
            logger.warning(
                "session_id and parent_session_id are both missing/empty/non-string; passthrough (both will be None)"
            )
        session_id = None
        parent_session_id = None
        session_source = None

    return session_id, parent_session_id, session_source


def parse_agent_hint(
    request_json: dict,
    headers: dict | None = None,
    request_path: str | None = None,
) -> AgentHintInfo:
    """Parse the request body's ``agent_hint`` into :class:`AgentHintInfo`.

    ``request_json["agent_hint"]`` is the only carrier for normalized fields:
    ``session``, ``context_management``, ``latency_control``,
    ``priority_control`` and ``cache_control``. Canonical nested blocks win
    over legacy flat body fields; there is no cross-header merge.

    Unknown body fields are preserved in ``raw_extra`` so external extensions
    can be carried through without changing the schema: top-level keys by name,
    fields inside known blocks by dotted path (for example
    ``session.vendor_flag``). Per-field session-id priority: nested
    ``session{}`` > flat body fields > native harness identity > legacy
    ``x-parent-session-id`` fallback.
    """
    agent_hint_data = request_json.get("agent_hint", {}) if isinstance(request_json, dict) else {}
    if not isinstance(agent_hint_data, dict):
        # agent_hint exists but is not a mapping (e.g. str/list) — treat as empty.
        logger.warning(
            "agent_hint is not a dict (got %s); falling back to defaults",
            type(agent_hint_data).__name__,
        )
        agent_hint_data = {}

    messages = request_json.get("messages") if isinstance(request_json, dict) else None
    tools = request_json.get("tools") if isinstance(request_json, dict) else None

    def _canonical_block(key: str) -> Any:
        body_value = agent_hint_data.get(key)
        return body_value if isinstance(body_value, dict) else None

    def _canonical_priority_control() -> dict | None:
        """Merge canonical priority_control over its top-level legacy fallback."""
        body_block = agent_hint_data.get("priority_control")
        body_priority = body_block.get("priority") if isinstance(body_block, dict) else None
        body_reason = body_block.get("reason") if isinstance(body_block, dict) else None
        priority = _merge_priority_hints(
            _priority_hint_from_control(body_priority, body_reason),
            _priority_hint_from_control(agent_hint_data.get("priority")),
        )
        strict_priority = _merge_priority_hints(
            _parse_priority_hint(body_block.get("strict_priority") if isinstance(body_block, dict) else None),
            _parse_priority_hint(agent_hint_data.get("strict_priority")),
        )
        merged: dict[str, Any] = {}
        if priority is not None:
            merged["priority"] = {"level": priority.level, "reason": priority.reason}
        if strict_priority is not None:
            merged["strict_priority"] = {"level": strict_priority.level, "reason": strict_priority.reason}
        return merged or None

    nested_session = _parse_session_hint(_canonical_block("session"))
    agent_status = _parse_agent_status(_canonical_block("agent_status"))
    prediction = _parse_prediction(_canonical_block("prediction"))

    cache_entry = agent_hint_data.get("cache_control")
    first_cache_entry = cache_entry[0] if isinstance(cache_entry, list) and cache_entry else cache_entry
    cache_control = _parse_spec_cache_control(
        cache_entry,
        messages=messages,
    )

    context_management = _parse_context_management(
        _canonical_block("context_management"),
        messages=messages,
        tools=tools,
    )

    session_control = _parse_session_control(_canonical_block("session_control"))

    latency_control = _parse_latency_control(_canonical_block("latency_control"))

    priority_control = _parse_priority_control(_canonical_priority_control())

    session_id, parent_session_id, session_source = _resolve_session_ids(
        agent_hint_data,
        headers,
        nested_session,
        request_json=request_json,
        request_path=request_path,
    )

    raw_extra = {}
    for key, value in agent_hint_data.items():
        if key not in _AGENT_HINT_KNOWN_FIELDS:
            raw_extra[key] = value

    # Preserve extension fields inside known blocks as well. They are keyed by
    # dotted path so an extension cannot shadow a canonical field. This is
    # intentionally best-effort: unknown values are copied verbatim and never
    # affect parsing of the known protocol fields.
    nested_models = {
        SessionHint: {"derivation": DerivationHint},
        ContextManagement: {"edits": ContextEdit},
        LatencyControl: {"next_action": PredictionNextAction},
        PriorityControl: {"priority": PriorityHint, "strict_priority": PriorityHint},
        PredictionHint: {"next_action": PredictionNextAction},
        PredictionNextAction: {"tools": PredictionTool},
        AgentStatusHint: {"tools": AgentStatusTool},
    }

    def _collect_block_extra(block: Any, model_cls: type, prefix: str) -> None:
        if not isinstance(block, dict):
            return
        known = model_cls.model_fields
        spec_keys = {"ttl_s", "range"} if model_cls is CacheControl else set()
        for key, value in block.items():
            if key not in known and key not in spec_keys:
                raw_extra[f"{prefix}.{key}"] = copy.deepcopy(value)
        if model_cls is CacheControl and isinstance(block.get("range"), dict):
            for key, value in block["range"].items():
                if key not in {"start", "end", "unit"}:
                    raw_extra[f"{prefix}.range.{key}"] = copy.deepcopy(value)
        for field_name, child_cls in nested_models.get(model_cls, {}).items():
            child = block.get(field_name)
            if isinstance(child, list):
                for index, entry in enumerate(child):
                    _collect_block_extra(entry, child_cls, f"{prefix}.{field_name}[{index}]")
            elif isinstance(child, dict):
                _collect_block_extra(child, child_cls, f"{prefix}.{field_name}")

    block_models = {
        "session": SessionHint,
        "context_management": ContextManagement,
        "latency_control": LatencyControl,
        "priority_control": PriorityControl,
        "cache_control": CacheControl,
        "session_control": SessionControl,
        "agent_status": AgentStatusHint,
        "prediction": PredictionHint,
        "strict_priority": PriorityHint,
        "priority": PriorityHint,
    }
    for block_key, model_cls in block_models.items():
        block = first_cache_entry if block_key == "cache_control" else _canonical_block(block_key)
        _collect_block_extra(block, model_cls, block_key)

    return AgentHintInfo(
        session_id=session_id,
        parent_session_id=parent_session_id,
        session_source=session_source,
        session_hint=nested_session,
        cache_control=cache_control,
        context_management=context_management,
        session_control=session_control,
        latency_control=latency_control,
        priority_control=priority_control,
        strict_priority=priority_control.strict_priority if priority_control is not None else None,
        agent_status=agent_status,
        prediction=prediction,
        raw_extra=raw_extra,
    )


_DEFAULT_SYSTEM_MESSAGE: dict[str, str] = {"role": "system", "content": "context management messages"}
_DEFAULT_USER_MESSAGE: dict[str, str] = {"role": "user", "content": "context management messages"}


def ensure_minimum_messages_for_session_edits(
    request_json: dict,
    req_data: dict,
    api: str | None = None,
) -> None:
    agent_hint_data = request_json.get("agent_hint", {}) if isinstance(request_json, dict) else {}
    if not _has_manage_request_session_edit(agent_hint_data):
        return

    path = (api or "").split("?", 1)[0].rstrip("/")
    if path.endswith("/completions") and not path.endswith("/chat/completions"):
        return

    if path.endswith("/responses"):
        input_value = request_json.get("input")
        if input_value is None:
            new_list = [dict(_DEFAULT_USER_MESSAGE)]
            request_json["input"] = new_list
            req_data["input"] = new_list
            logger.warning(
                "Injecting default user input for manage_request=true session-targeted edit "
                "into missing Responses input."
            )
        elif isinstance(input_value, str) and input_value == "":
            value = _DEFAULT_USER_MESSAGE["content"]
            request_json["input"] = value
            req_data["input"] = value
            logger.warning(
                "Injecting default user input for manage_request=true session-targeted edit "
                "into empty Responses string input."
            )
        elif isinstance(input_value, list) and len(input_value) == 0:
            input_value.append(dict(_DEFAULT_USER_MESSAGE))
            logger.warning(
                "Injecting default user input for manage_request=true session-targeted edit "
                "into empty Responses input list."
            )
        return

    messages = request_json.get("messages")
    if path.endswith("/messages"):
        if messages is None:
            new_list = [dict(_DEFAULT_USER_MESSAGE)]
            request_json["messages"] = new_list
            req_data["messages"] = new_list
            logger.warning(
                "Injecting default user message into missing messages list for "
                "manage_request=true session-targeted edit."
            )
        elif isinstance(messages, list) and len(messages) == 0:
            messages.append(dict(_DEFAULT_USER_MESSAGE))
            logger.warning(
                "Injecting default user message into empty messages list for manage_request=true session-targeted edit."
            )
        return

    if messages is None:
        new_list = [dict(_DEFAULT_SYSTEM_MESSAGE), dict(_DEFAULT_USER_MESSAGE)]
        request_json["messages"] = new_list
        req_data["messages"] = new_list
        logger.warning(
            "Injecting default system and user message into empty/missing messages "
            "list for manage_request=true session-targeted edit; "
            "prevents apply_chat_template out-of-bounds crash downstream."
        )
        return
    if isinstance(messages, list) and len(messages) == 0:
        messages.append(dict(_DEFAULT_SYSTEM_MESSAGE))
        messages.append(dict(_DEFAULT_USER_MESSAGE))
        logger.warning(
            "Injecting default system and user message into empty messages list "
            "for manage_request=true session-targeted edit; "
            "prevents apply_chat_template out-of-bounds crash downstream."
        )
