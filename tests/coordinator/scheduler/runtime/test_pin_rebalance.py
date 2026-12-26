# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for rebalance configuration, admission state and migration scoring."""

import json
import multiprocessing
import os
import struct

import pytest

from motor.config.coordinator import (
    CoordinatorConfig,
    SchedulerConfig,
    SessionAffinityRebalanceConfig,
    normalize_session_affinity_rebalance_config,
)
from motor.coordinator.scheduler.policy.affinity import (
    PLACEMENT_BALANCED,
    PLACEMENT_POLICY,
    BuiltinAffinityPolicy,
)
from motor.coordinator.scheduler.policy.rebalance import (
    BuiltinRebalancePolicy,
    MigrationScore,
    score_migration,
    select_migration_target,
)
from motor.coordinator.scheduler.runtime.pin_rebalance import (
    RESULT_BUDGET,
    RESULT_COOLDOWN,
    RESULT_DEGRADED,
    RESULT_DISABLED,
    RESULT_MIGRATE,
    RebalanceDecision,
    RebalanceGuard,
    RebalanceGuardConfig,
    RebalanceMetrics,
    create_rebalance_guard_from_config,
)
from motor.coordinator.scheduler.runtime.pin_rebalance_state import (
    PinRebalanceState,
    create_pin_rebalance_state,
)


def _budget_worker(path, count, results):
    state = PinRebalanceState(path=path, cooldown_slots=64)
    admitted = 0
    try:
        for index in range(count):
            result = state.commit_migration(
                "worker-session-%d" % index,
                "union",
                0.0,
                1.0,
                20.0,
                3600.0,
                now=1000.0,
            )
            admitted += int(result == "migrate")
    finally:
        state.close()
    results.put(admitted)


def _guard_config(**overrides):
    base = {
        "enabled": True,
        "roles": frozenset({"union"}),
        "cooldown_s": 30.0,
        "budget": 1000.0,
        "budget_window_s": 10.0,
    }
    base.update(overrides)
    return RebalanceGuardConfig(**base)


def _make_guard(tmp_path, *, filename="rebalance-admission.bin", **overrides):
    state = PinRebalanceState(path=str(tmp_path / filename), cooldown_slots=64)
    return RebalanceGuard(_guard_config(**overrides), state=state)


def test_rebalance_config_defaults_to_disabled():
    config = CoordinatorConfig().scheduler_config.session_affinity_rebalance

    assert config.enabled is False
    assert config.roles == ["prefill", "union"]
    assert config.budget == 0.0
    assert config.state_dir == "/dev/shm"


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"enabled": True}, "budget must be greater than 0 when enabled"),
        ({"enabled": "true"}, "enabled must be a boolean"),
        ({"roles": []}, "roles must be a non-empty list"),
        ({"roles": ["prefill", "prefill"]}, "roles must not contain duplicates"),
        ({"roles": ["unknown"]}, "roles must contain only"),
        ({"cooldown_s": -5}, "cooldown_s cannot be negative"),
        ({"budget_window_s": 0}, "budget_window_s must be greater than 0"),
        ({"load_weight": float("nan")}, "load_weight must be a finite number"),
        ({"min_cost": True}, "min_cost must be a finite number"),
        ({"skew_ratio": -1}, "skew_ratio cannot be negative"),
        ({"state_dir": "relative"}, "state_dir must be a non-empty absolute path"),
    ],
)
def test_rebalance_config_rejects_invalid_values(overrides, message):
    with pytest.raises(ValueError, match=message):
        normalize_session_affinity_rebalance_config(overrides)


def test_scheduler_config_loads_rebalance_from_json(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "motor_coordinator_config": {
                    "scheduler_config": {
                        "session_affinity_rebalance": {
                            "enabled": True,
                            "roles": ["decode", "union"],
                            "budget": 1000,
                            "budget_window_s": 20,
                            "cooldown_s": 15,
                            "load_weight": 2.5,
                            "min_cost": 64,
                            "skew_ratio": 0.4,
                            "state_dir": str(tmp_path),
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    config = CoordinatorConfig.from_json(str(path)).scheduler_config.session_affinity_rebalance

    assert config.enabled is True
    assert config.roles == ["decode", "union"]
    assert config.budget == 1000
    assert config.budget_window_s == 20
    assert config.cooldown_s == 15
    assert config.load_weight == pytest.approx(2.5)
    assert config.min_cost == 64
    assert config.skew_ratio == pytest.approx(0.4)
    assert config.state_dir == str(tmp_path)


def test_scheduler_config_rejects_unknown_rebalance_key(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"scheduler_config": {"session_affinity_rebalance": {"unknown": 1}}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="unknown key"):
        CoordinatorConfig.from_json(str(path))


def test_scheduler_config_rejects_explicit_null_rebalance(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"scheduler_config": {"session_affinity_rebalance": None}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="session_affinity_rebalance must be an object"):
        CoordinatorConfig.from_json(str(path))


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (PLACEMENT_POLICY, False),
        (PLACEMENT_BALANCED, True),
    ],
)
def test_builtin_affinity_policy_exposes_balanced_mode(mode, expected):
    assert BuiltinAffinityPolicy(mode).uses_balanced_placement is expected


def test_scheduler_config_normalizes_programmatic_rebalance_dict(tmp_path):
    config = SchedulerConfig(
        session_affinity_rebalance={
            "enabled": True,
            "budget": 100,
            "state_dir": str(tmp_path),
        }
    ).session_affinity_rebalance

    assert isinstance(config, SessionAffinityRebalanceConfig)
    assert config.roles == ["prefill", "union"]


def test_budget_zero_fails_closed_and_budget_none_is_rejected_at_admission(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "zero-budget.bin"), cooldown_slots=64)
    try:
        zero_guard = RebalanceGuard(
            RebalanceGuardConfig(
                enabled=True,
                roles=frozenset({"union"}),
                cooldown_s=0.0,
                budget=0.0,
                budget_window_s=10.0,
            ),
            state=state,
        )
        assert zero_guard.enabled_for("union") is False
        assert (
            zero_guard.admit_migration(
                role="union",
                session_id="s-zero",
                cost=1.0,
                target_instance_id=2,
                benefit=2.0,
            )
            == "budget"
        )

        none_guard = RebalanceGuard(
            RebalanceGuardConfig(
                enabled=True,
                roles=frozenset({"union"}),
                cooldown_s=0.0,
                budget=None,
                budget_window_s=10.0,
            ),
            state=state,
        )
        assert none_guard.enabled_for("union") is False
        assert (
            none_guard.admit_migration(
                role="union",
                session_id="s-none",
                cost=1.0,
                target_instance_id=2,
                benefit=2.0,
            )
            == "budget"
        )
    finally:
        state.close()


def test_rebalance_config_accepts_zero_budget_when_disabled():
    config = normalize_session_affinity_rebalance_config({"enabled": False, "budget": 0})
    assert config.enabled is False
    assert config.budget == 0.0


def test_zero_cooldown_allows_repeated_same_session_migration(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "zero-cooldown.bin"), cooldown_slots=64)
    try:
        assert state.commit_migration("s-1", "union", 0.0, 10.0, 100.0, 10.0, now=1000.0) == "migrate"
        assert state.commit_migration("s-1", "union", 0.0, 10.0, 100.0, 10.0, now=1000.0) == "migrate"
    finally:
        state.close()


def test_window_size_change_resets_budget_across_restart(tmp_path):
    path = str(tmp_path / "window-restart.bin")
    first = PinRebalanceState(path=path, cooldown_slots=64)
    try:
        assert first.commit_migration("s-1", "union", 0.0, 100.0, 100.0, 10.0, now=1000.0) == "migrate"
    finally:
        first.close()

    enlarged = PinRebalanceState(path=path, cooldown_slots=64)
    try:
        assert enlarged.commit_migration("s-2", "union", 0.0, 100.0, 100.0, 60.0, now=1001.0) == "migrate"
    finally:
        enlarged.close()

    shrunk = PinRebalanceState(path=path, cooldown_slots=64)
    try:
        assert shrunk.commit_migration("s-3", "union", 0.0, 100.0, 100.0, 10.0, now=1002.0) == "migrate"
    finally:
        shrunk.close()


def test_commit_migration_enforces_cooldown_before_budget(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "rebalance.bin"), cooldown_slots=64)
    try:
        assert state.commit_migration("s-1", "union", 30.0, 40.0, 100.0, 10.0, now=1000.0) == "migrate"
        assert state.commit_migration("s-1", "union", 30.0, 80.0, 100.0, 10.0, now=1005.0) == "cooldown"
        assert state.commit_migration("s-2", "union", 30.0, 80.0, 100.0, 10.0, now=1005.0) == "budget"
        assert state.commit_migration("s-2", "union", 30.0, 80.0, 1000.0, 10.0, now=1005.0) == "migrate"
    finally:
        state.close()


def test_commit_migration_rejects_backward_window(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "rebalance.bin"), cooldown_slots=64)
    try:
        assert state.commit_migration("s-1", "union", 0.0, 10.0, 100.0, 10.0, now=1000.0) == "migrate"
        assert state.commit_migration("s-2", "union", 0.0, 10.0, 100.0, 10.0, now=990.0) == "budget"
    finally:
        state.close()


def test_invalid_header_reset_clears_stale_budget_entries(tmp_path):
    path = tmp_path / "rebalance.bin"
    first = PinRebalanceState(path=str(path), cooldown_slots=64)
    try:
        assert first.commit_migration("s-1", "union", 0.0, 100.0, 100.0, 10.0, now=1000.0) == "migrate"
    finally:
        first.close()
    with path.open("r+b") as handle:
        handle.write(b"BADMAGIC")

    second = PinRebalanceState(path=str(path), cooldown_slots=64)
    try:
        assert second.commit_migration("s-2", "union", 0.0, 100.0, 100.0, 10.0, now=1000.0) == "migrate"
    finally:
        second.close()


def test_long_shm_keys_do_not_collide_after_sanitizing(tmp_path):
    first = PinRebalanceState(
        shm_key="a" * 90,
        cooldown_slots=64,
        state_dir=str(tmp_path),
    )
    second = PinRebalanceState(
        shm_key=("a" * 89) + "b",
        cooldown_slots=64,
        state_dir=str(tmp_path),
    )
    try:
        assert first.path != second.path
    finally:
        first.close()
        second.close()


def test_state_factory_honors_explicit_state_dir_and_key(tmp_path):
    state = create_pin_rebalance_state(str(tmp_path), shm_key="unit-key", cooldown_slots=64)
    try:
        assert state is not None
        assert state.path.startswith(str(tmp_path))
        assert "unit-key" in state.path
    finally:
        if state is not None:
            state.close()


def test_state_factory_defaults_empty_key_and_rejects_invalid_dir(tmp_path):
    state = create_pin_rebalance_state(str(tmp_path), shm_key="", cooldown_slots=64)
    try:
        assert state is not None
        assert "default" in state.path
    finally:
        if state is not None:
            state.close()
    assert create_pin_rebalance_state("", shm_key="default", cooldown_slots=64) is None


def test_guard_metrics_stay_empty_when_disabled(tmp_path):
    config = RebalanceGuardConfig(
        enabled=False,
        roles=frozenset({"union"}),
        cooldown_s=30.0,
        budget=100.0,
        budget_window_s=10.0,
    )
    guard = RebalanceGuard(config)
    try:
        assert guard.metrics_text() == ""
    finally:
        guard.close()


def test_rebalance_metrics_emit_cumulative_histogram_and_instance_id():
    metrics = RebalanceMetrics(worker_index=7)
    metrics.record(
        "union",
        RebalanceDecision(result="cooldown", target_instance_id=2, benefit=1.0, cost=50.0),
    )
    metrics.record(
        "union",
        RebalanceDecision(result="migrate", target_instance_id=2, benefit=2.0, cost=100.0),
    )
    metrics.record(
        "union",
        RebalanceDecision(result="migrate", target_instance_id=3, benefit=3.0, cost=500.0),
    )

    text = metrics.metrics_text()
    assert "# TYPE motor_session_affinity_rebalance_cost histogram" in text
    assert 'motor_session_affinity_rebalance_total{role="union",result="migrate"} 2' in text
    assert 'motor_session_affinity_rebalance_total{role="union",result="cooldown"} 1' in text
    assert 'motor_session_affinity_rebalance_target_total{role="union",instance_id="2"} 1' in text
    assert 'motor_session_affinity_rebalance_target_total{role="union",instance_id="3"} 1' in text
    assert "instance_id=2" not in text
    assert 'motor_session_affinity_rebalance_cost_bucket{role="union",le="256"} 1' in text
    assert 'motor_session_affinity_rebalance_cost_bucket{role="union",le="1024"} 2' in text
    assert 'motor_session_affinity_rebalance_cost_bucket{role="union",le="4096"} 2' in text
    assert 'motor_session_affinity_rebalance_cost_bucket{role="union",le="16384"} 2' in text
    assert 'motor_session_affinity_rebalance_cost_bucket{role="union",le="65536"} 2' in text
    assert 'motor_session_affinity_rebalance_cost_bucket{role="union",le="+Inf"} 2' in text
    assert 'motor_session_affinity_rebalance_cost_sum{role="union"} 600.0' in text
    assert 'motor_session_affinity_rebalance_cost_count{role="union"} 2' in text
    assert "motor_session_affinity_rebalance_cost_total" not in text
    assert "worker=" not in text


def test_concurrent_commits_do_not_oversubscribe_budget(tmp_path):
    path = str(tmp_path / "rebalance.bin")
    PinRebalanceState(path=path, cooldown_slots=64).close()
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    workers = [ctx.Process(target=_budget_worker, args=(path, 10, results)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)
        assert worker.exitcode == 0
    assert sum(results.get(timeout=10) for _ in range(4)) == 20


@pytest.mark.parametrize("session_id", ["", None, 7])
def test_commit_migration_holds_invalid_session(tmp_path, session_id):
    state = PinRebalanceState(path=str(tmp_path / "rebalance.bin"), cooldown_slots=64)
    try:
        assert state.commit_migration(session_id, "union", 30.0, 1.0, 100.0, 10.0, now=1000.0) == "degraded"
    finally:
        state.close()


@pytest.mark.parametrize("cooldown_s", [-1.0, None, float("nan"), float("inf")])
def test_commit_migration_rejects_invalid_cooldown_without_consuming_budget(tmp_path, cooldown_s):
    state = PinRebalanceState(path=str(tmp_path / "bad-cooldown.bin"), cooldown_slots=64)
    try:
        assert state.commit_migration("s-bad", "union", cooldown_s, 10.0, 100.0, 10.0, now=1000.0) == "cooldown"
        assert state.commit_migration("s-good", "union", 30.0, 10.0, 100.0, 10.0, now=1000.0) == "migrate"
    finally:
        state.close()


def test_commit_migration_returns_degraded_when_sidecar_is_closed(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "closed.bin"), cooldown_slots=64)
    state.close()
    assert state.commit_migration("s-1", "union", 30.0, 1.0, 100.0, 10.0, now=1000.0) == "degraded"


@pytest.mark.parametrize("corrupt_used", [float("nan"), float("inf"), -1.0])
def test_corrupt_used_budget_fails_closed(tmp_path, corrupt_used, caplog):
    state = PinRebalanceState(path=str(tmp_path / "corrupt-used.bin"), cooldown_slots=64)
    try:
        offset = state._budget_entry_offset("union")
        assert offset is not None
        os.pwrite(state._fd, struct.pack("<ddd", 1000.0, 10.0, corrupt_used), offset)
        assert state.commit_migration("s-1", "union", 0.0, 1.0, 100.0, 10.0, now=1000.0) == "degraded"
        assert state.failures == 1
        assert "pin rebalance budget state corrupt" in caplog.text
    finally:
        state.close()


def test_corrupt_used_budget_recovers_in_later_window(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "corrupt-used-recover.bin"), cooldown_slots=64)
    try:
        offset = state._budget_entry_offset("union")
        assert offset is not None
        os.pwrite(state._fd, struct.pack("<ddd", 1000.0, 10.0, float("nan")), offset)
        assert state.commit_migration("s-1", "union", 0.0, 1.0, 100.0, 10.0, now=1000.0) == "degraded"
        assert state.commit_migration("s-2", "union", 0.0, 1.0, 100.0, 10.0, now=1010.0) == "migrate"
        stored_start, stored_window, used = struct.unpack("<ddd", os.pread(state._fd, 24, offset))
        assert (stored_start, stored_window, used) == (1010.0, 10.0, 1.0)
    finally:
        state.close()


def test_guard_factory_uses_scheduler_config_and_explicit_state_dir(tmp_path):
    config = SessionAffinityRebalanceConfig(
        enabled=True,
        roles=["union"],
        budget=1000.0,
        budget_window_s=20.0,
        cooldown_s=15.0,
        state_dir=str(tmp_path),
    )

    guard = create_rebalance_guard_from_config(config, shm_key="configured-key", worker_index=3)
    try:
        assert guard.config.enabled is True
        assert guard.config.roles == frozenset({"union"})
        assert guard.config.budget == pytest.approx(1000.0)
        assert guard.config.budget_window_s == pytest.approx(20.0)
        assert guard.config.cooldown_s == pytest.approx(15.0)
        assert guard._state is not None
        assert guard._state.path.startswith(str(tmp_path))
        assert "configured-key" in guard._state.path
    finally:
        guard.close()


def test_guard_factory_defaults_and_disabled_config_do_not_open_state(monkeypatch):
    def fail_if_called(**_kwargs):
        raise AssertionError("disabled rebalancing must not open the sidecar")

    monkeypatch.setattr(
        "motor.coordinator.scheduler.runtime.pin_rebalance.create_pin_rebalance_state",
        fail_if_called,
    )
    guard = create_rebalance_guard_from_config(SessionAffinityRebalanceConfig())
    try:
        assert guard.config.enabled is False
        assert guard.config.roles == frozenset({"prefill", "union"})
        assert guard._state is None
        assert guard.metrics_text() == ""
    finally:
        guard.close()


def test_builtin_policy_reads_scoring_knobs_from_scheduler_config():
    config = SessionAffinityRebalanceConfig(
        enabled=True,
        roles=["union"],
        budget=1000.0,
        budget_window_s=20.0,
        cooldown_s=15.0,
        load_weight=2.5,
        min_cost=64.0,
        skew_ratio=0.4,
        state_dir="/tmp",
    )

    decision = BuiltinRebalancePolicy(config).evaluate(
        1,
        {1, 2},
        {1: 210.0, 2: 0.0},
        10.0,
        0,
    )

    assert decision.valid is True
    assert decision.should_migrate is True
    assert decision.target_instance_id == 2
    assert decision.cost == pytest.approx(64.0)
    assert decision.benefit == pytest.approx(2.5 * (210.0 - 84.0) - 64.0)


def test_select_migration_target_prices_load_gap_cost_and_hysteresis():
    target, benefit = select_migration_target(
        1,
        {1, 2},
        {1: 1000.0, 2: 100.0},
        50.0,
        1.0,
        0,
        skew_ratio=0.3,
    )
    assert target == 2
    assert benefit == pytest.approx(1000.0 - 100.0 - 300.0 - 50.0)


def test_select_migration_target_scales_difference_and_picks_best_candidate():
    target, benefit = select_migration_target(
        1,
        {1, 2, 3},
        {1: 900.0, 2: 400.0, 3: 100.0},
        50.0,
        2.0,
        0,
    )
    assert target == 3
    assert benefit == pytest.approx(2.0 * (900.0 - 100.0) - 50.0)


def test_select_migration_target_reports_non_positive_benefit():
    target, benefit = select_migration_target(1, {1, 2}, {1: 300.0, 2: 100.0}, 200.0, 1.0, 0)
    assert target == 2
    assert benefit == pytest.approx(0.0)

    target, benefit = select_migration_target(1, {1, 2}, {1: 150.0, 2: 100.0}, 200.0, 1.0, 0)
    assert target == 2
    assert benefit < 0.0


def test_select_migration_target_rotates_exact_ties_by_placement_seq():
    loads = {1: 900.0, 2: 100.0, 3: 100.0}
    picks = [select_migration_target(1, {1, 2, 3}, loads, 0.0, 1.0, seq)[0] for seq in range(6)]
    assert picks == [2, 3, 2, 3, 2, 3]


def test_select_migration_target_handles_missing_and_negative_loads():
    target, benefit = select_migration_target(1, {1, 2}, {1: 100.0}, 10.0, 1.0, 0)
    assert target == 2
    assert benefit == pytest.approx(90.0)

    target, benefit = select_migration_target(1, {1, 2}, {1: -100.0, 2: -50.0}, 0.0, 1.0, 0)
    assert target == 2
    assert benefit == pytest.approx(0.0)

    _, benefit = select_migration_target(1, {1, 2}, {1: 13.0, 2: 11.0}, 1.0, 1.0, 0, skew_ratio=-5.0)
    assert benefit == pytest.approx(1.0)


def test_select_migration_target_has_no_target_without_candidates():
    assert select_migration_target(1, {1}, {1: 900.0}, 0.0, 1.0, 0) == (None, 0.0)
    assert select_migration_target(1, set(), {}, 0.0, 1.0, 0) == (None, 0.0)


@pytest.mark.parametrize(
    ("cost", "load_weight", "skew_ratio"),
    [
        (float("nan"), 1.0, 0.0),
        (float("inf"), 1.0, 0.0),
        (-1.0, 1.0, 0.0),
        (0.0, float("nan"), 0.0),
        (0.0, -1.0, 0.0),
        (0.0, 1.0, float("nan")),
        (0.0, 1.0, float("inf")),
    ],
)
def test_select_migration_target_rejects_invalid_numbers(cost, load_weight, skew_ratio):
    assert select_migration_target(1, {1, 2}, {1: 100.0, 2: 0.0}, cost, load_weight, 0, skew_ratio) == (None, 0.0)


def test_select_migration_target_rejects_non_finite_loads():
    assert select_migration_target(1, {1, 2}, {1: float("nan"), 2: 0.0}, 0.0, 1.0, 0) == (None, 0.0)
    assert select_migration_target(1, {1, 2}, {1: 100.0, 2: float("inf")}, 0.0, 1.0, 0) == (None, 0.0)


def test_score_migration_applies_min_cost_floor():
    decision = score_migration(
        1,
        {1, 2},
        {1: 1000.0, 2: 0.0},
        request_active_tokens=10.0,
        min_cost=250.0,
        load_weight=1.0,
        placement_seq=0,
        skew_ratio=0.0,
    )

    assert decision == MigrationScore(valid=True, target_instance_id=2, benefit=750.0, cost=250.0)
    assert decision.should_migrate is True


@pytest.mark.parametrize(
    ("pinned_load", "request_cost", "expected_benefit"),
    [
        (300.0, 200.0, 0.0),
        (150.0, 200.0, -150.0),
    ],
)
def test_score_migration_keeps_when_benefit_not_positive(pinned_load, request_cost, expected_benefit):
    decision = score_migration(
        1,
        {1, 2},
        {1: pinned_load, 2: 100.0},
        request_active_tokens=request_cost,
        min_cost=0.0,
        load_weight=1.0,
        placement_seq=0,
        skew_ratio=0.0,
    )

    assert decision.valid is True
    assert decision.target_instance_id == 2
    assert decision.benefit == pytest.approx(expected_benefit)
    assert decision.cost == pytest.approx(request_cost)
    assert decision.should_migrate is False


def test_score_migration_uses_relative_hysteresis():
    burst = score_migration(
        1,
        {1, 2},
        {1: 13.0, 2: 11.0},
        request_active_tokens=1.0,
        min_cost=0.0,
        load_weight=1.0,
        placement_seq=0,
        skew_ratio=0.3,
    )
    skew = score_migration(
        1,
        {1, 2},
        {1: 24.0, 2: 0.0},
        request_active_tokens=1.0,
        min_cost=0.0,
        load_weight=1.0,
        placement_seq=1,
        skew_ratio=0.3,
    )

    assert burst.should_migrate is False
    assert skew.should_migrate is True
    assert skew.target_instance_id == 2
    assert skew.benefit == pytest.approx(24.0 - 7.2 - 1.0)


@pytest.mark.parametrize("request_cost", [0.0, -1.0, float("nan"), float("inf"), "bad", True])
def test_score_migration_rejects_invalid_request_cost(request_cost):
    decision = score_migration(
        1,
        {1, 2},
        {1: 900.0, 2: 100.0},
        request_active_tokens=request_cost,
        min_cost=0.0,
        load_weight=1.0,
        placement_seq=0,
        skew_ratio=0.0,
    )

    assert decision == MigrationScore(False)
    assert decision.should_migrate is False


def test_score_migration_rejects_empty_loads_and_invalid_pin_or_load():
    common = {
        "request_active_tokens": 100.0,
        "min_cost": 0.0,
        "load_weight": 1.0,
        "placement_seq": 0,
        "skew_ratio": 0.0,
    }

    assert score_migration(1, {1, 2}, {}, **common).valid is False
    assert score_migration(1, {2}, {1: 900.0, 2: 100.0}, **common).valid is False
    assert score_migration(1, {1, 2}, {1: float("nan"), 2: 100.0}, **common).valid is False


def test_score_migration_reports_no_target_when_only_pinned_is_eligible():
    decision = score_migration(
        1,
        {1},
        {1: 900.0},
        request_active_tokens=100.0,
        min_cost=0.0,
        load_weight=1.0,
        placement_seq=0,
        skew_ratio=0.0,
    )

    assert decision.valid is True
    assert decision.target_instance_id is None
    assert decision.cost == pytest.approx(100.0)
    assert decision.should_migrate is False


def test_guard_admit_migration_admits_candidate_and_records_once(tmp_path):
    guard = _make_guard(tmp_path)
    try:
        assert (
            guard.admit_migration(
                role="union",
                session_id="s-1",
                cost=200.0,
                target_instance_id=2,
                benefit=600.0,
            )
            == RESULT_MIGRATE
        )
        text = guard.metrics_text()
        assert text.count('motor_session_affinity_rebalance_total{role="union",result="migrate"}') == 1
        assert 'motor_session_affinity_rebalance_total{role="union",result="migrate"} 1' in text
        assert 'motor_session_affinity_rebalance_target_total{role="union",instance_id="2"} 1' in text
        assert 'motor_session_affinity_rebalance_cost_sum{role="union"} 200.0' in text
    finally:
        guard.close()


def test_guard_admit_migration_enforces_cooldown(tmp_path):
    guard = _make_guard(tmp_path, cooldown_s=30.0)
    try:
        first = guard.admit_migration(
            role="union",
            session_id="s-1",
            cost=100.0,
            target_instance_id=2,
            benefit=500.0,
        )
        second = guard.admit_migration(
            role="union",
            session_id="s-1",
            cost=100.0,
            target_instance_id=3,
            benefit=500.0,
        )
        assert first == RESULT_MIGRATE
        assert second == RESULT_COOLDOWN
        text = guard.metrics_text()
        assert 'motor_session_affinity_rebalance_total{role="union",result="migrate"} 1' in text
        assert 'motor_session_affinity_rebalance_total{role="union",result="cooldown"} 1' in text
    finally:
        guard.close()


def test_guard_admit_migration_enforces_budget(tmp_path):
    guard = _make_guard(tmp_path, budget=100.0, cooldown_s=0.0)
    try:
        first = guard.admit_migration(
            role="union",
            session_id="s-1",
            cost=80.0,
            target_instance_id=2,
            benefit=500.0,
        )
        second = guard.admit_migration(
            role="union",
            session_id="s-2",
            cost=80.0,
            target_instance_id=2,
            benefit=500.0,
        )
        assert first == RESULT_MIGRATE
        assert second == RESULT_BUDGET
        text = guard.metrics_text()
        assert 'motor_session_affinity_rebalance_total{role="union",result="migrate"} 1' in text
        assert 'motor_session_affinity_rebalance_total{role="union",result="budget"} 1' in text
    finally:
        guard.close()


def test_guard_admit_migration_disabled_role_records_disabled(tmp_path):
    guard = _make_guard(tmp_path)
    try:
        result = guard.admit_migration(
            role="prefill",
            session_id="s-1",
            cost=100.0,
            target_instance_id=2,
            benefit=500.0,
        )
        assert result == RESULT_DISABLED
        assert 'motor_session_affinity_rebalance_total{role="prefill",result="disabled"} 1' in guard.metrics_text()
    finally:
        guard.close()


def test_guard_admit_migration_missing_sidecar_is_degraded():
    guard = RebalanceGuard(_guard_config())
    try:
        result = guard.admit_migration(
            role="union",
            session_id="s-1",
            cost=100.0,
            target_instance_id=2,
            benefit=500.0,
        )
        assert result == RESULT_DEGRADED
        assert 'motor_session_affinity_rebalance_total{role="union",result="degraded"} 1' in guard.metrics_text()
    finally:
        guard.close()


def test_guard_admit_migration_closed_sidecar_is_degraded(tmp_path):
    state = PinRebalanceState(path=str(tmp_path / "closed-admission.bin"), cooldown_slots=64)
    guard = RebalanceGuard(_guard_config(), state=state)
    state.close()
    try:
        result = guard.admit_migration(
            role="union",
            session_id="s-1",
            cost=100.0,
            target_instance_id=2,
            benefit=500.0,
        )
        assert result == RESULT_DEGRADED
        assert 'motor_session_affinity_rebalance_total{role="union",result="degraded"} 1' in guard.metrics_text()
    finally:
        guard.close()


def test_admit_migration_preserves_plugin_path_and_records_once(tmp_path):
    guard = _make_guard(tmp_path)
    try:
        assert (
            guard.admit_migration(
                role="union",
                session_id="s-plugin",
                cost=100.0,
                target_instance_id=2,
                benefit=200.0,
            )
            == RESULT_MIGRATE
        )
        assert (
            guard.admit_migration(
                role="union",
                session_id="s-plugin",
                cost=100.0,
                target_instance_id=2,
                benefit=200.0,
            )
            == RESULT_COOLDOWN
        )
        text = guard.metrics_text()
        assert 'motor_session_affinity_rebalance_total{role="union",result="migrate"} 1' in text
        assert 'motor_session_affinity_rebalance_total{role="union",result="cooldown"} 1' in text
    finally:
        guard.close()
