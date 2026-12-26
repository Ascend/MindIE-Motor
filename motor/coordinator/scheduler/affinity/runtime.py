# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Motor-owned session-affinity state, validation and conditional commits."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from motor.common.logger import get_logger
from motor.coordinator.scheduler.affinity.api import (
    AffinitySnapshot,
    DisabledMigrationAdmissionGuard,
    MigrationAdmissionGuard,
    Pin,
    PinResolution,
    ResolveRequest,
    ResolveState,
)
from motor.coordinator.scheduler.affinity.store import (
    SessionAffinityStore,
    SessionPin,
    _pin_reusable,
)
from motor.coordinator.scheduler.policy.affinity import BuiltinAffinityPolicy
from motor.coordinator.scheduler.policy.api import (
    AffinityContext,
    InstanceLoad,
    InstancePinCount,
    MigrationDecision,
    PinSnapshot,
    PlacementDecision,
)
from motor.coordinator.scheduler.policy.rebalance import BuiltinRebalancePolicy

logger = get_logger(__name__)

NEW_PIN_OUTCOMES = frozenset({"fresh", "stale", "epoch"})


class _InvalidPolicyOutputError(ValueError):
    """Raised when an external policy decision violates the public contract."""


def _is_plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_endpoint_id(value: object) -> bool:
    return _is_plain_int(value) and value >= 0


def _to_pin(pin: SessionPin | None) -> PinSnapshot | None:
    if pin is None:
        return None
    return PinSnapshot(instance_id=pin.instance_id, endpoint_id=pin.endpoint_id, epoch=pin.epoch)


@dataclass(frozen=True, slots=True)
class AffinityPlacement:
    """Final placement selected by the runtime."""

    instance_id: int | None = None
    endpoint_id: int | None = None
    mode: str = "fallback"
    policy_name: str = "builtin"
    pin: Pin | None = None


class SessionAffinityRuntime:
    """Keep pin storage and safety checks in Motor while policies choose targets."""

    def __init__(
        self,
        store: SessionAffinityStore,
        *,
        migration_guard: MigrationAdmissionGuard | None = None,
        builtin_rebalance_policy: BuiltinRebalancePolicy | None = None,
        builtin_affinity_policy: BuiltinAffinityPolicy | None = None,
    ) -> None:
        if not isinstance(store, SessionAffinityStore):
            raise TypeError("store must implement SessionAffinityStore")
        if migration_guard is not None and not isinstance(migration_guard, MigrationAdmissionGuard):
            raise TypeError("migration_guard must implement MigrationAdmissionGuard")
        self._store = store
        self._migration_guard = migration_guard or DisabledMigrationAdmissionGuard()
        self._builtin_rebalance_policy = builtin_rebalance_policy
        self._builtin_affinity_policy = builtin_affinity_policy or BuiltinAffinityPolicy()

    @property
    def store(self) -> SessionAffinityStore:
        return self._store

    def metrics_text(self) -> str:
        """Return Motor-owned rebalance metrics; external policy metrics live in PolicyRunner."""
        return self._migration_guard.metrics_text()

    def _drop_if_matches(self, session_id: str, role: str, expected: SessionPin) -> bool:
        return self._store.drop_if_matches(session_id, role, expected)

    def drop_session_if_instance(
        self,
        session_id: str | None,
        role: str,
        instance_id: int,
        endpoint_id: int | None = None,
    ) -> bool:
        """Drop a failed pin and report whether affinity resolution should be skipped."""
        if not isinstance(session_id, str) or not session_id:
            return True
        pin = self._store.peek(session_id, role)
        if pin is None:
            return True

        def targets_failed_instance(candidate: SessionPin) -> bool:
            if candidate.instance_id != int(instance_id):
                return False
            return endpoint_id is None or candidate.endpoint_id in (None, int(endpoint_id))

        if not targets_failed_instance(pin):
            return False
        if self._drop_if_matches(session_id, role, pin):
            return True
        current = self._store.peek(session_id, role)
        return current is None or targets_failed_instance(current)

    def build_snapshot(
        self,
        role: str,
        session_id: str | None,
        parent_session_id: str | None,
        epoch: int | None,
        eligible_instance_ids: set[int] | frozenset[int],
        placement_eligible_instance_ids: set[int] | frozenset[int],
        instance_active_tokens: Mapping[int, float],
        request_active_tokens: float,
        route_enabled: bool,
        migration_allowed: bool,
        placement_seq: int,
        hard_pin: bool = False,
    ) -> AffinitySnapshot:
        """Build one policy context plus Motor-internal optimistic-placement metadata."""
        own = self._store.peek(session_id, role) if session_id else None
        parent = self._store.peek(parent_session_id, role) if parent_session_id else None
        counts, revision = self._store.placement_snapshot(role)
        context = AffinityContext(
            session_id=session_id,
            parent_session_id=parent_session_id,
            epoch=epoch,
            own_pin=_to_pin(own),
            parent_pin=_to_pin(parent),
            eligible_instance_ids=tuple(sorted(int(item) for item in eligible_instance_ids)),
            placement_eligible_instance_ids=tuple(sorted(int(item) for item in placement_eligible_instance_ids)),
            pin_counts=tuple(
                InstancePinCount(instance_id=int(instance_id), count=int(count))
                for instance_id, count in sorted(counts.items())
            ),
            instance_active_tokens=tuple(
                InstanceLoad(instance_id=int(instance_id), active_tokens=float(load))
                for instance_id, load in sorted(instance_active_tokens.items())
            ),
            request_active_tokens=float(request_active_tokens),
            route_enabled=bool(route_enabled),
            migration_allowed=bool(migration_allowed),
            hard_pin=bool(hard_pin),
        )
        return AffinitySnapshot(
            context=context,
            pin_snapshot_revision=int(revision),
            placement_seq=int(placement_seq),
        )

    def build_context(
        self,
        role: str,
        session_id: str | None,
        parent_session_id: str | None,
        epoch: int | None,
        eligible_instance_ids: set[int] | frozenset[int],
        placement_eligible_instance_ids: set[int] | frozenset[int],
        instance_active_tokens: Mapping[int, float],
        request_active_tokens: float,
        route_enabled: bool,
        migration_allowed: bool,
        placement_seq: int = 0,
        hard_pin: bool = False,
    ) -> AffinityContext:
        """Build only the serializable public portion of an affinity snapshot."""
        return self.build_snapshot(
            role,
            session_id,
            parent_session_id,
            epoch,
            eligible_instance_ids,
            placement_eligible_instance_ids,
            instance_active_tokens,
            request_active_tokens,
            route_enabled,
            migration_allowed,
            placement_seq,
            hard_pin,
        ).context

    def _resolve_builtin_state(
        self,
        session_id: str | None,
        parent_session_id: str | None,
        epoch: int | None,
        eligible: frozenset[int],
        placement_eligible: frozenset[int],
        parent_eligible: frozenset[int],
        migration_requested: bool,
        own: SessionPin | None,
        parent: SessionPin | None,
    ) -> PinResolution:
        if not session_id and not parent_session_id:
            return PinResolution(outcome="none")

        own_eligible = eligible if migration_requested else placement_eligible
        invalid_outcome: str | None = None
        if session_id and own is not None:
            if own.epoch is not None and epoch is not None and own.epoch != epoch:
                invalid_outcome = "epoch"
            elif own.instance_id in own_eligible:
                return PinResolution(
                    instance_id=own.instance_id,
                    endpoint_id=own.endpoint_id,
                    outcome="hit",
                    expected_own=_to_pin(own),
                )
            else:
                invalid_outcome = "stale"

        if parent_session_id and parent is not None and parent.instance_id in parent_eligible:
            return PinResolution(
                instance_id=parent.instance_id,
                endpoint_id=parent.endpoint_id,
                outcome="parent",
                drop_own=invalid_outcome is not None,
            )
        if invalid_outcome is not None:
            return PinResolution(outcome=invalid_outcome, drop_own=True)
        return PinResolution(outcome="fresh")

    @staticmethod
    def _validate_migration(
        decision: MigrationDecision,
        request: ResolveRequest,
        state: ResolveState,
    ) -> None:
        if not isinstance(decision, MigrationDecision):
            raise _InvalidPolicyOutputError("migration must return MigrationDecision")
        if not _is_plain_int(decision.instance_id) or decision.instance_id < 0:
            raise _InvalidPolicyOutputError("migration instance_id must be a non-negative non-bool integer")
        if not request.migration_allowed:
            raise _InvalidPolicyOutputError("migration decision requires migration_allowed=True")
        own = state.own
        if own is None:
            raise _InvalidPolicyOutputError("migration decision requires an existing own pin")
        if own.instance_id == decision.instance_id:
            raise _InvalidPolicyOutputError("migration decision must select a different instance")
        if own.instance_id not in request.eligible_instance_ids:
            raise _InvalidPolicyOutputError("migration decision requires an eligible own pin")
        if own.epoch is not None and request.epoch is not None and own.epoch != request.epoch:
            raise _InvalidPolicyOutputError("migration decision requires a matching own epoch")
        if decision.instance_id not in request.eligible_instance_ids:
            raise _InvalidPolicyOutputError(
                "migration decision selected an ineligible instance: %s" % decision.instance_id
            )
        if not math.isfinite(request.request_active_tokens) or request.request_active_tokens <= 0.0:
            raise _InvalidPolicyOutputError("migration decision requires positive request_active_tokens")
        if (
            isinstance(decision.migration_cost, bool)
            or not isinstance(decision.migration_cost, (int, float))
            or not math.isfinite(decision.migration_cost)
            or decision.migration_cost < request.request_active_tokens
        ):
            raise _InvalidPolicyOutputError("migration decision requires cost >= request_active_tokens")
        if (
            isinstance(decision.migration_benefit, bool)
            or not isinstance(decision.migration_benefit, (int, float))
            or not math.isfinite(decision.migration_benefit)
            or decision.migration_benefit <= 0.0
        ):
            raise _InvalidPolicyOutputError("migration decision requires finite positive migration_benefit")

    def _admit_migration(
        self,
        role: str,
        session_id: str,
        target_instance_id: int,
        cost: float,
        benefit: float,
    ) -> bool:
        try:
            admitted = self._migration_guard.admit_migration(
                role=role,
                session_id=session_id,
                cost=cost,
                target_instance_id=target_instance_id,
                benefit=benefit,
            )
        except Exception as exc:  # noqa: BLE001 - admission faults must keep the hard pin
            logger.warning(
                "session affinity rebalance admission failed; keeping own pin role=%s session_id=%s error=%s",
                role,
                session_id,
                exc,
                exc_info=True,
            )
            return False
        return admitted == "migrate"

    def _builtin_migration(
        self,
        role: str,
        session_id: str,
        own: SessionPin | None,
        eligible: frozenset[int],
        instance_active_tokens: Mapping[int, float],
        request_active_tokens: float,
        placement_seq: int,
    ) -> PinResolution | None:
        if self._builtin_rebalance_policy is None or own is None or not isinstance(session_id, str) or not session_id:
            return None
        score = self._builtin_rebalance_policy.evaluate(
            pinned_instance_id=own.instance_id,
            eligible_instance_ids=eligible,
            instance_active_tokens=instance_active_tokens,
            request_active_tokens=request_active_tokens,
            placement_seq=placement_seq,
        )
        if not score.should_migrate or score.target_instance_id is None:
            return None
        if not self._admit_migration(
            role,
            session_id,
            int(score.target_instance_id),
            float(score.cost),
            float(score.benefit),
        ):
            return None
        return PinResolution(
            instance_id=int(score.target_instance_id),
            outcome="migrate",
            migration_cost=float(score.cost),
            migration_benefit=float(score.benefit),
            expected_own=_to_pin(own),
        )

    def resolve(
        self,
        role: str,
        session_id: str | None,
        parent_session_id: str | None,
        epoch: int | None,
        eligible_instance_ids: set[int] | frozenset[int],
        instance_active_tokens: Mapping[int, float],
        load_gate_ratio: float,
        route_enabled: bool,
        request_active_tokens: float = 0.0,
        migration_allowed: bool = False,
        placement_seq: int = 0,
        parent_eligible_instance_ids: set[int] | frozenset[int] | None = None,
        gated_eligible_instance_ids: set[int] | frozenset[int] | None = None,
        external_migration: MigrationDecision | None = None,
        external_snapshot: AffinitySnapshot | None = None,
        on_external_rejection: Callable[[str], None] | None = None,
    ) -> PinResolution:
        """Derive pin state in Motor and admit any requested migration."""
        if not route_enabled:
            return PinResolution(outcome="none")
        eligible = frozenset(int(item) for item in eligible_instance_ids)
        placement_eligible = (
            eligible
            if gated_eligible_instance_ids is None
            else frozenset(int(item) for item in gated_eligible_instance_ids)
        )
        parent_eligible = (
            placement_eligible
            if parent_eligible_instance_ids is None
            else frozenset(int(item) for item in parent_eligible_instance_ids) & placement_eligible
        )
        migration_requested = bool(migration_allowed) and self._migration_guard.enabled_for(role)
        own = self._store.peek(session_id, role) if session_id else None
        parent = self._store.peek(parent_session_id, role) if parent_session_id else None
        state = ResolveState(own=_to_pin(own), parent=_to_pin(parent))

        if external_migration is not None:
            context = None if external_snapshot is None else external_snapshot.context
            context_matches = context is not None and (
                context.session_id == session_id
                and context.parent_session_id == parent_session_id
                and context.epoch == epoch
                and context.own_pin == state.own
            )
            if not context_matches:
                logger.warning(
                    "scheduling policy migration rejected role=%s session_id=%s error=pin snapshot changed",
                    role,
                    session_id,
                )
                if on_external_rejection is not None:
                    on_external_rejection("pin_snapshot_changed")
                external_migration = None

        decision = self._resolve_builtin_state(
            session_id=session_id,
            parent_session_id=parent_session_id,
            epoch=epoch,
            eligible=eligible,
            placement_eligible=placement_eligible,
            parent_eligible=parent_eligible,
            migration_requested=migration_requested,
            own=own,
            parent=parent,
        )
        if decision.outcome == "hit" and migration_requested and own is not None:
            migration_decision = external_migration
            if migration_decision is not None:
                request = ResolveRequest(
                    role=role,
                    session_id=session_id,
                    parent_session_id=parent_session_id,
                    epoch=epoch,
                    eligible_instance_ids=eligible,
                    instance_active_tokens=dict(instance_active_tokens),
                    load_gate_ratio=float(load_gate_ratio),
                    route_enabled=True,
                    request_active_tokens=float(request_active_tokens),
                    migration_allowed=migration_requested,
                )
                try:
                    self._validate_migration(migration_decision, request, state)
                except _InvalidPolicyOutputError as exc:
                    logger.warning(
                        "scheduling policy migration rejected role=%s session_id=%s error=%s; using builtin",
                        role,
                        session_id,
                        exc,
                    )
                    if on_external_rejection is not None:
                        on_external_rejection("invalid_migration_decision")
                    migration_decision = None
            if migration_decision is not None and self._admit_migration(
                role,
                session_id or "",
                int(migration_decision.instance_id),
                float(migration_decision.migration_cost),
                float(migration_decision.migration_benefit),
            ):
                decision = PinResolution(
                    instance_id=int(migration_decision.instance_id),
                    outcome="migrate",
                    migration_cost=float(migration_decision.migration_cost),
                    migration_benefit=float(migration_decision.migration_benefit),
                    expected_own=_to_pin(own),
                )
            elif migration_decision is None:
                builtin_migration = self._builtin_migration(
                    role,
                    session_id or "",
                    own,
                    eligible,
                    instance_active_tokens,
                    float(request_active_tokens),
                    int(placement_seq),
                )
                if builtin_migration is not None:
                    decision = builtin_migration

        if decision.outcome == "hit" and own is not None and session_id:
            self._store.get(session_id, role)
        if decision.outcome == "parent" and parent is not None and parent_session_id:
            self._store.get(parent_session_id, role)
        if decision.drop_own and own is not None and session_id:
            self._drop_if_matches(session_id, role, own)
        return decision

    @staticmethod
    def _validate_placement(decision: object, request_eligible: frozenset[int]) -> None:
        if not isinstance(decision, PlacementDecision):
            raise _InvalidPolicyOutputError("placement must return PlacementDecision")
        if not _is_plain_int(decision.instance_id) or decision.instance_id < 0:
            raise _InvalidPolicyOutputError("placement instance_id must be a non-negative non-bool integer")
        if decision.endpoint_id is not None and not _is_endpoint_id(decision.endpoint_id):
            raise _InvalidPolicyOutputError("placement endpoint_id must be a non-negative non-bool integer or None")
        if decision.instance_id not in request_eligible:
            raise _InvalidPolicyOutputError("placement selected an ineligible instance: %s" % decision.instance_id)

    def _commit_candidate(
        self,
        session_id: str,
        role: str,
        epoch: int | None,
        decision: PlacementDecision,
        expected_revision: int | None,
        eligible_instance_ids: frozenset[int],
    ) -> tuple[bool, SessionPin | None]:
        revision = int(expected_revision) if expected_revision is not None else self._store.placement_snapshot(role)[1]
        committed, existing = self._store.record_if_revision_or_reuse(
            session_id,
            decision.instance_id,
            role,
            epoch,
            endpoint_id=decision.endpoint_id,
            expected_revision=revision,
            eligible_instance_ids=eligible_instance_ids,
        )
        return bool(committed), existing

    @staticmethod
    def _reuse_placement(pin: SessionPin) -> AffinityPlacement:
        return AffinityPlacement(
            instance_id=pin.instance_id,
            endpoint_id=pin.endpoint_id,
            mode="candidate",
            policy_name="builtin",
            pin=_to_pin(pin),
        )

    def _builtin_placement(
        self,
        session_id: str,
        role: str,
        epoch: int | None,
        eligible: frozenset[int],
        load_fn: Callable[[], Mapping[int, float]],
        placement_seq: int,
    ) -> AffinityPlacement:
        chosen = self._store.record_balanced(
            session_id,
            eligible,
            role,
            epoch,
            load_fn,
            placement_seq,
        )
        if chosen is None:
            return AffinityPlacement(policy_name="builtin")
        return AffinityPlacement(
            instance_id=int(chosen),
            mode="balanced",
            policy_name="builtin",
            pin=PinSnapshot(
                instance_id=int(chosen),
                endpoint_id=None,
                epoch=None if epoch is None else int(epoch),
            ),
        )

    def place(
        self,
        role: str,
        session_id: str | None,
        parent_session_id: str | None,
        epoch: int | None,
        reason: str,
        eligible_instance_ids: set[int] | frozenset[int],
        load_fn: Callable[[], Mapping[int, float]],
        placement_seq: int,
        external_decision: PlacementDecision | None = None,
        expected_revision: int | None = None,
        external_policy_name: str = "external",
        on_external_rejection: Callable[[str], None] | None = None,
    ) -> AffinityPlacement:
        """Place a new pin, with revision-checked commit for a policy candidate."""
        del parent_session_id
        if not isinstance(session_id, str) or not session_id:
            return AffinityPlacement(policy_name="builtin")
        eligible = frozenset(int(item) for item in eligible_instance_ids)
        if not eligible:
            return AffinityPlacement(policy_name="builtin")

        existing = self._store.peek(session_id, role)
        if _pin_reusable(existing, epoch, eligible):
            return self._reuse_placement(existing)

        policy_decision = external_decision
        policy_name = external_policy_name
        if policy_decision is not None:
            try:
                self._validate_placement(policy_decision, eligible)
            except _InvalidPolicyOutputError as exc:
                logger.warning(
                    "scheduling policy placement rejected role=%s session_id=%s reason=%s error=%s; using builtin",
                    role,
                    session_id,
                    reason,
                    exc,
                )
                if on_external_rejection is not None:
                    on_external_rejection("invalid_placement_decision")
                policy_decision = None
                policy_name = "builtin"

        if policy_decision is not None:
            committed, existing = self._commit_candidate(
                session_id,
                role,
                epoch,
                policy_decision,
                expected_revision,
                eligible,
            )
            if existing is not None:
                return self._reuse_placement(existing)
            if committed:
                return AffinityPlacement(
                    instance_id=policy_decision.instance_id,
                    endpoint_id=policy_decision.endpoint_id,
                    mode="candidate",
                    policy_name=policy_name,
                    pin=PinSnapshot(
                        instance_id=policy_decision.instance_id,
                        endpoint_id=policy_decision.endpoint_id,
                        epoch=None if epoch is None else int(epoch),
                    ),
                )
            logger.info(
                "session affinity candidate revision changed role=%s session_id=%s policy=%s",
                role,
                session_id,
                policy_name,
            )

        if self._builtin_affinity_policy.uses_balanced_placement:
            return self._builtin_placement(
                session_id,
                role,
                epoch,
                eligible,
                load_fn,
                placement_seq,
            )
        return AffinityPlacement(policy_name="builtin")

    def record_after_allocation(
        self,
        session_id: str | None,
        instance_id: int,
        role: str,
        epoch: int | None = None,
        endpoint_id: int | None = None,
        expected_pin: Pin | None = None,
    ) -> None:
        """Record the actual CAS-committed instance/endpoint."""
        if not session_id:
            return
        if expected_pin is None:
            self._store.record(session_id, instance_id, role, epoch=epoch, endpoint_id=endpoint_id)
            return
        expected = SessionPin(
            instance_id=expected_pin.instance_id,
            epoch=expected_pin.epoch,
            endpoint_id=expected_pin.endpoint_id,
        )
        if not self._store.record_if_matches(
            session_id,
            instance_id,
            role,
            expected,
            epoch=epoch,
            endpoint_id=endpoint_id,
        ):
            logger.info(
                "session affinity pin changed before allocation completed; skipping stale record "
                "role=%s session_id=%s instance_id=%s",
                role,
                session_id,
                instance_id,
            )

    def drop_all_roles(self, session_id: str) -> int:
        return self._store.drop_all_roles(session_id)

    def drop_session(self, session_id: str, role: str) -> None:
        self._store.drop(session_id, role)

    def declare_retention(self, session_id: str, role: str, expires_at: float) -> None:
        self._store.declare_retention(session_id, role, expires_at)

    def get(self, session_id: str, role: str) -> SessionPin | None:
        return self._store.get(session_id, role)

    def count_pins_by_instance(self, role: str) -> dict[int, int]:
        return self._store.count_pins_by_instance(role)

    def rebalance_enabled_for(self, role: str) -> bool:
        """Return whether Motor has admitted rebalancing for this role."""
        return self._migration_guard.enabled_for(role)

    def close(self) -> None:
        """Release runtime-owned resources; safe to call more than once."""
        try:
            self._migration_guard.close()
        finally:
            self._store.close()


def create_session_affinity_runtime(
    store: SessionAffinityStore | None,
    *,
    migration_guard: MigrationAdmissionGuard | None = None,
    builtin_rebalance_policy: BuiltinRebalancePolicy | None = None,
    builtin_affinity_policy: BuiltinAffinityPolicy | None = None,
) -> SessionAffinityRuntime | None:
    """Build the Motor-owned affinity runtime; no separate plugin socket exists."""
    if store is None:
        return None
    return SessionAffinityRuntime(
        store,
        migration_guard=migration_guard,
        builtin_rebalance_policy=builtin_rebalance_policy,
        builtin_affinity_policy=builtin_affinity_policy,
    )
