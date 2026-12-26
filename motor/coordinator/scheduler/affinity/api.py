# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Internal session-affinity inputs, decisions and runtime guard ports."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from motor.coordinator.scheduler.policy.api import AffinityContext, PinSnapshot

Pin = PinSnapshot
AFFINITY_OUTCOMES = frozenset({"hit", "parent", "fresh", "stale", "epoch", "migrate", "none"})


@dataclass(frozen=True, slots=True)
class AffinitySnapshot:
    """Public context plus Motor-internal optimistic-placement metadata."""

    context: AffinityContext
    pin_snapshot_revision: int
    placement_seq: int


@dataclass(frozen=True, slots=True)
class ResolveRequest:
    """Inputs used to validate a pin decision against Motor-owned state."""

    role: str
    session_id: str | None
    parent_session_id: str | None
    epoch: int | None
    eligible_instance_ids: frozenset[int]
    instance_active_tokens: Mapping[int, float]
    load_gate_ratio: float
    route_enabled: bool
    request_active_tokens: float = 0.0
    migration_allowed: bool = False


@dataclass(frozen=True, slots=True)
class ResolveState:
    """Motor-owned pin snapshots exposed to internal validation."""

    own: Pin | None
    parent: Pin | None


@dataclass(frozen=True, slots=True)
class PinResolution:
    """Internal result of Motor's session-affinity resolution state machine."""

    instance_id: int | None = None
    endpoint_id: int | None = None
    outcome: str = "fresh"
    drop_own: bool = False
    migration_cost: float = 0.0
    migration_benefit: float = 0.0
    expected_own: PinSnapshot | None = None


@runtime_checkable
class MigrationAdmissionGuard(Protocol):
    """Runtime admission boundary shared by built-in and plugin migration intents."""

    def enabled_for(self, role: str) -> bool:
        """Return whether migration is configured for this role."""
        ...

    def admit_migration(
        self,
        *,
        role: str,
        session_id: str,
        cost: float,
        target_instance_id: int | None,
        benefit: float,
    ) -> str:
        """Apply cooldown and budget admission to one migration intent."""
        ...

    def metrics_text(self) -> str:
        """Return Prometheus metrics owned by the admission layer."""
        ...

    def close(self) -> None:
        """Release admission state."""
        ...


class DisabledMigrationAdmissionGuard:
    """No-op guard used when no runtime admission layer is injected."""

    def enabled_for(self, role: str) -> bool:
        return False

    def admit_migration(
        self,
        *,
        role: str,
        session_id: str,
        cost: float,
        target_instance_id: int | None,
        benefit: float,
    ) -> str:
        return "disabled"

    def metrics_text(self) -> str:
        return ""

    def close(self) -> None:
        return None


__all__ = [
    "AFFINITY_OUTCOMES",
    "AffinitySnapshot",
    "DisabledMigrationAdmissionGuard",
    "MigrationAdmissionGuard",
    "Pin",
    "PinResolution",
    "PinSnapshot",
    "ResolveRequest",
    "ResolveState",
]
