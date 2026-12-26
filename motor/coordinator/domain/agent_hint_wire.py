# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Body-side helpers for the AgentHint protocol.

The normalized protocol rides in ``request_json["agent_hint"]``. This module
only contains helpers that bridge that protocol into other consumers:
middleware priority extraction (before JSON request parsing), strict-priority
authentication, and translation of the canonical cache-control block into the
engine's legacy body shape. No request header carries hint payloads.
"""

import hmac

from motor.common.logger import get_logger
from motor.coordinator.domain.agent_hint_limits import (
    CACHE_TTL_DEFAULT as _CACHE_TTL_DEFAULT,
    CACHE_TTL_MAX as _CACHE_TTL_MAX,
    CACHE_TTL_MIN as _CACHE_TTL_MIN,
    parse_strict_int as _as_int,
)

logger = get_logger(__name__)

STRICT_PRIORITY_TOKEN_HEADER = "x-strict-priority-token"  # nosec B105 -- header name, not a credential
_STRICT_PRIORITY_TOKEN_HEADER_ALT = "X-Strict-Priority-Token"  # nosec B105 -- header name, not a credential


def extract_priority_from_agent_hint(agent_hint: object) -> int | None:
    """Extract the soft priority level from a body ``agent_hint`` object.

    ``priority_control.priority`` is canonical and wins over the top-level
    legacy ``priority`` field. Malformed payloads yield None and never raise.
    """
    if not isinstance(agent_hint, dict):
        return None
    priority_control = agent_hint.get("priority_control")
    if isinstance(priority_control, dict):
        candidate = priority_control.get("priority")
        if isinstance(candidate, dict):
            level = _as_int(candidate.get("level"))
            if level is not None:
                return level
        elif candidate is not None:
            level = _as_int(candidate)
            if level is not None:
                return level
    priority = agent_hint.get("priority")
    if isinstance(priority, dict):
        return _as_int(priority.get("level"))
    return _as_int(priority)


def extract_strict_priority_from_agent_hint(agent_hint: object) -> tuple[int, str | None] | None:
    """Extract canonical ``strict_priority.{level, reason}`` from a body hint.

    ``priority_control.strict_priority`` wins over the top-level legacy field,
    merged per field. Returns ``(level, reason)`` or None when no valid level
    is present. A malformed hint never raises.
    """
    if not isinstance(agent_hint, dict):
        return None
    strict = agent_hint.get("strict_priority")
    priority_control = agent_hint.get("priority_control")
    nested = None
    if isinstance(priority_control, dict):
        candidate = priority_control.get("strict_priority")
        if isinstance(candidate, dict):
            nested = candidate
    top = strict if isinstance(strict, dict) else None
    nested_level = _as_int(nested.get("level")) if nested is not None else None
    top_level = _as_int(top.get("level")) if top is not None else None
    level = nested_level if nested_level is not None else top_level
    if level is None:
        return None
    nested_reason = nested.get("reason") if nested is not None else None
    top_reason = top.get("reason") if top is not None else None
    if isinstance(nested_reason, str):
        reason = nested_reason
    elif isinstance(top_reason, str):
        reason = top_reason
    else:
        reason = None
    return level, reason


def _map_spec_cache_control(raw: object) -> dict | None:
    """Translate one canonical/legacy ``cache_control`` entry for the engine.

    The north-bound protocol uses ``type=ephemeral``, ``ttl_s`` and
    ``range{start,end,unit}``; the engine consumes ``type=ephemeral`` plus a
    ``ttl`` and logical ``msg_offset``. Returns None when there is nothing safe
    to forward, so a malformed hint never changes the request.
    """
    if isinstance(raw, list):
        if not raw:
            return None
        raw = raw[0]
    if not isinstance(raw, dict):
        return None

    cache_type = raw.get("type")
    cache_type = cache_type if isinstance(cache_type, str) else None
    if cache_type not in (None, "", "ephemeral"):
        logger.warning("agent_hint.cache_control.type=%r is not engine-representable; ignoring", cache_type)
        return None

    mapped: dict = {"type": "ephemeral"}
    if "ttl_s" in raw and raw.get("ttl_s") is not None:
        ttl_s = _as_int(raw.get("ttl_s"))
        if ttl_s is None:
            logger.warning("Invalid agent_hint.cache_control.ttl_s; using default %s", _CACHE_TTL_DEFAULT)
            ttl_s = _CACHE_TTL_DEFAULT
    elif "ttl" in raw:
        ttl_s = _as_int(raw.get("ttl"))
        if ttl_s is None:
            logger.warning("Invalid agent_hint.cache_control.ttl; using default %s", _CACHE_TTL_DEFAULT)
            ttl_s = _CACHE_TTL_DEFAULT
    else:
        ttl_s = None
    if ttl_s is not None:
        # Same [60, 3600] clamp as ``CacheControl``: the engine retention must not
        # outlive the Motor-side affinity pin, or KV leaks long after the pin expires.
        clamped_ttl = max(_CACHE_TTL_MIN, min(_CACHE_TTL_MAX, ttl_s))
        if clamped_ttl != ttl_s:
            logger.warning(
                "agent_hint.cache_control.ttl_s=%s out of range [%s, %s]; clamped to %s",
                ttl_s,
                _CACHE_TTL_MIN,
                _CACHE_TTL_MAX,
                clamped_ttl,
            )
        mapped["ttl"] = clamped_ttl

    msg_offset = _as_int(raw.get("msg_offset"))
    range_data = raw.get("range")
    if isinstance(range_data, dict):
        unit_raw = range_data.get("unit")
        unit = "message" if unit_raw is None else str(unit_raw)
        start = _as_int(range_data.get("start"))
        if start is not None and start < 0:
            start = None
        end = _as_int(range_data.get("end"))
        if end is not None and end < 0:
            end = None
        # ``message`` is the only protocol unit and start > 0 is not supported
        # yet, matching ``_normalize_spec_range``. Canonical range.end wins
        # over the legacy msg_offset; an invalid effective offset (< 1) drops
        # the whole cache_control block just as scheduler parsing does.
        if unit == "message" and start in (None, 0) and end is not None:
            if msg_offset is not None and msg_offset != end:
                logger.info(
                    "cache_control has both msg_offset=%s and range(message) end=%s; range.end wins.",
                    msg_offset,
                    end,
                )
            msg_offset = end
    if msg_offset is not None:
        if msg_offset < 1:
            logger.warning(
                "agent_hint.cache_control.msg_offset=%s out of range (1-based); dropping cache_control", msg_offset
            )
            return None
        mapped["msg_offset"] = msg_offset
    return mapped


def apply_spec_cache_control_to_engine_body(engine_body: dict) -> None:
    """Translate body ``agent_hint.cache_control`` into the engine body shape.

    ``engine_body`` is expected to own a private ``agent_hint`` dict so this
    write cannot leak back into the parse view. The canonical body is the only
    source; no header payload is merged.
    """
    if not isinstance(engine_body, dict):
        return
    agent_hint = engine_body.get("agent_hint")
    if not isinstance(agent_hint, dict):
        return
    if "cache_control" not in agent_hint:
        return
    mapped = _map_spec_cache_control(agent_hint.get("cache_control"))
    if mapped is None:
        agent_hint.pop("cache_control", None)
    else:
        agent_hint["cache_control"] = mapped


def extract_strict_priority_token(headers: dict | None) -> str | None:
    """Return the ``X-Strict-Priority-Token`` credential header value, or None."""
    if not isinstance(headers, dict):
        return None
    token = headers.get(STRICT_PRIORITY_TOKEN_HEADER)
    if token is None:
        token = headers.get(_STRICT_PRIORITY_TOKEN_HEADER_ALT)
    if not isinstance(token, str):
        return None
    token = token.strip()
    return token or None


def _constant_time_token_match(token: str, tokens: list[str]) -> bool:
    """Constant-time membership check for one bearer token.

    ``token in set(tokens)`` short-circuits on the first differing byte and
    exits as soon as a match is found, leaking the shared prefix length and the
    match position through timing (review 194909399). ``hmac.compare_digest``
    compares in constant time and every configured token is evaluated (the
    result is accumulated, never short-circuited), so the comparison cost does
    not depend on the token value or its position in the list.
    """
    token_bytes = token.encode("utf-8")
    matched = False
    for candidate in tokens:
        if not isinstance(candidate, str):
            continue
        if hmac.compare_digest(token_bytes, candidate.encode("utf-8")):
            matched = True
    return matched


def strict_priority_trusted(headers: dict | None, *, enabled: bool, tokens: list[str]) -> bool:
    """Trust rule shared by the rate-limit middleware and the dispatch entry.

    True only when the strict channel is enabled, the token list is
    non-empty, and the request carries a matching ``X-Strict-Priority-Token``.
    The strict claim itself still travels in the body ``agent_hint``; only its
    credential is a header. With ``enabled`` off this is always False — the
    default-off convention keeps the baseline untouched.
    """
    if not enabled or not tokens:
        return False
    token = extract_strict_priority_token(headers)
    return token is not None and _constant_time_token_match(token, tokens)
