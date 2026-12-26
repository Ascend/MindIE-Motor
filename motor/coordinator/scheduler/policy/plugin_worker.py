# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Private JSON-lines subprocess protocol; never imports unselected entry points."""

import inspect
import json
import sys
from dataclasses import asdict
from importlib.metadata import entry_points
from io import TextIOBase
from typing import Any

from motor.coordinator.scheduler.policy.api import (
    SUPPORTED_POLICY_API_VERSIONS,
    AffinityContext,
    CandidateId,
    CandidateSnapshot,
    EndpointSelectionPolicy,
    InstancePinCount,
    InstanceLoad,
    PinSnapshot,
    RequestContext,
    SelectionInput,
    SchedulingPolicy,
)

ENTRY_POINT_GROUP = "mindie_motor.scheduling_policies"
MAX_MESSAGE_BYTES = 1024 * 1024


def reject_json_constant(value: str) -> None:
    """Reject the non-standard numeric constants accepted by Python's JSON decoder."""
    raise ValueError("Invalid JSON numeric constant: %s" % value)


def _decode_line(line: bytes) -> dict:
    if len(line) > MAX_MESSAGE_BYTES or not line.endswith(b"\n"):
        raise ValueError("Plugin input exceeds message limit or has no newline")
    return json.loads(line, parse_constant=reject_json_constant)


def load_policy(name: str, options: dict[str, Any]) -> EndpointSelectionPolicy | SchedulingPolicy:
    """Load exactly one configured class and validate its API contract."""
    entries = [entry for entry in entry_points(group=ENTRY_POINT_GROUP) if entry.name == name]
    if len(entries) != 1:
        raise ValueError("Expected exactly one entry point for %r, found %d" % (name, len(entries)))
    entry = entries[0]
    dist = getattr(entry, "dist", None)
    print(
        "Scheduling plugin source name=%s package=%s version=%s entry=%s"
        % (
            name,
            dist.metadata.get("Name", "?") if dist is not None else "?",
            dist.version if dist is not None else "?",
            entry.value,
        ),
        file=sys.stderr,
    )
    policy_class = entry.load()
    if not isinstance(policy_class, type):
        raise ValueError("Entry point must be a scheduling policy class")
    is_v3 = issubclass(policy_class, SchedulingPolicy)
    is_v2 = issubclass(policy_class, EndpointSelectionPolicy)
    if not is_v2 and not is_v3:
        raise ValueError("Entry point must be an EndpointSelectionPolicy or SchedulingPolicy subclass")
    if policy_class.api_version not in SUPPORTED_POLICY_API_VERSIONS:
        raise ValueError("Incompatible scheduling policy API version")
    if is_v3:
        if policy_class.api_version != 3:
            raise ValueError("SchedulingPolicy must use API version 3")
        hook = "decide"
    else:
        if policy_class.api_version != 2:
            raise ValueError("EndpointSelectionPolicy must use API version 2")
        hook = "rank"
    method = getattr(policy_class, hook, None)
    if inspect.isabstract(policy_class) or not callable(method) or inspect.iscoroutinefunction(method):
        if hook == "rank":
            raise ValueError("Policy must override synchronous rank()")
        raise ValueError("Policy must override synchronous decide()")
    return policy_class(options=options)


def decode_selection(payload: dict) -> SelectionInput:
    """Rebuild only public DTOs from JSON; no live Motor objects cross the boundary."""
    candidates = tuple(CandidateSnapshot(**{**item, "id": CandidateId(**item["id"])}) for item in payload["candidates"])
    raw_affinity = payload.get("affinity")
    affinity = None
    if raw_affinity is not None:
        own_pin = raw_affinity.get("own_pin")
        parent_pin = raw_affinity.get("parent_pin")
        affinity = AffinityContext(
            session_id=raw_affinity.get("session_id"),
            parent_session_id=raw_affinity.get("parent_session_id"),
            epoch=raw_affinity.get("epoch"),
            own_pin=None if own_pin is None else PinSnapshot(**own_pin),
            parent_pin=None if parent_pin is None else PinSnapshot(**parent_pin),
            eligible_instance_ids=tuple(raw_affinity["eligible_instance_ids"]),
            placement_eligible_instance_ids=tuple(raw_affinity["placement_eligible_instance_ids"]),
            pin_counts=tuple(InstancePinCount(**item) for item in raw_affinity["pin_counts"]),
            instance_active_tokens=tuple(InstanceLoad(**item) for item in raw_affinity["instance_active_tokens"]),
            request_active_tokens=raw_affinity["request_active_tokens"],
            route_enabled=raw_affinity["route_enabled"],
            migration_allowed=raw_affinity["migration_allowed"],
            hard_pin=bool(raw_affinity.get("hard_pin", False)),
        )
    return SelectionInput(
        request=RequestContext(**payload["request"]),
        candidates=candidates,
        excluded=frozenset(CandidateId(**item) for item in payload["excluded"]),
        attempt=payload["attempt"],
        affinity=affinity,
    )


def main(protocol_output: TextIOBase | None = None) -> None:
    """Keep plugin stdout separate from protocol output, including constructor output."""
    if protocol_output is None:
        protocol_output = sys.stdout
    sys.stdout = sys.stderr

    def send(payload: dict) -> None:
        encoded = json.dumps(payload, allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("Plugin response exceeds message limit")
        protocol_output.write(encoded + "\n")
        protocol_output.flush()

    try:
        config = _decode_line(sys.stdin.buffer.readline(MAX_MESSAGE_BYTES + 1))
        policy = load_policy(config["name"], config["options"])
        send({"ready": True, "api_version": policy.api_version})
    except Exception as exc:
        send({"error": type(exc).__name__ + ": " + str(exc)[:512]})
        return
    while line := sys.stdin.buffer.readline(MAX_MESSAGE_BYTES + 1):
        if len(line) > MAX_MESSAGE_BYTES or not line.endswith(b"\n"):
            # End the protocol on a truncated frame rather than reading an unbounded tail.
            send({"error": "Plugin input exceeds message limit or has no newline"})
            return
        try:
            selection = decode_selection(_decode_line(line))
            if isinstance(policy, SchedulingPolicy):
                decision = policy.decide(selection)
                send({"decision": None if decision is None else asdict(decision)})
            else:
                ranked = policy.rank(selection)
                send({"ranked": None if ranked is None else [asdict(item) for item in ranked]})
        except Exception as exc:
            send({"error": type(exc).__name__ + ": " + str(exc)[:512]})


if __name__ == "__main__":
    main()
