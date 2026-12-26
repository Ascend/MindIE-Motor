# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Shared session-affinity store contract."""

from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple, Protocol, runtime_checkable

_DEFAULT_MAX_ENTRIES = 65536


class SessionPin(NamedTuple):
    """A pinned instance for one (role, session) pair.

    ``epoch`` mirrors the session context version of the request that created
    the pin; ``None`` when the client did not send one (no invalidation).
    """

    instance_id: int
    epoch: int | None
    endpoint_id: int | None = None


def _pin_reusable(
    pin: SessionPin | None,
    epoch: int | None,
    eligible_instance_ids: Iterable[int] | None,
) -> bool:
    if pin is None or eligible_instance_ids is None:
        return False
    if pin.instance_id not in eligible_instance_ids:
        return False
    return pin.epoch is None or epoch is None or pin.epoch == epoch


@runtime_checkable
class SessionAffinityStore(Protocol):
    """Storage contract implemented by the in-process and shared-memory tables."""

    def __len__(self) -> int:
        """Return the number of stored pins."""
        ...

    def get(self, session_id: str, role: str) -> SessionPin | None:
        """Return a pin and refresh its LRU recency."""
        ...

    def peek(self, session_id: str, role: str) -> SessionPin | None:
        """Return a pin without refreshing its LRU recency."""
        ...

    def record(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        epoch: int | None = None,
        endpoint_id: int | None = None,
    ) -> None:
        """Store a pin, preserving retention on a same-key rebind."""
        ...

    def drop(self, session_id: str, role: str) -> None:
        """Forget one role pin; no-op when absent."""
        ...

    def drop_all_roles(self, session_id: str) -> int:
        """Forget every role pin for a session and return the removal count."""
        ...

    def placement_snapshot(self, role: str) -> tuple[dict[int, int], int]:
        """Return a consistent pin-count snapshot and its revision."""
        ...

    def record_if_revision(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        epoch: int | None = None,
        endpoint_id: int | None = None,
        expected_revision: int = 0,
    ) -> bool:
        """Record only when the role revision still matches the snapshot."""
        ...

    def record_if_revision_or_reuse(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        epoch: int | None = None,
        endpoint_id: int | None = None,
        expected_revision: int = 0,
        eligible_instance_ids: Iterable[int] | None = None,
    ) -> tuple[bool, SessionPin | None]:
        """Reuse a compatible pin, otherwise commit under the expected revision."""
        ...

    def record_if_matches(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        expected: SessionPin,
        epoch: int | None = None,
        endpoint_id: int | None = None,
    ) -> bool:
        """Record only when the current pin equals ``expected``."""
        ...

    def drop_if_matches(self, session_id: str, role: str, expected: SessionPin) -> bool:
        """Drop the pin only when it still equals ``expected``."""
        ...

    def record_balanced(
        self,
        session_id: str,
        candidate_instance_ids: Iterable[int],
        role: str,
        epoch: int | None,
        load_fn: Callable[[], Mapping[int, float]],
        placement_seq: int,
        endpoint_id: int | None = None,
    ) -> int | None:
        """Select and commit one balanced fresh pin atomically."""
        ...

    def count_pins_by_instance(self, role: str) -> dict[int, int]:
        """Count pinned sessions per instance for one role pool."""
        ...

    def peek_last_used(self, session_id: str, role: str) -> float | None:
        """Return the monotonic last-used stamp without refreshing recency."""
        ...

    def peek_renewal(self, session_id: str, role: str) -> float | None:
        """Return the wall-clock record timestamp without mutating the pin."""
        ...

    def declare_retention(self, session_id: str, role: str, expires_at: float) -> None:
        """Max-merge a wall-clock retention expiry onto an existing pin."""
        ...

    def peek_retention_expires(self, session_id: str, role: str) -> float:
        """Return the retention expiry, or ``0.0`` when absent."""
        ...

    def close(self) -> None:
        """Release store resources; safe to call more than once."""
        ...
