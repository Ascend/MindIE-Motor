# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Motor-owned affinity resolution, rebalance admission and conditional placement."""

from pathlib import Path

import pytest

from motor.config.coordinator import SessionAffinityRebalanceConfig
from motor.coordinator.scheduler.affinity.api import AffinitySnapshot
from motor.coordinator.scheduler.affinity.runtime import (
    SessionAffinityRuntime,
    create_session_affinity_runtime,
)
from motor.coordinator.scheduler.affinity.store import SessionPin
from motor.coordinator.scheduler.policy.affinity import PLACEMENT_BALANCED, BuiltinAffinityPolicy
from motor.coordinator.scheduler.policy.api import MigrationDecision, PinSnapshot, PlacementDecision
from motor.coordinator.scheduler.policy.rebalance import BuiltinRebalancePolicy
from motor.coordinator.scheduler.runtime.pin_rebalance import RebalanceGuard, RebalanceGuardConfig
from motor.coordinator.scheduler.runtime.pin_rebalance_state import PinRebalanceState
from motor.coordinator.scheduler.runtime.session_affinity import SessionAffinityTable

ROLE = "union"


def _rebalance_config(*, load_weight=1.0, min_cost=0.0, skew_ratio=0.0):
    return SessionAffinityRebalanceConfig(
        enabled=True,
        roles=[ROLE],
        budget=1000.0,
        budget_window_s=10.0,
        cooldown_s=0.0,
        load_weight=load_weight,
        min_cost=min_cost,
        skew_ratio=skew_ratio,
        state_dir="/dev/shm",
    )


def _guard(tmp_path, config=None):
    validated = config or _rebalance_config()
    state = PinRebalanceState(path=str(tmp_path / "runtime-rebalance.bin"), cooldown_slots=64)
    guard_config = RebalanceGuardConfig(
        enabled=validated.enabled,
        roles=frozenset(validated.roles),
        cooldown_s=validated.cooldown_s,
        budget=validated.budget,
        budget_window_s=validated.budget_window_s,
    )
    return RebalanceGuard(guard_config, state=state), BuiltinRebalancePolicy(validated)


def test_builtin_resolve_own_parent_fresh_stale_and_epoch():
    table = SessionAffinityTable()
    runtime = SessionAffinityRuntime(table)
    try:
        assert runtime.resolve(ROLE, "s-1", None, None, {1}, {}, 0.0, True).outcome == "fresh"

        table.record("s-1", 1, ROLE, epoch=1, endpoint_id=7)
        hit = runtime.resolve(ROLE, "s-1", None, 1, {1, 2}, {}, 0.0, True)
        assert (hit.instance_id, hit.endpoint_id, hit.outcome) == (1, 7, "hit")

        table.record("parent", 2, ROLE, endpoint_id=8)
        parent = runtime.resolve(ROLE, None, "parent", None, {1, 2}, {}, 0.0, True)
        assert (parent.instance_id, parent.endpoint_id, parent.outcome) == (2, 8, "parent")

        stale = runtime.resolve(ROLE, "s-1", "parent", 1, {2}, {}, 0.0, True)
        assert (stale.instance_id, stale.outcome, stale.drop_own) == (2, "parent", True)
        assert table.peek("s-1", ROLE) is None

        table.record("s-epoch", 1, ROLE, epoch=1)
        epoch = runtime.resolve(ROLE, "s-epoch", None, 2, {1}, {}, 0.0, True)
        assert (epoch.outcome, epoch.drop_own) == ("epoch", True)
        assert table.peek("s-epoch", ROLE) is None
    finally:
        runtime.close()


def test_route_disabled_returns_none_without_dropping_pin():
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE)
    runtime = SessionAffinityRuntime(table)
    try:
        decision = runtime.resolve(ROLE, "s-1", None, None, {1}, {}, 0.0, False)
        assert decision.outcome == "none"
        assert table.peek("s-1", ROLE) is not None
    finally:
        runtime.close()


def test_external_migration_is_validated_and_admitted_by_motor_guard(tmp_path):
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    guard, policy = _guard(tmp_path)
    runtime = SessionAffinityRuntime(
        table,
        migration_guard=guard,
        builtin_rebalance_policy=policy,
    )
    try:
        snapshot = runtime.build_snapshot(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1, 2},
            {1: 1000.0, 2: 100.0},
            100.0,
            True,
            True,
            0,
        )
        decision = runtime.resolve(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1: 1000.0, 2: 100.0},
            0.0,
            True,
            request_active_tokens=100.0,
            migration_allowed=True,
            external_migration=MigrationDecision(
                instance_id=2,
                migration_cost=100.0,
                migration_benefit=800.0,
            ),
            external_snapshot=snapshot,
        )
        assert (decision.instance_id, decision.outcome) == (2, "migrate")
        assert decision.expected_own == PinSnapshot(1, 7, None)
        assert 'motor_session_affinity_rebalance_total{role="union",result="migrate"} 1' in runtime.metrics_text()
    finally:
        runtime.close()


def test_invalid_external_migration_falls_back_to_motor_hit(tmp_path):
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    guard, policy = _guard(tmp_path)
    runtime = SessionAffinityRuntime(
        table,
        migration_guard=guard,
        builtin_rebalance_policy=policy,
    )
    try:
        snapshot = runtime.build_snapshot(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1, 2},
            {1: 1000.0, 2: 900.0},
            100.0,
            True,
            True,
            0,
        )
        rejected = []
        decision = runtime.resolve(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1: 1000.0, 2: 900.0},
            0.0,
            True,
            request_active_tokens=100.0,
            migration_allowed=True,
            external_migration=MigrationDecision(
                instance_id=2,
                migration_cost=50.0,
                migration_benefit=500.0,
            ),
            external_snapshot=snapshot,
            on_external_rejection=rejected.append,
        )
        assert (decision.instance_id, decision.endpoint_id, decision.outcome) == (1, 7, "hit")
        assert rejected == ["invalid_migration_decision"]
    finally:
        runtime.close()


def test_external_migration_is_rejected_when_guard_is_disabled(tmp_path):
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    guard, policy = _guard(
        tmp_path,
        SessionAffinityRebalanceConfig(enabled=False, roles=[ROLE]),
    )
    runtime = SessionAffinityRuntime(
        table,
        migration_guard=guard,
        builtin_rebalance_policy=policy,
    )
    try:
        snapshot = runtime.build_snapshot(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1, 2},
            {1: 1000.0, 2: 100.0},
            100.0,
            True,
            True,
            0,
        )
        decision = runtime.resolve(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1: 1000.0, 2: 100.0},
            0.0,
            True,
            request_active_tokens=100.0,
            migration_allowed=True,
            external_migration=MigrationDecision(
                instance_id=2,
                migration_cost=100.0,
                migration_benefit=800.0,
            ),
            external_snapshot=snapshot,
        )
        assert (decision.instance_id, decision.endpoint_id, decision.outcome) == (1, 7, "hit")
    finally:
        runtime.close()


def test_external_migration_is_rejected_when_own_pin_changed_after_snapshot(tmp_path):
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    guard, policy = _guard(tmp_path)
    runtime = SessionAffinityRuntime(
        table,
        migration_guard=guard,
        builtin_rebalance_policy=policy,
    )
    try:
        snapshot = runtime.build_snapshot(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2, 3},
            {1, 2, 3},
            {1: 100.0, 2: 100.0, 3: 100.0},
            100.0,
            True,
            True,
            0,
        )
        table.record("s-1", 3, ROLE, endpoint_id=8)
        rejected = []
        decision = runtime.resolve(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2, 3},
            {1: 100.0, 2: 100.0, 3: 100.0},
            0.0,
            True,
            request_active_tokens=100.0,
            migration_allowed=True,
            external_migration=MigrationDecision(
                instance_id=2,
                migration_cost=100.0,
                migration_benefit=500.0,
            ),
            external_snapshot=snapshot,
            on_external_rejection=rejected.append,
        )
        assert (decision.instance_id, decision.endpoint_id, decision.outcome) == (3, 8, "hit")
        assert rejected == ["pin_snapshot_changed"]
        assert 'result="migrate"' not in runtime.metrics_text()
    finally:
        runtime.close()


def test_builtin_migration_uses_unfiltered_pool_and_keeps_new_placement_gated(tmp_path):
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    guard, policy = _guard(tmp_path)
    runtime = SessionAffinityRuntime(
        table,
        migration_guard=guard,
        builtin_rebalance_policy=policy,
    )
    try:
        migrated = runtime.resolve(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1: 900.0, 2: 100.0},
            0.5,
            True,
            request_active_tokens=100.0,
            migration_allowed=True,
            placement_seq=0,
            gated_eligible_instance_ids={2},
        )
        assert (migrated.instance_id, migrated.outcome) == (2, "migrate")
        assert migrated.migration_cost == pytest.approx(100.0)
        assert migrated.migration_benefit == pytest.approx(700.0)
        assert migrated.expected_own == PinSnapshot(1, 7, None)
    finally:
        runtime.close()


def test_builtin_load_gate_drops_own_pin_when_migration_is_not_allowed(tmp_path):
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    guard, policy = _guard(tmp_path)
    runtime = SessionAffinityRuntime(
        table,
        migration_guard=guard,
        builtin_rebalance_policy=policy,
    )
    try:
        decision = runtime.resolve(
            ROLE,
            "s-1",
            None,
            None,
            {1, 2},
            {1: 900.0, 2: 100.0},
            0.5,
            True,
            request_active_tokens=100.0,
            migration_allowed=False,
            gated_eligible_instance_ids={2},
        )
        assert (decision.outcome, decision.drop_own) == ("stale", True)
        assert table.peek("s-1", ROLE) is None
    finally:
        runtime.close()


def test_placement_candidate_commits_under_revision_and_returns_internal_pin():
    table = SessionAffinityTable()
    runtime = SessionAffinityRuntime(table)
    try:
        placement = runtime.place(
            ROLE,
            "s-1",
            None,
            2,
            "fresh",
            {1, 2},
            dict,
            0,
            external_decision=PlacementDecision(instance_id=2, endpoint_id=9),
            expected_revision=0,
            external_policy_name="boost",
        )
        assert (placement.instance_id, placement.endpoint_id, placement.mode) == (2, 9, "candidate")
        assert placement.policy_name == "boost"
        assert placement.pin == PinSnapshot(2, 9, 2)
        assert table.peek("s-1", ROLE) == SessionPin(2, 2, 9)
    finally:
        runtime.close()


def test_stale_external_placement_is_not_committed_and_falls_back():
    table = SessionAffinityTable()
    runtime = SessionAffinityRuntime(table)
    try:
        _counts, revision = table.placement_snapshot(ROLE)
        table.record("other", 1, ROLE)
        placement = runtime.place(
            ROLE,
            "s-1",
            None,
            None,
            "fresh",
            {1, 2},
            lambda: {1: 0.0, 2: 0.0},
            0,
            external_decision=PlacementDecision(instance_id=2),
            expected_revision=revision,
            external_policy_name="boost",
        )
        assert placement.instance_id is None
        assert placement.policy_name == "builtin"
        assert table.peek("s-1", ROLE) is None
    finally:
        runtime.close()


def test_builtin_balanced_placement_spreads_and_records_pin():
    table = SessionAffinityTable()
    runtime = SessionAffinityRuntime(
        table,
        builtin_affinity_policy=BuiltinAffinityPolicy(PLACEMENT_BALANCED),
    )
    try:
        first = runtime.place(ROLE, "s-1", None, 1, "fresh", {1, 2}, lambda: {1: 10.0, 2: 20.0}, 0)
        second = runtime.place(ROLE, "s-2", None, 1, "fresh", {1, 2}, lambda: {1: 10.0, 2: 20.0}, 0)
        assert first.mode == second.mode == "balanced"
        assert first.instance_id == 1
        assert second.instance_id == 2
        assert table.peek("s-1", ROLE).instance_id == 1
        assert table.peek("s-2", ROLE).instance_id == 2
    finally:
        runtime.close()


def test_store_must_implement_the_runtime_contract():
    class MinimalStore:
        def get(self, session_id, role):
            return None

    with pytest.raises(TypeError, match="SessionAffinityStore"):
        SessionAffinityRuntime(MinimalStore())


def test_affinity_layer_does_not_import_runtime_modules():
    affinity_dir = Path(__file__).resolve().parents[4] / "motor" / "coordinator" / "scheduler" / "affinity"
    for source_path in affinity_dir.glob("*.py"):
        assert "motor.coordinator.scheduler.runtime" not in source_path.read_text(encoding="utf-8")


def test_existing_reusable_pin_is_reused_without_recommitting():
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, epoch=3, endpoint_id=4)
    runtime = SessionAffinityRuntime(table)
    try:
        placement = runtime.place(
            ROLE,
            "s-1",
            None,
            3,
            "fresh",
            {1, 2},
            dict,
            0,
            external_decision=PlacementDecision(instance_id=2),
            expected_revision=0,
        )
        assert (placement.instance_id, placement.endpoint_id) == (1, 4)
        assert table.peek("s-1", ROLE) == SessionPin(1, 3, 4)
    finally:
        runtime.close()


def test_record_after_allocation_conditionally_updates_only_matching_pin():
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    runtime = SessionAffinityRuntime(table)
    try:
        runtime.record_after_allocation(
            "s-1",
            2,
            ROLE,
            endpoint_id=8,
            expected_pin=PinSnapshot(1, 7, None),
        )
        assert table.peek("s-1", ROLE) == SessionPin(2, None, 8)

        table.record("s-2", 1, ROLE, endpoint_id=7)
        runtime.record_after_allocation(
            "s-2",
            2,
            ROLE,
            endpoint_id=8,
            expected_pin=PinSnapshot(9, 7, None),
        )
        assert table.peek("s-2", ROLE) == SessionPin(1, None, 7)
    finally:
        runtime.close()


def test_build_snapshot_separates_public_context_from_internal_placement_state():
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, epoch=2, endpoint_id=7)
    table.record("s-2", 2, ROLE, epoch=2, endpoint_id=8)
    runtime = SessionAffinityRuntime(table)
    try:
        _counts, revision = table.placement_snapshot(ROLE)
        snapshot = runtime.build_snapshot(
            ROLE,
            "s-1",
            "s-2",
            2,
            {1, 2},
            {2},
            {1: 500.0, 2: 100.0},
            125.0,
            True,
            True,
            4,
        )
        assert isinstance(snapshot, AffinitySnapshot)
        assert snapshot.pin_snapshot_revision == revision
        assert snapshot.placement_seq == 4
        context = snapshot.context
        assert context.own_pin == PinSnapshot(1, 7, 2)
        assert context.parent_pin == PinSnapshot(2, 8, 2)
        assert context.eligible_instance_ids == (1, 2)
        assert context.placement_eligible_instance_ids == (2,)
        assert [(item.instance_id, item.count) for item in context.pin_counts] == [(1, 1), (2, 1)]
        assert [(item.instance_id, item.active_tokens) for item in context.instance_active_tokens] == [
            (1, 500.0),
            (2, 100.0),
        ]
        assert context.request_active_tokens == 125.0
        assert context.migration_allowed is True
        assert not hasattr(context, "pin_snapshot_revision")
        assert not hasattr(context, "placement_seq")
    finally:
        runtime.close()


def test_runtime_factory_and_drop_failed_instance_pin():
    assert create_session_affinity_runtime(None) is None
    table = SessionAffinityTable()
    table.record("s-1", 1, ROLE, endpoint_id=7)
    runtime = create_session_affinity_runtime(table)
    try:
        assert runtime is not None
        assert runtime.drop_session_if_instance("s-1", ROLE, 2) is False
        assert table.peek("s-1", ROLE) is not None
        assert runtime.drop_session_if_instance("s-1", ROLE, 1, 7) is True
        assert table.peek("s-1", ROLE) is None
    finally:
        runtime.close()
        runtime.close()
