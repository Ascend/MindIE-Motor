# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Public, serializable API for external scheduling policies."""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SUPPORTED_POLICY_API_VERSION = 2
SUPPORTED_SCHEDULING_API_VERSION = 3
SUPPORTED_POLICY_API_VERSIONS = frozenset({SUPPORTED_POLICY_API_VERSION, SUPPORTED_SCHEDULING_API_VERSION})


@dataclass(frozen=True, slots=True)
class CandidateId:
    instance_id: int
    endpoint_id: int


@dataclass(frozen=True, slots=True)
class RequestContext:
    request_id: str
    role: str
    model_name: str
    prompt_tokens: int
    max_output_tokens: int | None
    user: str | None = None
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class CandidateSnapshot:
    id: CandidateId
    active_tokens: float
    instance_active_tokens: float
    node_address: str
    engine_type: str
    kv_cache_usage: float | None = None


@dataclass(frozen=True, slots=True)
class PinSnapshot:
    """A session pin snapshot exposed to an external policy."""

    instance_id: int
    endpoint_id: int | None
    epoch: int | None


@dataclass(frozen=True, slots=True)
class InstancePinCount:
    """Pin count for one instance in the current role pool."""

    instance_id: int
    count: int


@dataclass(frozen=True, slots=True)
class InstanceLoad:
    """Aggregate active-token load for one instance in the current role pool."""

    instance_id: int
    active_tokens: float


@dataclass(frozen=True, slots=True)
class AffinityContext:
    """Business state exposed to a policy for one scheduling decision."""

    session_id: str | None
    parent_session_id: str | None
    epoch: int | None
    own_pin: PinSnapshot | None
    parent_pin: PinSnapshot | None
    eligible_instance_ids: tuple[int, ...]
    placement_eligible_instance_ids: tuple[int, ...]
    pin_counts: tuple[InstancePinCount, ...]
    instance_active_tokens: tuple[InstanceLoad, ...]
    request_active_tokens: float
    route_enabled: bool
    migration_allowed: bool
    hard_pin: bool = False


@dataclass(frozen=True, slots=True)
class SelectionInput:
    request: RequestContext
    candidates: tuple[CandidateSnapshot, ...]
    excluded: frozenset[CandidateId]
    attempt: int
    affinity: AffinityContext | None = None


@dataclass(frozen=True, slots=True)
class RankedCandidate:
    """An endpoint in plugin priority order, with a finite score for observability."""

    id: CandidateId
    score: float


@dataclass(frozen=True, slots=True)
class PlacementDecision:
    """Target selected by a policy when the request needs a new pin."""

    instance_id: int
    endpoint_id: int | None = None


@dataclass(frozen=True, slots=True)
class MigrationDecision:
    """Migrate an existing own pin to another eligible instance."""

    instance_id: int
    migration_cost: float
    migration_benefit: float


@dataclass(frozen=True, slots=True)
class SchedulingDecision:
    """Optional per-capability overrides returned by API v3 policies.

    A ``None`` field means Motor uses its built-in policy for that capability.
    """

    placement: PlacementDecision | None = None
    migration: MigrationDecision | None = None
    ranked: tuple[RankedCandidate, ...] | None = None


class EndpointSelectionPolicy(ABC):
    """Return candidates in best-first order. Instances live in an isolated process."""

    api_version = SUPPORTED_POLICY_API_VERSION

    def __init__(self, options: Mapping[str, Any] | None = None) -> None:
        self.options = dict(options or {})

    @abstractmethod
    def rank(self, selection: SelectionInput) -> Sequence[RankedCandidate] | None:
        """Return a nonempty subset in priority order, or None to use the built-in policy."""
        raise NotImplementedError


class SchedulingPolicy(ABC):
    """API v3 policy that may propose placement, migration and endpoint ranking."""

    api_version = SUPPORTED_SCHEDULING_API_VERSION

    def __init__(self, options: Mapping[str, Any] | None = None) -> None:
        self.options = dict(options or {})

    @abstractmethod
    def decide(self, selection: SelectionInput) -> SchedulingDecision | None:
        """Return optional overrides, or None to use all built-in policies."""
        raise NotImplementedError


# Keep wheels built against the earlier API v2 name loadable.
LoadBalancingPolicy = EndpointSelectionPolicy
