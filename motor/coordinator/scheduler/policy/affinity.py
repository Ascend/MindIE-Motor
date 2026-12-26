# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Pure built-in placement policy for session affinity."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

PLACEMENT_POLICY = "policy"
PLACEMENT_BALANCED = "balanced"
PLACEMENT_MODES = frozenset({PLACEMENT_POLICY, PLACEMENT_BALANCED})


def select_balanced_instance(
    eligible_instance_ids: Iterable[int],
    pin_counts: Mapping[int, int],
    instance_active_tokens: Mapping[int, float],
    placement_seq: int,
) -> int | None:
    """Pick the new-pin instance minimizing (pinned sessions, active tokens, seq)."""
    ids = sorted({int(instance_id) for instance_id in eligible_instance_ids})
    if not ids:
        return None

    def score(instance_id: int) -> tuple[int, float]:
        return (
            int(pin_counts.get(instance_id, 0)),
            float(instance_active_tokens.get(instance_id, 0.0)),
        )

    best = min(score(instance_id) for instance_id in ids)
    tied = [instance_id for instance_id in ids if score(instance_id) == best]
    if len(tied) == 1:
        return tied[0]
    return tied[int(placement_seq) % len(tied)]


@dataclass(frozen=True, slots=True)
class BuiltinAffinityPolicy:
    """Motor-owned configuration for the built-in balanced placement algorithm."""

    placement_mode: str = PLACEMENT_POLICY

    def __post_init__(self) -> None:
        if self.placement_mode not in PLACEMENT_MODES:
            raise ValueError("invalid session affinity placement mode: %r" % (self.placement_mode,))

    @property
    def uses_balanced_placement(self) -> bool:
        """Return whether fresh pins use atomic balanced placement."""
        return self.placement_mode == PLACEMENT_BALANCED
