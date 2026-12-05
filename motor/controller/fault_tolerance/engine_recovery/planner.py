# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Recovery admission, initial planning and failure handoff decisions."""

from __future__ import annotations

from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING

from motor.common.resources.instance import Instance, ReadOnlyInstance
from motor.config.controller import ControllerConfig, FaultToleranceConfig
from motor.controller.fault_tolerance.engine_recovery.contracts import (
    FailurePolicy,
    GateSnapshot,
    RecoveryAdvice,
    RecoveryContext,
    RecoveryPlan,
    RecoveryResult,
    RecoverySource,
)
from motor.controller.fault_tolerance.fault_types import (
    FaultLevel,
    RecoveryCause,
    SpecialFaultCode,
    classify_recovery_cause,
)

if TYPE_CHECKING:
    from motor.controller.fault_tolerance.strategy.base import StrategyBase


class _RecoveryScene(str, Enum):
    ALL_REMOVED = "all_removed"
    UNAVAILABLE = "unavailable"
    ALL_UNHEALTHY = "all_unhealthy"
    COLLECTION_COMPLETE = "collection_complete"
    COLLECTION_TIMEOUT = "collection_timeout"
    COLLECTING = "collecting"
    NO_ENGINE_FAULT = "no_engine_fault"


def _classify_recovery_scene(context: RecoveryContext, actions_available: bool) -> _RecoveryScene:
    """Resolve overlapping evidence in policy order, without selecting a strategy."""
    if context.all_dp_removed:
        return _RecoveryScene.ALL_REMOVED
    if not actions_available:
        return _RecoveryScene.UNAVAILABLE
    if context.all_dp_unhealthy:
        return _RecoveryScene.ALL_UNHEALTHY
    if context.collection_complete:
        return _RecoveryScene.COLLECTION_COMPLETE
    if context.collection_timed_out or context.hardware_wait_timed_out:
        return _RecoveryScene.COLLECTION_TIMEOUT
    if context.engine_fault_observed or context.hardware_fault_observed:
        return _RecoveryScene.COLLECTING
    return _RecoveryScene.NO_ENGINE_FAULT


def scale_down_gate(config, instance) -> GateSnapshot:
    """Use registered NodeManager capabilities; never parse engine configuration here."""
    reasons = []
    if not config.enable_fault_tolerance or not config.enable_dp_scale_down:
        return GateSnapshot(allowed=False, reason_codes=["FEATURE_DISABLED"])
    capability = instance.ft_capability
    requirements = (
        (capability.enabled, "ENGINE_FT_REQUIRED"),
        (capability.external_lb, "EXTERNAL_LB_REQUIRED"),
        (capability.scale_down_supported, "ENGINE_SCALE_DOWN_UNSUPPORTED"),
    )
    reasons.extend(reason for allowed, reason in requirements if not allowed)
    return GateSnapshot(allowed=not reasons, reason_codes=reasons)


def engine_recovery_eligible(
    instance: Instance | ReadOnlyInstance | None,
    runtime: dict,
    *,
    recovery_ready: bool,
    engine_fault_observed: bool,
    separated: bool = False,
) -> bool:
    """Serving loss alone must not disable engine recovery; NM loss still does."""
    from motor.common.resources import InsStatus
    from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase

    if instance is None or separated or runtime.get("reconfiguration_dispatched"):
        return False
    if runtime.get("phase") in {FtPhase.RECONFIGURING.value, FtPhase.WARMING_UP.value, FtPhase.RELAUNCHING.value}:
        return False
    retired = set(runtime.get("dead_committed") or [])
    if instance.status == InsStatus.ACTIVE:
        return bool(instance.is_all_endpoints_heartbeat_fresh(ignored_endpoint_ids=retired))
    return bool(
        instance.status == InsStatus.INACTIVE
        and recovery_ready
        and engine_fault_observed
        and instance.is_have_one_endpoint_abnormal(retired)
        and instance.is_all_endpoints_heartbeat_fresh(ignored_endpoint_ids=retired)
    )


def fast_recovery_gate(config: FaultToleranceConfig, instance: Instance | ReadOnlyInstance) -> GateSnapshot:
    """Retry requires engine FT, without inheriting scale-down capability gates."""
    if not config.enable_fault_tolerance or not config.enable_fast_recovery:
        return GateSnapshot(allowed=False, reason_codes=["FEATURE_DISABLED"])
    reasons = [] if instance.ft_capability.enabled else ["ENGINE_FT_REQUIRED"]
    return GateSnapshot(allowed=not reasons, reason_codes=reasons)


def fast_recovery_policy(config: ControllerConfig, context: RecoveryContext) -> type[StrategyBase] | None:
    from motor.controller.fault_tolerance.strategy.engine_ft.fast_recovery import (
        GenericFastRecoveryStrategy,
        HbmUceRecoveryStrategy,
        TokenReinferenceStrategy,
    )

    ft = config.fault_tolerance_config
    if not ft.enable_fault_tolerance or not ft.enable_fast_recovery or not context.fast_recovery_allowed:
        return None
    if context.hardware_fault_observed or context.recovery_hardware_severe:
        return None
    policies = {
        RecoveryCause.HBM: (HbmUceRecoveryStrategy, ft.enable_hbm_uce_recovery),
        RecoveryCause.TOKEN_REINFERENCE: (TokenReinferenceStrategy, ft.enable_token_reinference),
        RecoveryCause.SOFTWARE: (GenericFastRecoveryStrategy, ft.enable_no_fault_code_recovery),
    }
    strategy, enabled = policies[classify_recovery_cause(context.hardware_fault_codes)]
    return strategy if enabled else None


def build_native_plan(
    context: RecoveryContext,
    generated_strategy: type[StrategyBase] | None,
    fault_level: FaultLevel,
    *,
    recover_engine_fault: bool = False,
) -> type[StrategyBase] | None:
    """Complete native disposition without re-entering fast recovery or shrink collection."""
    from motor.controller.fault_tolerance.strategy import InstanceReconfigurationStrategy

    if fault_level <= FaultLevel.L1:
        return None
    if generated_strategy is not None and not generated_strategy.runs_under_recovery_owner:
        if (
            generated_strategy.recovery_action == "RELAUNCH"
            and context.hardware_fault_observed
            and context.engine_recovery_eligible
        ):
            return (
                InstanceReconfigurationStrategy
                if context.engine_fault_observed
                or (fault_level > FaultLevel.L2 and context.fault_scheduling == "external-force-pod-failed")
                else None
            )
        return generated_strategy
    motor_reclaims = context.fault_scheduling == "external-force-pod-failed"
    if fault_level > FaultLevel.L2:
        # Isolation remains sufficient only when the external scheduler owns hardware eviction.
        return InstanceReconfigurationStrategy if motor_reclaims else None
    return (
        InstanceReconfigurationStrategy
        if context.engine_fault_observed and (recover_engine_fault or motor_reclaims)
        else None
    )


def build_recovery_plan(
    config: ControllerConfig,
    context: RecoveryContext,
    generated_strategy: type[StrategyBase] | None,
    fault_level: FaultLevel,
    *,
    scale_down_allowed: bool = True,
) -> RecoveryPlan:
    """Preserve native priority, then fast recovery, shrink, and full-instance fallback."""
    from motor.controller.fault_tolerance.strategy import (
        DpScaleDownStrategy,
        EngineFastRecoveryStrategy,
        NmSuicideStrategy,
    )
    from motor.controller.fault_tolerance.engine_recovery.runner import EngineRecoveryStrategy

    source = RecoverySource(context.source)
    ft = config.fault_tolerance_config
    recovery_enabled = ft.enable_fault_tolerance and (
        ft.enable_fast_recovery or (ft.enable_dp_scale_down and scale_down_allowed)
    )
    has_fault = context.engine_fault_observed or context.hardware_fault_observed
    fallback = build_native_plan(context, generated_strategy, fault_level, recover_engine_fault=recovery_enabled)

    def plan(strategy: type[StrategyBase] | None, context: RecoveryContext = context) -> RecoveryPlan:
        return RecoveryPlan(source, strategy, context, fallback)

    if (
        not context.engine_recovery_eligible
        and generated_strategy is not None
        and issubclass(generated_strategy, EngineFastRecoveryStrategy)
    ):
        return plan(None)
    if recovery_enabled and generated_strategy is NmSuicideStrategy:
        return plan(generated_strategy)
    # Native handoff takes precedence over retired-only evidence when recovery is enabled.
    if recovery_enabled and not context.engine_recovery_eligible:
        return plan((generated_strategy or fallback) if has_fault else generated_strategy)
    if context.already_removed_fault_keys and not has_fault:
        return plan(None)
    if not context.engine_recovery_eligible:
        return plan(
            build_native_plan(context, generated_strategy, fault_level, recover_engine_fault=True)
            if has_fault
            else fallback
        )
    if context.hardware_fault_observed and (
        not context.hardware_mapping_complete or not context.hardware_affected_ranks
    ):
        return plan(generated_strategy or fallback)
    if not recovery_enabled:
        return plan(fallback)
    fast = fast_recovery_policy(config, context) if not context.all_dp_removed else None
    shrink = scale_down_allowed and ft.enable_dp_scale_down

    scene_strategies = {
        _RecoveryScene.ALL_REMOVED: fallback,
        _RecoveryScene.UNAVAILABLE: fallback,
        _RecoveryScene.ALL_UNHEALTHY: fast or fallback,
        _RecoveryScene.COLLECTION_COMPLETE: DpScaleDownStrategy
        if shrink and context.pending_removed_ranks
        else fallback,
        _RecoveryScene.COLLECTION_TIMEOUT: fallback,
        _RecoveryScene.COLLECTING: EngineRecoveryStrategy,
        _RecoveryScene.NO_ENGINE_FAULT: None if fault_level <= FaultLevel.L2 else generated_strategy or fallback,
    }
    scene = _classify_recovery_scene(context, actions_available=bool(fast or shrink))
    selected = scene_strategies[scene]
    if scene == _RecoveryScene.COLLECTION_COMPLETE and selected is DpScaleDownStrategy:
        return plan(selected, replace(context, fallback_strategy=fallback.__name__ if fallback else ""))
    return plan(selected)


def build_failure_plan(
    result: RecoveryResult,
    config: ControllerConfig,
    context: RecoveryContext,
    *,
    generated_strategy: type[StrategyBase] | None = None,
    fault_level: FaultLevel = FaultLevel.L2,
    fault_code: int = 0,
) -> type[StrategyBase] | None:
    """Plan from behavioral results after the previous owner and cleanup have returned."""
    from motor.controller.fault_tolerance.strategy import (
        EngineRelaunchStrategy,
        InstanceReconfigurationStrategy,
        NmSuicideStrategy,
        ScaleP2DStrategy,
    )

    if result.requires_reconfiguration and fault_level <= FaultLevel.L1:
        return InstanceReconfigurationStrategy
    if fault_level <= FaultLevel.L1:
        return None

    if fault_code in {int(SpecialFaultCode.ENGINE_DEAD), int(SpecialFaultCode.ENGINE_UNHEALTHY)}:
        # FM may retain the fault after a Pod/rank disappears from the live topology.
        context = replace(context, engine_fault_observed=True)
    native = build_native_plan(context, generated_strategy, fault_level, recover_engine_fault=True)
    if native is None and result.requires_reconfiguration and fault_level <= FaultLevel.L2:
        native = InstanceReconfigurationStrategy

    preparation_handoffs = {
        RecoveryAdvice.RECONFIGURE: InstanceReconfigurationStrategy,
        RecoveryAdvice.STOP_INSTANCE: NmSuicideStrategy,
        RecoveryAdvice.SCALE_P2D: ScaleP2DStrategy,
    }
    failure_strategies = {
        FailurePolicy.NATIVE: EngineRelaunchStrategy if config.fault_tolerance_config.enable_engine_relaunch else None,
        FailurePolicy.PREPARATION: preparation_handoffs.get(result.advice) or native,
        FailurePolicy.IN_PLACE: native,
        FailurePolicy.FAST_RECOVERY: native,
        FailurePolicy.RELAUNCH: InstanceReconfigurationStrategy,
        FailurePolicy.RECONFIGURATION: generated_strategy
        if context.hardware_fault_observed and fault_level >= FaultLevel.L4
        else None,
    }
    return failure_strategies[result.failure_policy]
