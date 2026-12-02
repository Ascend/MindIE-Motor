# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Single routability decision shared by routing, readiness, and inference availability.

The result is a pure snapshot. Callers that own a user request apply trace, logs, and
degradation metrics themselves so a readiness probe does not count as a route fallback.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from motor.common.resources.dispatch import DispatchPlan
from motor.common.resources.instance import Instance, PDRole
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.domain.instance_manager import InstanceManager
from motor.coordinator.domain.scheduling import has_decode_colocation_candidate


@dataclass(frozen=True)
class RoutingAvailability:
    """Whether the live topology can accept a request, and which router would serve it."""

    router_name: str | None = None
    detail: str = "No routable inference topology is currently available"
    trace_message: str | None = None
    warning: str | None = None
    warning_requires_request: bool = False
    degradation_reason: str | None = None
    degradation_requires_request: bool = False
    route_degradation: str | None = None

    @property
    def available(self) -> bool:
        """True when select_router_class would return a router instead of HTTP 503."""
        return self.router_name is not None


def pd_separation_fallback_enabled(config: CoordinatorConfig | None) -> bool:
    """Return the hybrid-fallback switch, defaulting open when config is absent."""
    scheduler_config = getattr(config, "scheduler_config", None)
    return bool(getattr(scheduler_config, "enable_pd_separation_fallback_to_hybrid", True))


def is_hybrid_deploy(config: CoordinatorConfig | None) -> bool:
    """Return whether this deployment is a native hybrid/union service."""
    deploy_config = getattr(config, "deploy_config", None)
    return getattr(deploy_config, "hybrid_instances_num", None) is not None


async def _has_compatible_unblocked_pd_pair(scheduler: Any) -> bool:
    """Return whether the live P/D pools contain a protocol-compatible pair."""
    get_unblocked = getattr(scheduler, "get_unblocked_instances", None)
    if get_unblocked is None:
        return True
    unblocked_p = set(await get_unblocked(PDRole.ROLE_P))
    unblocked_d = set(await get_unblocked(PDRole.ROLE_D))
    if not unblocked_p or not unblocked_d:
        return False

    get_local = getattr(scheduler, "get_local_instances", None)
    if get_local is None:
        return True
    prefill_instances = await get_local(PDRole.ROLE_P)
    decode_instances = await get_local(PDRole.ROLE_D)
    for prefill_id, prefill in prefill_instances.items():
        if prefill_id not in unblocked_p:
            continue
        prefill_engine = str(getattr(prefill, "engine_type", "") or "").strip().lower()
        prefill_caps = set(getattr(prefill, "dispatch_capabilities", None) or [])
        for decode_id, decode in decode_instances.items():
            if decode_id not in unblocked_d:
                continue
            decode_engine = str(getattr(decode, "engine_type", "") or "").strip().lower()
            decode_caps = set(getattr(decode, "dispatch_capabilities", None) or [])
            if not prefill_engine or not decode_engine or not prefill_caps or not decode_caps:
                return True
            shared_coordination_caps = prefill_caps.intersection(decode_caps).difference(
                {DispatchPlan.DECODE_COLOCATION.value}
            )
            if prefill_engine == decode_engine and shared_coordination_caps:
                return True
    return False


def _hybrid_degradation(
    *,
    decode_colocation_available: bool,
    unblocked_by_role: dict[PDRole, bool],
    only_prefill_message: str,
) -> tuple[str, str, str | None]:
    """Return warning, degradation reason, and optional route degradation label."""
    prefill_or_union_open = any(unblocked_by_role.get(role, False) for role in (PDRole.ROLE_U, PDRole.ROLE_P))
    if decode_colocation_available and not prefill_or_union_open:
        message = "PD separate service degraded to decode co-location"
        return message, "pd_to_decode_colocation", "decode_co_location"
    return only_prefill_message, "pd_to_hybrid", None


async def evaluate_routing_availability(
    scheduler: Any,
    config: CoordinatorConfig | None = None,
) -> RoutingAvailability:
    """Decide routability from roles, circuit breaker, and dispatch compatibility.

    This is the same decision select_router_class uses before it logs or raises.
    """
    roles = await scheduler.get_available_instance_roles()
    has_pd_roles = PDRole.ROLE_P in roles and PDRole.ROLE_D in roles
    has_routable_pd_pair = has_pd_roles
    if has_pd_roles:
        has_routable_pd_pair = await _has_compatible_unblocked_pd_pair(scheduler)

    if has_routable_pd_pair:
        return RoutingAvailability(router_name="unified_pd", detail="")

    get_unblocked = getattr(scheduler, "get_unblocked_instances", None)
    has_unblocked = False
    unblocked_by_role: dict[PDRole, bool] = {}
    if get_unblocked is not None:
        for role in (PDRole.ROLE_U, PDRole.ROLE_P, PDRole.ROLE_D):
            unblocked_by_role[role] = bool(await get_unblocked(role))
            if unblocked_by_role[role]:
                has_unblocked = True
    else:
        has_unblocked = PDRole.ROLE_U in roles or PDRole.ROLE_P in roles or PDRole.ROLE_D in roles

    if not has_unblocked:
        return RoutingAvailability(
            detail="No routable inference topology is currently available: all instances are circuit-broken or absent",
        )

    fallback_enabled = pd_separation_fallback_enabled(config)
    hybrid_deploy = is_hybrid_deploy(config)
    if not fallback_enabled and not hybrid_deploy:
        if has_pd_roles:
            message = "PD separate service has no circuit-breaker-available P/D pair and fallback is disabled"
        else:
            message = "PD separate service is unavailable and fallback to hybrid is disabled"
        return RoutingAvailability(
            detail=message,
            trace_message=message,
            warning="PD separate service cannot route request because hybrid fallback is disabled: %s" % message,
        )

    decode_colocation_available = (
        PDRole.ROLE_D in roles and fallback_enabled and await has_decode_colocation_candidate(scheduler)
    )
    if PDRole.ROLE_U in roles or PDRole.ROLE_P in roles or decode_colocation_available:
        if has_pd_roles and not has_routable_pd_pair and PDRole.ROLE_U in roles:
            message = "P/D instances are unavailable; falling back to PDHybridRouter via union instances"
            return RoutingAvailability(
                router_name="hybrid",
                detail="",
                trace_message=message,
                warning=message,
                degradation_reason="pd_to_hybrid",
            )
        if has_pd_roles and not has_routable_pd_pair:
            warning, reason, route_degradation = _hybrid_degradation(
                decode_colocation_available=decode_colocation_available,
                unblocked_by_role=unblocked_by_role,
                only_prefill_message="PD separate service degraded to hybrid: no compatible unblocked P/D pair",
            )
            return RoutingAvailability(
                router_name="hybrid",
                detail="",
                trace_message=warning,
                warning=warning,
                warning_requires_request=True,
                degradation_reason=reason,
                degradation_requires_request=True,
                route_degradation=route_degradation,
            )
        if PDRole.ROLE_U not in roles:
            warning, reason, route_degradation = _hybrid_degradation(
                decode_colocation_available=decode_colocation_available,
                unblocked_by_role=unblocked_by_role,
                only_prefill_message="PD separate service degraded to hybrid: only prefill instances available",
            )
            return RoutingAvailability(
                router_name="hybrid",
                detail="",
                trace_message=warning,
                warning=warning,
                warning_requires_request=True,
                degradation_reason=reason,
                degradation_requires_request=True,
                route_degradation=route_degradation,
            )
        return RoutingAvailability(router_name="hybrid", detail="")
    return RoutingAvailability(detail="No routable inference topology is currently available")


class PoolRoutingView:
    """Answer the scheduler routing queries from the management instance pool and breaker."""

    def __init__(
        self,
        instance_manager: InstanceManager,
        circuit_breaker_getter: Callable[[], Any] | None = None,
    ):
        self._instance_manager = instance_manager
        self._circuit_breaker_getter = circuit_breaker_getter

    @property
    def instance_manager(self) -> InstanceManager:
        """Instance pool this view reads."""
        return self._instance_manager

    @instance_manager.setter
    def instance_manager(self, value: InstanceManager) -> None:
        """Follow a replaced management instance manager."""
        self._instance_manager = value

    async def get_available_instance_roles(self) -> set[PDRole]:
        """Return roles that currently have at least one available instance."""
        roles: set[PDRole] = set()
        for role in (PDRole.ROLE_E, PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_U):
            if self._instance_manager.get_available_instances(role):
                roles.add(role)
        return roles

    async def get_unblocked_instances(self, role: PDRole) -> list[int]:
        """Return available instance ids whose circuit breaker is not open."""
        breaker = self._circuit_breaker_getter() if self._circuit_breaker_getter is not None else None
        instance_ids = list(self._instance_manager.get_available_instances(role))
        if breaker is None:
            return instance_ids
        return [instance_id for instance_id in instance_ids if not breaker.is_open(instance_id)]

    async def get_local_instances(self, role: PDRole | None = None) -> dict[int, Instance]:
        """Return a copy of the available instances for one role, or every role."""
        return dict(self._instance_manager.get_available_instances(role))
