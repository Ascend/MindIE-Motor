# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""
ZMQ-free allocate arbitration for the coordinator scheduling hot path.

These functions are the single source of truth for "given a worker-proposed candidate (or
candidate set) and a fresh workload view, which (instance, endpoint) wins". Infer Worker
``select_and_allocate`` calls them on the CAS CHANGED slow path (same Python scorer, no ZMQ).
Scoring formulas live in ``motor/coordinator/scheduler/policy`` and are not duplicated here.
"""

import os
import random
from collections.abc import Callable
from dataclasses import dataclass, field

from motor.common.logger import get_logger
from motor.common.resources.endpoint import Endpoint
from motor.common.resources.instance import Instance, PDRole
from motor.coordinator.scheduler.policy.load_balance import (
    DEFAULT_ENDPOINT_INSTANCE_SCORE_WEIGHT,
    EndpointCandidate,
    LoadBalancePolicy,
)
from motor.coordinator.scheduler.runtime.kv_usage import get_endpoint_kv_cache_usage
from motor.coordinator.scheduler.runtime.zmq_protocol import (
    CANDIDATE_POLICY_DYNAMIC_BUCKET,
    CANDIDATE_POLICY_KV_CACHE_AFFINITY,
    CANDIDATE_POLICY_LOAD_BALANCE,
    KNOWN_CANDIDATE_POLICIES,
)

logger = get_logger(__name__)


def _format_kv_usage(instance: Instance, endpoint: Endpoint) -> str:
    """Human-readable cached kv usage for logs ("n/a" before the first collect)."""
    usage = get_endpoint_kv_cache_usage(instance, endpoint)
    return "n/a" if usage is None else f"{usage:.3f}"


# Env switch: when set to a truthy value, log EVERY kv_cache_affinity candidate's
# prefill_cost / fresh_load / combined on the authoritative path. Useful for observing
# why the best-match node was not chosen.
_ENV_LOG_ALL_AFFINITY_CANDIDATES = "KV_AFFINITY_LOG_ALL_CANDIDATES"


def log_all_affinity_candidates_enabled() -> bool:
    """Return True when the env switch to log all affinity candidates is on."""
    return os.environ.get(_ENV_LOG_ALL_AFFINITY_CANDIDATES, "").strip().lower() in ("1", "true", "yes", "on")


def log_load_balance_all_candidates(
    instances: list[Instance],
    role: PDRole,
    req_id: str | None,
    *,
    is_blocked: Callable[[int], bool] | None = None,
    instance_score_weight: float = DEFAULT_ENDPOINT_INSTANCE_SCORE_WEIGHT,
    excluded_pairs: set[tuple[int, int]] | None = None,
    exclude_highest_kv_usage: bool = False,
    kv_usage_provider: Callable[[Instance, Endpoint], float | None] | None = None,
) -> None:
    """Env-gated: log EVERY load-balance candidate's fresh score on the selection hot path.

    Mirrors the kv_affinity all-candidates log so both scheduler paths can show every node's
    load information. No-op unless ``KV_AFFINITY_LOG_ALL_CANDIDATES`` is enabled. Used by both
    the slow authoritative re-scan and the fast-path worker proposal so the two paths report the
    same per-endpoint score / token / kv-usage detail.

    ``excluded_pairs`` mirrors ``LoadBalancePolicy.select_endpoint_candidates_from_list``: pairs
    this CAS round already rejected are skipped so the log matches the real selection outcome.
    """
    if not log_all_affinity_candidates_enabled():
        return
    for instance in instances:
        if is_blocked is not None and is_blocked(instance.id):
            continue
        for endpoint in instance.get_all_endpoints():
            if excluded_pairs is not None and (instance.id, endpoint.id) in excluded_pairs:
                continue
            try:
                score = LoadBalancePolicy.calculate_endpoint_score(
                    instance,
                    endpoint,
                    role=role,
                    instance_score_weight=instance_score_weight,
                )
                if exclude_highest_kv_usage and kv_usage_provider is not None:
                    score = LoadBalancePolicy._apply_kv_usage_penalty(
                        score,
                        instance,
                        endpoint,
                        role=role,
                        kv_usage_provider=kv_usage_provider,
                    )
            except Exception as e:
                logger.warning(
                    "Failed to score load_balance candidate instance_id=%s endpoint_id=%s: %s",
                    instance.id,
                    endpoint.id,
                    e,
                )
                continue
            logger.info(
                "load_balance all_candidates req_id=%s role=%s point=%s-%s "
                "score=%.2f a_tokens=%.2f i_tokens=%.2f kv_usage=%s",
                req_id,
                role.value if hasattr(role, "value") else role,
                instance.id,
                endpoint.id,
                score,
                endpoint.workload.active_tokens,
                instance.gathered_workload.active_tokens,
                _format_kv_usage(instance, endpoint),
            )


@dataclass
class ArbitrationContext:
    """
    Host-supplied dependencies the ZMQ-free arbitration needs.

    Infer Worker ``AsyncSchedulerClient`` supplies the local instance cache and circuit-breaker
    / SHM blocked view so the same selection logic runs without a ZMQ round-trip.

    ``kv_usage_provider`` mirrors the fast path's KV cache pressure scoring: when set, the
    authoritative load-balance re-scan applies the same D-role KV usage penalty so both paths
    rank candidates identically (see LoadBalancePolicy._apply_kv_usage_penalty).
    """

    get_available_instances: Callable[[PDRole | None], dict[int, Instance]]
    is_instance_circuit_open: Callable[[int], bool]
    endpoint_instance_score_weight: float = 0.05
    is_load_balance_scheduler: bool = False
    kv_usage_provider: Callable[[Instance, Endpoint], float | None] | None = None
    stagger_preference: bool | None = None
    stagger_score_tolerance: float = 0.0
    priority_load_gate: Callable[[list[Instance]], list[Instance]] | None = None
    _instances_by_role: dict[PDRole, dict[int, Instance]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def instances_for(self, role: PDRole) -> dict[int, Instance]:
        """Reuse one role index per allocation attempt. CAS retries create a new context."""
        if role not in self._instances_by_role:
            self._instances_by_role[role] = self.get_available_instances(role)
        return self._instances_by_role[role]

    def supports_staggered_selection(self, policy: str | None) -> bool:
        return self.stagger_preference is not None and policy in (
            CANDIDATE_POLICY_LOAD_BALANCE,
            CANDIDATE_POLICY_DYNAMIC_BUCKET,
            CANDIDATE_POLICY_KV_CACHE_AFFINITY,
        )

    def select_staggered(self, scored: list[EndpointCandidate]) -> tuple[Instance, Endpoint, float] | None:
        """Sample the local half of near-best endpoints, sharing the median for odd counts."""
        if not scored:
            return None
        if len(scored) > 1:
            limit = min(item.score for item in scored) + self.stagger_score_tolerance
            scored = [item for item in scored if item.score <= limit]
        count = len(scored)
        if count == 1:
            selected = scored[0]
        else:
            scored.sort(key=lambda item: (item.instance.id, item.endpoint.id))
            # Two tickets per endpoint. Only the median spans the two halves.
            start = count if self.stagger_preference else 0
            selected = scored[random.randrange(start, start + count) // 2]  # nosec B311 -- scheduling only
        return selected.instance, selected.endpoint, selected.score


def matches_engine_type(instance: Instance, required_engine_type: str | None) -> bool:
    """Return True when the instance's engine_type matches the requirement (or none required)."""
    if not required_engine_type:
        return True
    return str(getattr(instance, "engine_type", "")).strip().lower() == required_engine_type


def matches_dispatch_capability(instance: Instance, required_dispatch_capability: str | None) -> bool:
    """Return True when the instance advertises the required dispatch capability (or none required)."""
    if not required_dispatch_capability:
        return True
    return required_dispatch_capability in (getattr(instance, "dispatch_capabilities", None) or [])


def find_available_instance_endpoint(
    ctx: ArbitrationContext,
    instance_id: int,
    endpoint_id: int,
    role: PDRole | None = None,
) -> tuple[Instance, Endpoint] | None:
    """Search only the requested pool when the dispatch role is known."""
    roles = (role,) if role is not None else (PDRole.ROLE_E, PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_U)
    for pool_role in roles:
        instance = ctx.instances_for(pool_role).get(instance_id)
        if not instance:
            continue
        for pod_eps in (instance.endpoints or {}).values():
            for endpoint in (pod_eps or {}).values():
                if endpoint.id == endpoint_id:
                    return (instance, endpoint)
    return None


def select_valid_candidate(
    ctx: ArbitrationContext,
    candidate: tuple[int, int],
    role: PDRole,
    required_engine_type: str | None = None,
    required_dispatch_capability: str | None = None,
) -> tuple[Instance, Endpoint, float] | None:
    """
    Validate one proposed candidate against the fresh view and compute its current score.

    This is the fast path: when the worker selected from the exact current view, only the proposed
    endpoint is validated (in pool, right role, engine_type/capability match, circuit not open).
    """
    instance_id, endpoint_id = candidate
    if ctx.is_instance_circuit_open(instance_id):
        return None
    found = find_available_instance_endpoint(ctx, instance_id, endpoint_id, role)
    if found is None:
        return None
    instance, endpoint = found
    if not matches_engine_type(instance, required_engine_type):
        return None
    if not matches_dispatch_capability(instance, required_dispatch_capability):
        return None
    try:
        instance_role = PDRole(instance.role)
    except ValueError:
        instance_role = PDRole.ROLE_U
    if instance_role != role:
        return None
    try:
        score = LoadBalancePolicy.calculate_endpoint_score(
            instance,
            endpoint,
            role=role,
            instance_score_weight=ctx.endpoint_instance_score_weight,
        )
    except Exception as e:
        logger.warning(
            "Failed to score fast-path allocate candidate instance_id=%s endpoint_id=%s: %s",
            instance_id,
            endpoint_id,
            e,
        )
        return None
    return (instance, endpoint, score)


def select_global_load_balance_candidate(
    ctx: ArbitrationContext,
    role: PDRole,
    required_engine_type: str | None = None,
    excluded: set[tuple[int, int]] | None = None,
    required_dispatch_capability: str | None = None,
    req_id: str | None = None,
) -> tuple[Instance, Endpoint, float] | None:
    """Select the globally lowest-score endpoint for the role from the fresh pool.

    Circuit-broken endpoints are filtered so the authoritative re-scan never picks one that a local
    PUB cache may not yet know about. ``excluded`` drops pairs this CAS round already rejected.

    ``req_id`` is only used for log correlation (worker's ``scheduled`` line).
    """
    instances = [
        instance
        for instance in ctx.instances_for(role).values()
        if matches_engine_type(instance, required_engine_type)
        and matches_dispatch_capability(instance, required_dispatch_capability)
    ]
    if ctx.priority_load_gate is not None:
        instances = ctx.priority_load_gate(instances)
    # 与快路径 _select_endpoint_candidates_by_load_balance 保持一致：D 实例评分叠加
    # KV usage 惩罚项，权威重选才不会在 CAS 冲突时选中 KV cache 快满的节点。
    exclude_highest_kv_usage = role == PDRole.ROLE_D and ctx.kv_usage_provider is not None
    kv_usage_provider = ctx.kv_usage_provider if role == PDRole.ROLE_D else None
    log_load_balance_all_candidates(
        instances,
        role,
        req_id,
        is_blocked=ctx.is_instance_circuit_open,
        instance_score_weight=ctx.endpoint_instance_score_weight,
        excluded_pairs=excluded,
        exclude_highest_kv_usage=exclude_highest_kv_usage,
        kv_usage_provider=kv_usage_provider,
    )
    candidates = LoadBalancePolicy.select_endpoint_candidates_from_list(
        instances,
        role=role,
        top_k=1 if ctx.stagger_preference is None else None,
        instance_score_weight=ctx.endpoint_instance_score_weight,
        is_blocked=ctx.is_instance_circuit_open,
        excluded_pairs=excluded,
        exclude_highest_kv_usage=exclude_highest_kv_usage,
        kv_usage_provider=kv_usage_provider,
    )
    if ctx.stagger_preference is not None:
        return ctx.select_staggered(candidates)
    if not candidates:
        return None
    candidate = candidates[0]
    logger.debug(
        "load_balance global selected req_id=%s role=%s point=%s-%s score=%.2f",
        req_id,
        role.value if hasattr(role, "value") else role,
        candidate.instance.id,
        candidate.endpoint.id,
        candidate.score,
    )
    return (candidate.instance, candidate.endpoint, candidate.score)


def select_affinity_global(
    ctx: ArbitrationContext,
    affinity_candidates: list[tuple[int, int, float]],
    role: PDRole,
    prefill_load_scale: float | None,
    load_weight: float | None,
    required_engine_type: str | None = None,
    excluded: set[tuple[int, int]] | None = None,
    required_dispatch_capability: str | None = None,
    req_id: str | None = None,
) -> tuple[Instance, Endpoint, float] | None:
    """
    Global kv_cache_affinity unified selection over EVERY reported endpoint.

    For each candidate, recompute the unified cost with the fresh load:
    ``combined = prefill_load_scale * prefill_cost + load_weight * fresh_load``. Pick the minimum;
    ties prefer lower prefill_cost. Dual-active keeps the best affinity in the original
    near-best band before staggering. The returned score is ``combined``.
    ``excluded`` drops pairs this CAS round already rejected.

    ``req_id`` is only used for log correlation (worker's ``scheduled`` line).
    """
    pscale = prefill_load_scale if prefill_load_scale is not None else 1.0
    lweight = load_weight if load_weight is not None else 1.0
    scored = [] if ctx.stagger_preference is not None else None
    best: tuple[Instance, Endpoint, float, float] | None = None  # (..., combined, prefill_cost)
    for instance_id, endpoint_id, prefill_cost in affinity_candidates:
        if excluded is not None and (instance_id, endpoint_id) in excluded:
            continue
        if ctx.is_instance_circuit_open(instance_id):
            continue
        found = find_available_instance_endpoint(ctx, instance_id, endpoint_id, role)
        if found is None:
            continue
        instance, endpoint = found
        if not matches_engine_type(instance, required_engine_type):
            continue
        if not matches_dispatch_capability(instance, required_dispatch_capability):
            continue
        try:
            instance_role = PDRole(instance.role)
        except ValueError:
            instance_role = PDRole.ROLE_U
        if instance_role != role:
            continue
        try:
            load = LoadBalancePolicy.calculate_endpoint_score(
                instance,
                endpoint,
                role=role,
                instance_score_weight=ctx.endpoint_instance_score_weight,
            )
        except Exception as e:
            logger.warning(
                "Failed to score affinity candidate instance_id=%s endpoint_id=%s: %s",
                instance_id,
                endpoint_id,
                e,
            )
            continue
        combined = pscale * prefill_cost + lweight * load
        if log_all_affinity_candidates_enabled():
            logger.info(
                "kv_affinity global candidate req_id=%s role=%s point=%s-%s "
                "prefill_cost=%.2f fresh_load=%.2f combined=%.2f",
                req_id,
                role.value if hasattr(role, "value") else role,
                instance_id,
                endpoint_id,
                prefill_cost,
                load,
                combined,
            )
        if scored is not None:
            scored.append((EndpointCandidate(instance, endpoint, combined), prefill_cost))
            continue
        if best is None:
            best = (instance, endpoint, combined, prefill_cost)
        elif combined < best[2] or (combined == best[2] and prefill_cost < best[3]):
            best = (instance, endpoint, combined, prefill_cost)
    if scored is not None:
        if not scored:
            return None
        # Keep the original combined-score bound even if the best affinity is above the minimum.
        limit = min(item.score for item, _ in scored) + ctx.stagger_score_tolerance
        best_cost = min(cost for item, cost in scored if item.score <= limit)
        return ctx.select_staggered([item for item, cost in scored if item.score <= limit and cost == best_cost])
    if best is None:
        return None
    logger.info(
        "kv_affinity global selected req_id=%s role=%s point=%s-%s combined=%.2f prefill_cost=%.2f",
        req_id,
        role.value if hasattr(role, "value") else role,
        best[0].id,
        best[1].id,
        best[2],
        best[3],
    )
    return (best[0], best[1], best[2])


def select_lowest_load_among_candidates(
    ctx: ArbitrationContext,
    candidates: list[tuple[int, int]],
    role: PDRole,
    required_engine_type: str | None = None,
    required_dispatch_capability: str | None = None,
    matched_tokens_map: dict[tuple[int, int], float] | None = None,
) -> tuple[Instance, Endpoint, float] | None:
    """
    Among the affinity-ranked candidates, pick the lowest current endpoint score from the fresh
    ledger. The set is already the affinity top-k, so this spreads a burst by fresh load without
    breaking affinity. Dual-active staggers only among the highest live weighted hits in the gate.
    """
    best_match = 0.0
    scored = [] if ctx.stagger_preference is not None else None
    best: tuple[Instance, Endpoint, float] | None = None
    for cand in candidates:
        if ctx.is_instance_circuit_open(cand[0]):
            continue
        found = find_available_instance_endpoint(ctx, *cand, role=role)
        if found is None:
            continue
        instance, endpoint = found
        if not matches_engine_type(instance, required_engine_type):
            continue
        if not matches_dispatch_capability(instance, required_dispatch_capability):
            continue
        try:
            instance_role = PDRole(instance.role)
        except ValueError:
            instance_role = PDRole.ROLE_U
        if instance_role != role:
            continue
        try:
            score = LoadBalancePolicy.calculate_endpoint_score(
                instance,
                endpoint,
                role=role,
                instance_score_weight=ctx.endpoint_instance_score_weight,
            )
        except Exception as e:
            logger.warning(
                "Failed to score affinity candidate instance_id=%s endpoint_id=%s: %s",
                cand[0],
                cand[1],
                e,
            )
            continue
        if scored is not None:
            matched = matched_tokens_map.get(cand, 0.0) if matched_tokens_map else 0.0
            if matched < best_match:
                continue
            if matched > best_match:
                best_match = matched
                scored.clear()
            scored.append(EndpointCandidate(instance, endpoint, score))
            continue
        if best is None:
            best = (instance, endpoint, score)
        elif score < best[2]:
            best = (instance, endpoint, score)
    if scored is not None:
        return ctx.select_staggered(scored)
    return best


def select_lightest_dynamic_bucket_candidate(
    ctx: ArbitrationContext,
    candidates: list[tuple[int, int]],
    role: PDRole,
    required_engine_type: str | None = None,
    excluded: set[tuple[int, int]] | None = None,
    required_dispatch_capability: str | None = None,
) -> tuple[Instance, Endpoint, float] | None:
    """Pick the lowest active-token endpoint within the worker-selected bucket."""
    scored = [] if ctx.stagger_preference is not None else None
    best: tuple[Instance, Endpoint, float] | None = None
    best_key: tuple[float, int, int] | None = None
    for instance_id, endpoint_id in candidates:
        if excluded is not None and (instance_id, endpoint_id) in excluded:
            continue
        if ctx.is_instance_circuit_open(instance_id):
            continue
        found = find_available_instance_endpoint(ctx, instance_id, endpoint_id, role)
        if found is None:
            continue
        instance, endpoint = found
        if not matches_engine_type(instance, required_engine_type):
            continue
        if not matches_dispatch_capability(instance, required_dispatch_capability):
            continue
        try:
            instance_role = PDRole(instance.role)
        except ValueError:
            instance_role = PDRole.ROLE_U
        if instance_role != role:
            continue
        score = endpoint.workload.active_tokens
        if scored is not None:
            scored.append(EndpointCandidate(instance, endpoint, score))
            continue
        candidate_key = (score, instance.id, endpoint.id)
        if best_key is None or candidate_key < best_key:
            best = (instance, endpoint, score)
            best_key = candidate_key
    if scored is not None:
        return ctx.select_staggered(scored)
    return best


def should_scan_global_load_balance(ctx: ArbitrationContext, candidate_policy: str | None) -> bool:
    """Return True when candidates were selected by load-balance semantics."""
    if candidate_policy == CANDIDATE_POLICY_LOAD_BALANCE:
        return True
    if candidate_policy in KNOWN_CANDIDATE_POLICIES:
        return False
    if candidate_policy is not None:
        logger.warning(
            "Unknown allocate candidate_policy=%s; falling back to scheduler_type",
            candidate_policy,
        )
    return ctx.is_load_balance_scheduler


def select_authoritative_allocate_candidate(
    ctx: ArbitrationContext,
    candidate: tuple[int, int],
    candidates: list[tuple[int, int]],
    role: PDRole,
    candidate_policy: str | None,
    affinity_candidates: list[tuple[int, int, float]] | None = None,
    prefill_load_scale: float | None = None,
    load_weight: float | None = None,
    required_engine_type: str | None = None,
    excluded: set[tuple[int, int]] | None = None,
    required_dispatch_capability: str | None = None,
    req_id: str | None = None,
    matched_tokens_map: dict[tuple[int, int], float] | None = None,
) -> tuple[Instance, Endpoint, float] | None:
    """
    Select the allocation target from a fresh workload view (the slow / re-rank path).

    Load-balance scans all endpoints. KV-cache affinity in unified mode re-ranks EVERY reported
    endpoint by ``prefill_load_scale*prefill_cost + load_weight*fresh_load``; older affinity callers
    without per-endpoint prefill_cost fall back to "least-loaded among the ranked alternates". Other
    policies keep the proposed endpoint. ``excluded`` (pairs this CAS round already rejected) is
    forwarded to every branch that scans beyond ``candidates`` (which the caller already filters).

    ``req_id`` is only used for log correlation (worker's ``scheduled`` line).
    """
    stagger = ctx.supports_staggered_selection(candidate_policy)
    if should_scan_global_load_balance(ctx, candidate_policy):
        selected = select_global_load_balance_candidate(
            ctx,
            role,
            required_engine_type,
            excluded=excluded,
            required_dispatch_capability=required_dispatch_capability,
            req_id=req_id,
        )
        if selected is not None or stagger:
            return selected
    if candidate_policy == CANDIDATE_POLICY_KV_CACHE_AFFINITY:
        if affinity_candidates:
            selected = select_affinity_global(
                ctx,
                affinity_candidates,
                role,
                prefill_load_scale,
                load_weight,
                required_engine_type,
                excluded=excluded,
                required_dispatch_capability=required_dispatch_capability,
                req_id=req_id,
            )
            if selected is not None or stagger:
                return selected
        elif stagger or len(candidates) > 1:
            if stagger and excluded:
                candidates = [pair for pair in candidates if pair not in excluded]
            selected = select_lowest_load_among_candidates(
                ctx, candidates, role, required_engine_type, required_dispatch_capability, matched_tokens_map
            )
            if selected is not None or stagger:
                return selected
    if candidate_policy == CANDIDATE_POLICY_DYNAMIC_BUCKET:
        selected = select_lightest_dynamic_bucket_candidate(
            ctx,
            candidates,
            role,
            required_engine_type,
            excluded=excluded,
            required_dispatch_capability=required_dispatch_capability,
        )
        if selected is not None or stagger:
            return selected
    return select_valid_candidate(ctx, candidate, role, required_engine_type, required_dispatch_capability)
