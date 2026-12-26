# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Pure migration scoring for built-in session-affinity pin rebalancing."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol


class RebalancePolicySettings(Protocol):
    """Scalar tuning required by the built-in migration scoring policy."""

    load_weight: float
    min_cost: float
    skew_ratio: float


def _is_finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _non_negative_load(loads: Mapping[int, float], instance_id: int) -> float | None:
    raw = loads.get(instance_id, 0.0)
    if not _is_finite_number(raw):
        return None
    return max(0.0, float(raw))


@dataclass(frozen=True, slots=True)
class MigrationScore:
    """Scored migration candidate and the inputs needed for admission."""

    valid: bool
    target_instance_id: int | None = None
    benefit: float = 0.0
    cost: float = 0.0

    @property
    def should_migrate(self) -> bool:
        return self.valid and self.target_instance_id is not None and self.benefit > 0.0


def select_migration_target(
    pinned_instance_id: int,
    eligible_instance_ids: Iterable[int],
    loads: Mapping[int, float],
    cost: float,
    load_weight: float,
    placement_seq: int,
    skew_ratio: float = 0.0,
) -> tuple[int | None, float]:
    """Return the best non-pinned target and its migration benefit.

    The benefit formula is ``load_weight * (load(A) - load(B) - skew_ratio * load(A)) - cost``.
    Missing loads count as zero, negative loads are clamped to zero, and exact benefit ties rotate
    through ``placement_seq``.
    """
    if not _is_finite_number(cost) or not _is_finite_number(load_weight) or not _is_finite_number(skew_ratio):
        return None, 0.0
    cost_f = float(cost)
    weight_f = float(load_weight)
    if cost_f < 0.0 or weight_f < 0.0:
        return None, 0.0
    if not isinstance(loads, Mapping):
        return None, 0.0
    ratio_f = max(0.0, float(skew_ratio))
    try:
        pinned = int(pinned_instance_id)
        eligible = sorted({int(instance_id) for instance_id in eligible_instance_ids})
    except (TypeError, ValueError):
        return None, 0.0
    candidates = [instance_id for instance_id in eligible if instance_id != pinned]
    if not candidates:
        return None, 0.0

    pinned_load = _non_negative_load(loads, pinned)
    if pinned_load is None:
        return None, 0.0
    hysteresis = ratio_f * pinned_load
    scored: list[tuple[float, int]] = []
    for candidate in candidates:
        candidate_load = _non_negative_load(loads, candidate)
        if candidate_load is None:
            continue
        benefit = weight_f * (pinned_load - candidate_load - hysteresis) - cost_f
        if math.isfinite(benefit):
            scored.append((benefit, candidate))
    if not scored:
        return None, 0.0

    best_benefit = max(benefit for benefit, _ in scored)
    tied = sorted(candidate for benefit, candidate in scored if benefit == best_benefit)
    try:
        sequence = int(placement_seq)
    except (TypeError, ValueError):
        sequence = 0
    return tied[sequence % len(tied)], best_benefit


def score_migration(
    pinned_instance_id: int,
    eligible_instance_ids: Iterable[int],
    loads: Mapping[int, float],
    request_active_tokens: float,
    min_cost: float,
    load_weight: float,
    placement_seq: int,
    skew_ratio: float,
) -> MigrationScore:
    """Validate scoring inputs and return the selected migration candidate."""
    if not isinstance(loads, Mapping) or not loads:
        return MigrationScore(False)
    if not _is_finite_number(request_active_tokens) or float(request_active_tokens) <= 0.0:
        return MigrationScore(False)
    if not _is_finite_number(min_cost) or float(min_cost) < 0.0:
        return MigrationScore(False)
    if not _is_finite_number(load_weight) or float(load_weight) < 0.0:
        return MigrationScore(False)
    if not _is_finite_number(skew_ratio) or float(skew_ratio) < 0.0:
        return MigrationScore(False)
    try:
        pinned = int(pinned_instance_id)
        eligible = frozenset(int(instance_id) for instance_id in eligible_instance_ids)
    except (TypeError, ValueError):
        return MigrationScore(False)
    if pinned not in eligible or _non_negative_load(loads, pinned) is None:
        return MigrationScore(False)

    effective_cost = max(float(request_active_tokens), float(min_cost))
    target, benefit = select_migration_target(
        pinned,
        eligible,
        loads,
        effective_cost,
        float(load_weight),
        placement_seq,
        float(skew_ratio),
    )
    return MigrationScore(
        valid=True,
        target_instance_id=target,
        benefit=benefit,
        cost=effective_cost,
    )


class BuiltinRebalancePolicy:
    """Motor built-in migration scoring policy."""

    def __init__(self, config: RebalancePolicySettings) -> None:
        self._load_weight = float(config.load_weight)
        self._min_cost = float(config.min_cost)
        self._skew_ratio = float(config.skew_ratio)

    def evaluate(
        self,
        pinned_instance_id: int,
        eligible_instance_ids: Iterable[int],
        instance_active_tokens: Mapping[int, float],
        request_active_tokens: float,
        placement_seq: int,
    ) -> MigrationScore:
        """Evaluate the built-in load-gap/cost/hysteresis migration score."""
        return score_migration(
            pinned_instance_id,
            eligible_instance_ids,
            instance_active_tokens,
            request_active_tokens,
            self._min_cost,
            self._load_weight,
            placement_seq,
            self._skew_ratio,
        )
