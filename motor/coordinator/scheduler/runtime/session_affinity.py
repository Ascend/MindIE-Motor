# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Session-to-instance affinity table for endpoint stickiness.

Motor's KV-cache affinity is content-prefix driven; when the prefix hash
misses, or a spreading policy (load_balance) scatters a session's requests
across instances, the engine-side prefix cache stops hitting and prefill is
recomputed. The session affinity table adds endpoint stickiness on top: once
a request of a session has been scheduled onto an instance, later requests
carrying the same session_id are pinned back onto that instance so the KV
cache there is reused.

Phase 2 semantics:

- Role scoping: entries are keyed by ``(role, session_id)``. P/D separation
  schedules the same session against two disjoint instance pools, so a
  prefill pin must never leak into the decode pool (and vice versa).
- Epoch awareness: each entry stores the request's ``session.epoch``. When a
  later request bumps the epoch (context rewrite/compaction) the stored pin
  is invalidated — the old prefix cache is stale — and the request falls back
  to normal policy selection.
- Parent propagation: when a session has no own pin, its parent's pin (same
  role) is reused so parent/child contexts share one instance's prefix cache.

The table is in-process state (like ``_endpoint_rr_counters``) and is only
created when ``MOTOR_SESSION_AFFINITY=1`` — off by default, so baseline
scheduling is untouched. A pinned instance that has left the pool or is
circuit-broken is dropped and the request falls back to the normal policy:
affinity must never fail a request.
"""

import os
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple

from motor.common.logger import get_logger
from motor.coordinator.scheduler.affinity.store import (
    _DEFAULT_MAX_ENTRIES,
    SessionAffinityStore,
    SessionPin,
    _pin_reusable,
)
from motor.coordinator.scheduler.policy.affinity import (
    PLACEMENT_BALANCED,
    PLACEMENT_POLICY,
    select_balanced_instance,
)

logger = get_logger(__name__)

AFFINITY_ENV_FLAG = "MOTOR_SESSION_AFFINITY"
AFFINITY_MAX_ENV = "MOTOR_SESSION_AFFINITY_MAX"
AFFINITY_SHARED_ENV_FLAG = "MOTOR_SESSION_AFFINITY_SHARED"
AFFINITY_SHM_KEY_ENV = "MOTOR_SESSION_AFFINITY_SHM_KEY"
AFFINITY_PLACEMENT_ENV = "MOTOR_SESSION_AFFINITY_PLACEMENT"
AFFINITY_ROUTE_ENV = "MOTOR_SESSION_AFFINITY_ROUTE"


class SessionAffinityTable:
    """In-process SessionAffinityStore backed by a bounded LRU mapping."""

    def __init__(self, max_entries: int = _DEFAULT_MAX_ENTRIES) -> None:
        self._max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[tuple[str, str], SessionPin] = OrderedDict()
        self._last_used: dict[tuple[str, str], float] = {}
        self._renewed_at: dict[tuple[str, str], float] = {}
        self._retention_expires: dict[tuple[str, str], float] = {}
        self._revisions: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def close(self) -> None:
        """Release resources; the in-process table owns none."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    @staticmethod
    def _key(session_id: str, role: str) -> tuple[str, str]:
        return (str(role), session_id)

    def _forget_key(self, key: tuple[str, str]) -> SessionPin | None:
        pin = self._entries.pop(key, None)
        if pin is not None:
            self._last_used.pop(key, None)
            self._renewed_at.pop(key, None)
            self._retention_expires.pop(key, None)
        return pin

    def _eviction_key(self, now_wall: float) -> tuple[str, str] | None:
        oldest_key: tuple[str, str] | None = None
        for key in self._entries:
            if oldest_key is None:
                oldest_key = key
            if self._retention_expires.get(key, 0.0) <= now_wall:
                return key
        return oldest_key

    def get(self, session_id: str, role: str) -> SessionPin | None:
        """Return the pinned entry, refreshing recency on hit; None when absent."""
        if not isinstance(session_id, str) or not session_id:
            return None
        key = self._key(session_id, role)
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
            self._last_used[key] = time.monotonic()
        return entry

    def peek(self, session_id: str, role: str) -> SessionPin | None:
        """Return a pin without refreshing its LRU recency."""
        if not isinstance(session_id, str) or not session_id:
            return None
        return self._entries.get(self._key(session_id, role))

    def placement_snapshot(self, role: str) -> tuple[dict[int, int], int]:
        """Return pin counts and a revision for optimistic placement."""
        return self.count_pins_by_instance(role), self._revisions.get(str(role), 0)

    def record_if_revision(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        epoch: int | None = None,
        endpoint_id: int | None = None,
        expected_revision: int = 0,
    ) -> bool:
        """Record only when no count-affecting mutation happened since the snapshot."""
        if not isinstance(session_id, str) or not session_id:
            return False
        if expected_revision != self._revisions.get(str(role), 0):
            return False
        self.record(session_id, instance_id, role, epoch=epoch, endpoint_id=endpoint_id)
        return True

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
        """Reuse a compatible existing pin, otherwise commit under the expected revision."""
        if not isinstance(session_id, str) or not session_id:
            return False, None
        existing = self._entries.get(self._key(session_id, role))
        if _pin_reusable(existing, epoch, eligible_instance_ids):
            return False, existing
        if expected_revision != self._revisions.get(str(role), 0):
            return False, None
        self.record(session_id, instance_id, role, epoch=epoch, endpoint_id=endpoint_id)
        return True, None

    def record(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        epoch: int | None = None,
        endpoint_id: int | None = None,
    ) -> None:
        """Pin session_id to instance_id for role, evicting the least-recently-used entry when full."""
        if not isinstance(session_id, str) or not session_id:
            return
        normalized_epoch = int(epoch) if epoch is not None else None
        key = self._key(session_id, role)
        old = self._entries.get(key)
        new_pin = SessionPin(
            int(instance_id),
            normalized_epoch,
            None if endpoint_id is None else int(endpoint_id),
        )
        evicted: list[tuple[tuple[str, str], SessionPin]] = []
        if old is None and len(self._entries) >= self._max_entries:
            eviction_key = self._eviction_key(time.time())
            if eviction_key is not None:
                evicted_pin = self._forget_key(eviction_key)
                if evicted_pin is not None:
                    evicted.append((eviction_key, evicted_pin))
        retention = self._retention_expires.get(key, 0.0) if old is not None else 0.0
        self._entries[key] = new_pin
        self._entries.move_to_end(key)
        self._last_used[key] = time.monotonic()
        self._renewed_at[key] = time.time()
        self._retention_expires[key] = retention

        changed_roles: set[str] = set()
        if old is not None:
            if old.instance_id != new_pin.instance_id:
                changed_roles.add(key[0])
        else:
            changed_roles.add(key[0])
            for evicted_key, evicted_pin in evicted:
                if evicted_key[0] == key[0] and evicted_pin.instance_id == new_pin.instance_id:
                    changed_roles.discard(key[0])
                else:
                    changed_roles.add(evicted_key[0])
        for changed_role in changed_roles:
            self._revisions[changed_role] = self._revisions.get(changed_role, 0) + 1

    def drop(self, session_id: str, role: str) -> None:
        """Forget the pin for (role, session_id); no-op when absent."""
        if not isinstance(session_id, str) or not session_id:
            return
        key = self._key(session_id, role)
        removed = self._forget_key(key)
        if removed is not None:
            self._revisions[key[0]] = self._revisions.get(key[0], 0) + 1

    def drop_if_matches(self, session_id: str, role: str, expected: SessionPin) -> bool:
        """Drop a pin only when it is still the snapshot the policy observed."""
        if not isinstance(session_id, str) or not session_id:
            return False
        key = self._key(session_id, role)
        if self._entries.get(key) != expected:
            return False
        self._forget_key(key)
        self._revisions[key[0]] = self._revisions.get(key[0], 0) + 1
        return True

    def record_if_matches(
        self,
        session_id: str,
        instance_id: int,
        role: str,
        expected: SessionPin,
        epoch: int | None = None,
        endpoint_id: int | None = None,
    ) -> bool:
        """Record a new location only when the pin is still the observed snapshot."""
        if not isinstance(session_id, str) or not session_id:
            return False
        key = self._key(session_id, role)
        if self._entries.get(key) != expected:
            return False
        self.record(session_id, instance_id, role, epoch=epoch, endpoint_id=endpoint_id)
        return True

    def count_pins_by_instance(self, role: str) -> dict[int, int]:
        """Count pinned sessions per instance for one role pool.

        The balanced placement uses this as the stickiness "committed load":
        pins outlive their requests' in-flight tokens, so a session count is
        the only signal that sees how many future calls each engine is
        already promised to serve.
        """
        counts: dict[int, int] = {}
        for (entry_role, _session_id), pin in self._entries.items():
            if entry_role == role:
                counts[pin.instance_id] = counts.get(pin.instance_id, 0) + 1
        return counts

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
        """Select-and-commit one balanced fresh pin.

        Implements the same contract as the shared-memory table, whose variant
        performs count-read, selection and commit under one file lock (review
        194528732); in-process there is no cross-process race, so this simply
        selects then records.

        A missing/blank session id has nothing to pin (e.g. a request carrying
        only a parent id whose parent pin is absent): return None so the caller
        falls back to the normal policy instead of committing the request to an
        instance that was never written to the table (PR #1196 review).
        """
        if not isinstance(session_id, str) or not session_id:
            return None
        ids = sorted({int(iid) for iid in candidate_instance_ids})
        if not ids:
            return None
        counts = self.count_pins_by_instance(role)
        active_tokens = load_fn()
        loads = {int(iid): float(active_tokens.get(int(iid), 0.0)) for iid in ids}
        chosen = select_balanced_instance(ids, counts, loads, placement_seq)
        if chosen is None:
            return None
        self.record(session_id, chosen, role, epoch=epoch, endpoint_id=endpoint_id)
        return chosen

    def drop_all_roles(self, session_id: str) -> int:
        """Forget every role pin for session_id (out-of-band finalize, Phase 4).

        Returns the number of entries removed so the caller can log the
        release; no-op (0) when the session has no pin in any role pool.
        """
        if not isinstance(session_id, str) or not session_id:
            return 0
        dropped_keys = [key for key in self._entries if key[1] == session_id]
        for key in dropped_keys:
            self._forget_key(key)
        for dropped_role in {key[0] for key in dropped_keys}:
            self._revisions[dropped_role] = self._revisions.get(dropped_role, 0) + 1
        return len(dropped_keys)

    def peek_last_used(self, session_id: str, role: str) -> float | None:
        """Return the monotonic last-used stamp without refreshing recency."""
        if not isinstance(session_id, str) or not session_id:
            return None
        key = self._key(session_id, role)
        if key not in self._entries:
            return None
        return self._last_used.get(key)

    def peek_renewal(self, session_id: str, role: str) -> float | None:
        """Return the wall-clock record timestamp without mutating the pin."""
        if not isinstance(session_id, str) or not session_id:
            return None
        key = self._key(session_id, role)
        if key not in self._entries:
            return None
        return self._renewed_at.get(key)

    def declare_retention(self, session_id: str, role: str, expires_at: float) -> None:
        """Max-merge a wall-clock retention expiry onto an existing pin."""
        if not isinstance(session_id, str) or not session_id:
            return
        key = self._key(session_id, role)
        if key not in self._entries:
            return
        self._retention_expires[key] = max(self._retention_expires.get(key, 0.0), float(expires_at))

    def peek_retention_expires(self, session_id: str, role: str) -> float:
        """Return the retention expiry, or ``0.0`` when absent."""
        if not isinstance(session_id, str) or not session_id:
            return 0.0
        key = self._key(session_id, role)
        if key not in self._entries:
            return 0.0
        return float(self._retention_expires.get(key, 0.0))


# Outcome of a pin resolution:
#   hit    — the session's own pin was applied
#   parent — the parent session's pin was propagated
#   fresh  — no usable pin existed; the normal policy decides (pin recorded after allocation)
#   stale  — the own pin pointed at an instance that left the pool / is circuit-broken
#   epoch  — the own pin was invalidated by a session.epoch bump
#   none   — affinity disabled or the request carries no session identity
_AFFINITY_OUTCOME_HIT = "hit"
_AFFINITY_OUTCOME_PARENT = "parent"
_AFFINITY_OUTCOME_FRESH = "fresh"
_AFFINITY_OUTCOME_STALE = "stale"
_AFFINITY_OUTCOME_EPOCH = "epoch"
_AFFINITY_OUTCOME_NONE = "none"

# Outcomes that create a new pin and therefore re-run the placement decision.
NEW_PIN_OUTCOMES = frozenset(
    {
        _AFFINITY_OUTCOME_FRESH,
        _AFFINITY_OUTCOME_STALE,
        _AFFINITY_OUTCOME_EPOCH,
    }
)


class AffinityDecision(NamedTuple):
    """Result of :func:`resolve_session_pin`."""

    instance_id: int | None
    outcome: str
    endpoint_id: int | None = None


def resolve_session_pin(
    table: SessionAffinityStore | None,
    session_id: str | None,
    parent_session_id: str | None,
    epoch: int | None,
    role: str,
    eligible_instance_ids: set[int] | frozenset[int] | None,
) -> AffinityDecision:
    """Resolve the instance pin for one request (pure, side effects only on ``table``).

    Resolution order: own-session pin (epoch-checked) → parent-session pin.
    A dropped own pin does not block parent propagation — a context rewrite on
    the child does not sever the shared-prefix link to its parent. Pins are
    only applied when the target is in ``eligible_instance_ids`` (in the role's
    pool and not circuit-broken).
    """
    if table is None or (not session_id and not parent_session_id):
        return AffinityDecision(None, _AFFINITY_OUTCOME_NONE)
    eligible = eligible_instance_ids or set()

    own_dropped: str | None = None
    if session_id:
        entry = table.get(session_id, role)
        if entry is not None:
            if entry.epoch is not None and epoch is not None and entry.epoch != epoch:
                table.drop(session_id, role)
                own_dropped = _AFFINITY_OUTCOME_EPOCH
            elif entry.instance_id in eligible:
                return AffinityDecision(entry.instance_id, _AFFINITY_OUTCOME_HIT, entry.endpoint_id)
            else:
                table.drop(session_id, role)
                own_dropped = _AFFINITY_OUTCOME_STALE

    if parent_session_id:
        entry = table.get(parent_session_id, role)
        if entry is not None and entry.instance_id in eligible:
            return AffinityDecision(entry.instance_id, _AFFINITY_OUTCOME_PARENT, entry.endpoint_id)

    if own_dropped is not None:
        return AffinityDecision(None, own_dropped)
    return AffinityDecision(None, _AFFINITY_OUTCOME_FRESH)


def session_affinity_route_enabled() -> bool:
    """Return whether a recorded pin may override the routing policy.

    ``MOTOR_SESSION_AFFINITY_ROUTE=0`` keeps recording pins as a location
    ledger (which engine holds a session's KV) but never routes by them, so a
    KVC-only pin cannot skew placement. Unset or any other value stays on the
    historical affinity-routing behavior.
    """
    raw = os.getenv(AFFINITY_ROUTE_ENV, "").strip().lower()
    return raw not in ("0", "false", "off", "no", "disabled")


def session_affinity_placement_mode() -> str:
    """Return the placement mode for new-pin decisions (env-read, cheap per call).

    Unset or ``policy`` keeps the historical behavior (normal policy decides);
    ``balanced`` enables least-sticky-loaded placement. An unknown value falls
    back to ``policy`` with a warning so a typo can never break scheduling.
    """
    raw = os.getenv(AFFINITY_PLACEMENT_ENV, "").strip().lower()
    if raw in ("", PLACEMENT_POLICY):
        return PLACEMENT_POLICY
    if raw == PLACEMENT_BALANCED:
        return PLACEMENT_BALANCED
    logger.warning("Invalid %s=%r; using default %r", AFFINITY_PLACEMENT_ENV, raw, PLACEMENT_POLICY)
    return PLACEMENT_POLICY


def create_session_affinity_from_env() -> SessionAffinityStore | None:
    """Build the affinity table when MOTOR_SESSION_AFFINITY=1; otherwise None.

    MOTOR_SESSION_AFFINITY_MAX optionally bounds the table (default
    65536); an unparseable value falls back to the default.
    """
    if os.getenv(AFFINITY_ENV_FLAG, "").strip() != "1":
        return None
    raw_max = os.getenv(AFFINITY_MAX_ENV, "").strip()
    try:
        max_entries = int(raw_max) if raw_max else _DEFAULT_MAX_ENTRIES
    except ValueError:
        logger.warning("Invalid %s=%r; using default %s", AFFINITY_MAX_ENV, raw_max, _DEFAULT_MAX_ENTRIES)
        max_entries = _DEFAULT_MAX_ENTRIES
    if os.getenv(AFFINITY_SHARED_ENV_FLAG, "").strip() == "1":
        # Cross-process variant: the coordinator dispatches requests across
        # multiple InferenceWorker processes (spawn context), so an in-process
        # table cannot provide session stickiness — the state must live in
        # shared memory keyed per coordinator.
        shm_key = os.getenv(AFFINITY_SHM_KEY_ENV, "").strip() or "default"
        try:
            from motor.coordinator.scheduler.runtime.session_affinity_shared import (
                SharedSessionAffinityTable,
            )

            logger.info("session affinity table enabled (shared shm) max_entries=%s shm_key=%s", max_entries, shm_key)
            return SharedSessionAffinityTable(max_entries, shm_key=shm_key)
        except (OSError, ImportError, ValueError) as exc:
            logger.warning("shared session affinity table unavailable (%s); falling back to in-process table", exc)
    logger.info("session affinity table enabled max_entries=%s", max_entries)
    return SessionAffinityTable(max_entries)
