# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Motor-owned admission, accounting and metrics for pin migration decisions."""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass
from typing import NamedTuple

from motor.common.logger import get_logger
from motor.config.coordinator import (
    SessionAffinityRebalanceConfig,
    normalize_session_affinity_rebalance_config,
)
from motor.coordinator.scheduler.runtime.pin_rebalance_state import (
    PinRebalanceState,
    create_pin_rebalance_state,
)

logger = get_logger(__name__)

_DEFAULT_COOLDOWN_S = 30.0
_DEFAULT_BUDGET_WINDOW_S = 10.0

RESULT_MIGRATE = "migrate"
RESULT_KEEP = "keep"
RESULT_COOLDOWN = "cooldown"
RESULT_BUDGET = "budget"
RESULT_NO_TARGET = "no_target"
RESULT_NOT_OWN_PIN = "not_own_pin"
RESULT_CONSTRAINT = "constraint"
RESULT_MANAGE = "manage"
RESULT_DEGRADED = "degraded"
RESULT_DISABLED = "disabled"

ALL_RESULTS: tuple[str, ...] = (
    RESULT_MIGRATE,
    RESULT_KEEP,
    RESULT_COOLDOWN,
    RESULT_BUDGET,
    RESULT_NO_TARGET,
    RESULT_NOT_OWN_PIN,
    RESULT_CONSTRAINT,
    RESULT_MANAGE,
    RESULT_DISABLED,
    RESULT_DEGRADED,
)


@dataclass(frozen=True, slots=True)
class RebalanceGuardConfig:
    """Motor-side safety bounds for pin migration admission."""

    enabled: bool
    roles: frozenset[str]
    cooldown_s: float
    budget: float | None
    budget_window_s: float

    def enabled_for(self, role: str) -> bool:
        return (
            self.enabled
            and role in self.roles
            and _is_valid_budget(self.budget)
            and _is_valid_cooldown(self.cooldown_s)
            and _is_valid_window(self.budget_window_s)
        )


DISABLED_REBALANCE_GUARD_CONFIG = RebalanceGuardConfig(
    enabled=False,
    roles=frozenset(),
    cooldown_s=_DEFAULT_COOLDOWN_S,
    budget=None,
    budget_window_s=_DEFAULT_BUDGET_WINDOW_S,
)


def _is_finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _is_valid_budget(value: object) -> bool:
    return _is_finite_number(value) and float(value) > 0.0


def _is_valid_cooldown(value: object) -> bool:
    return _is_finite_number(value) and float(value) >= 0.0


def _is_valid_window(value: object) -> bool:
    return _is_finite_number(value) and float(value) > 0.0


class RebalanceDecision(NamedTuple):
    """Outcome of one Motor admission decision."""

    result: str
    target_instance_id: int | None = None
    benefit: float = 0.0
    cost: float = 0.0


class RebalanceMetrics:
    """Per-worker Prometheus metrics for migration admission decisions.

    ``target_total`` and ``cost`` count admitted targets and their estimated cost at admission time;
    a later allocation may still fail and fall back.
    """

    COST_BUCKETS: tuple[float, ...] = (256.0, 1024.0, 4096.0, 16384.0, 65536.0, float("inf"))

    def __init__(self, worker_index: int = 0) -> None:
        self._worker_index = int(worker_index)
        self._results: Counter[tuple[str, str]] = Counter()
        self._costs: Counter[str] = Counter()
        self._targets: Counter[tuple[str, int]] = Counter()
        self._cost_buckets: Counter[tuple[str, int]] = Counter()

    def record(self, role: str, decision: RebalanceDecision) -> None:
        self._results[(role, decision.result)] += 1
        if decision.result != RESULT_MIGRATE:
            return
        self._costs[role] += decision.cost
        if decision.target_instance_id is not None:
            self._targets[(role, int(decision.target_instance_id))] += 1
        self._cost_buckets[(role, self._bucket_index(decision.cost))] += 1

    @classmethod
    def _bucket_index(cls, cost: float) -> int:
        for index, upper in enumerate(cls.COST_BUCKETS):
            if cost <= upper:
                return index
        return len(cls.COST_BUCKETS) - 1

    def metrics_text(self) -> str:
        lines = ["# TYPE motor_session_affinity_rebalance_total counter"]
        for (role, result), count in sorted(self._results.items()):
            lines.append(
                "motor_session_affinity_rebalance_total{role=%s,result=%s} %d"
                % (json.dumps(role), json.dumps(result), count)
            )
        lines.append("# TYPE motor_session_affinity_rebalance_target_total counter")
        for (role, instance_id), count in sorted(self._targets.items()):
            lines.append(
                "motor_session_affinity_rebalance_target_total{role=%s,instance_id=%s} %d"
                % (json.dumps(role), json.dumps(str(instance_id)), count)
            )
        lines.append("# TYPE motor_session_affinity_rebalance_cost histogram")
        for role in sorted(self._costs):
            cumulative = 0
            for index, upper in enumerate(self.COST_BUCKETS):
                cumulative += self._cost_buckets[(role, index)]
                bound = "+Inf" if upper == float("inf") else "%.0f" % upper
                lines.append(
                    'motor_session_affinity_rebalance_cost_bucket{role=%s,le="%s"} %d'
                    % (json.dumps(role), bound, cumulative)
                )
            lines.append(
                "motor_session_affinity_rebalance_cost_sum{role=%s} %.1f" % (json.dumps(role), self._costs[role])
            )
            lines.append("motor_session_affinity_rebalance_cost_count{role=%s} %d" % (json.dumps(role), cumulative))
        return "\n".join(lines) + "\n"


class RebalanceGuard:
    """Enforce role, cooldown and budget admission bounds for pin migrations."""

    def __init__(
        self,
        config: RebalanceGuardConfig,
        worker_index: int = 0,
        state: PinRebalanceState | None = None,
        metrics: RebalanceMetrics | None = None,
    ) -> None:
        self.config = config
        self._state = state
        self._metrics = metrics or RebalanceMetrics(worker_index=worker_index)

    def enabled_for(self, role: str) -> bool:
        return self.config.enabled_for(role)

    def _admit_migration_result(
        self,
        *,
        role: str,
        session_id: str,
        cost: float,
        target_instance_id: int | None,
        benefit: float,
    ) -> str:
        if not self.config.enabled or role not in self.config.roles:
            result = RESULT_DISABLED
        elif not _is_valid_budget(self.config.budget) or not _is_valid_window(self.config.budget_window_s):
            result = RESULT_BUDGET
        elif not _is_valid_cooldown(self.config.cooldown_s):
            result = RESULT_COOLDOWN
        elif not self.enabled_for(role):
            result = RESULT_DISABLED
        elif self._state is None:
            result = RESULT_DEGRADED
        else:
            result = self._state.commit_migration(
                session_id,
                role,
                self.config.cooldown_s,
                cost,
                self.config.budget,
                self.config.budget_window_s,
            )
        return result

    def _record_decision(self, role: str, session_id: str, decision: RebalanceDecision) -> RebalanceDecision:
        self._metrics.record(role, decision)
        if decision.result == RESULT_MIGRATE:
            logger.info(
                "session affinity rebalance admitted role=%s session_id=%s target=%s benefit=%.2f cost=%.2f",
                role,
                session_id,
                decision.target_instance_id,
                decision.benefit,
                decision.cost,
            )
        else:
            logger.debug(
                "session affinity rebalance held role=%s session_id=%s result=%s target=%s",
                role,
                session_id,
                decision.result,
                decision.target_instance_id,
            )
        return decision

    def admit_migration(
        self,
        *,
        role: str,
        session_id: str,
        cost: float,
        target_instance_id: int | None,
        benefit: float,
    ) -> str:
        result = self._admit_migration_result(
            role=role,
            session_id=session_id,
            cost=cost,
            target_instance_id=target_instance_id,
            benefit=benefit,
        )
        decision = RebalanceDecision(
            result=result,
            target_instance_id=target_instance_id,
            benefit=benefit,
            cost=cost,
        )
        return self._record_decision(role, session_id, decision).result

    def metrics_text(self) -> str:
        if not self.config.enabled:
            return ""
        return self._metrics.metrics_text()

    def close(self) -> None:
        if self._state is not None:
            self._state.close()


def create_rebalance_guard_from_config(
    config: SessionAffinityRebalanceConfig | dict,
    shm_key: str | None = None,
    worker_index: int = 0,
    state: PinRebalanceState | None = None,
) -> RebalanceGuard:
    """Build the guard and optional sidecar from validated scheduler configuration."""
    rebalance_config = normalize_session_affinity_rebalance_config(config)
    guard_config = RebalanceGuardConfig(
        enabled=rebalance_config.enabled,
        roles=frozenset(rebalance_config.roles),
        cooldown_s=rebalance_config.cooldown_s,
        budget=rebalance_config.budget,
        budget_window_s=rebalance_config.budget_window_s,
    )
    if guard_config.enabled and state is None:
        state = create_pin_rebalance_state(
            state_dir=rebalance_config.state_dir,
            shm_key=shm_key,
        )
    if guard_config.enabled:
        logger.info(
            "session affinity rebalance guard enabled roles=%s cooldown_s=%.1f budget=%.1f window_s=%.1f",
            sorted(guard_config.roles),
            guard_config.cooldown_s,
            guard_config.budget,
            guard_config.budget_window_s,
        )
    return RebalanceGuard(
        guard_config,
        worker_index=worker_index,
        state=state,
    )
