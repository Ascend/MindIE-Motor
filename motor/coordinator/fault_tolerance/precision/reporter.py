# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Orchestrate check -> scheduler-global streak -> probe+alarm (async, non-blocking)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from opentelemetry import context as otel_context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.trace.status import Status, StatusCode

from motor.common.logger import get_logger
from motor.common.utils.consecutive_counter import ConsecutiveCounter
from motor.coordinator.fault_tolerance.alarm.base import AlarmAction, AlarmContext
from motor.coordinator.fault_tolerance.precision.checker import PrecisionChecker
from motor.coordinator.fault_tolerance.precision.sample_controller import (
    DecodeSample,
    PDGroupKey,
)

if TYPE_CHECKING:
    from typing import Any

_LOCAL_ACTION_LABEL = "local-test-token"

logger = get_logger(__name__)


class PrecisionReporter:
    def __init__(
        self,
        checker: PrecisionChecker,
        action: AlarmAction,
        *,
        threshold: int,
        clear_threshold: int = 10,
        scheduler_client: Any | None = None,
    ) -> None:
        self._checker = checker
        self._action = action
        self._threshold = threshold
        self._clear_threshold = clear_threshold
        self._scheduler_client = scheduler_client
        # Local fallback when scheduler_client is None (unit tests only).
        self._local_counter = ConsecutiveCounter(threshold)
        self._local_normal_counter = ConsecutiveCounter(clear_threshold)
        self._local_raise_probing: dict[PDGroupKey, bool] = {}
        self._local_clear_probing: dict[PDGroupKey, bool] = {}
        self._local_alarm_active: dict[PDGroupKey, bool] = {}
        self._local_alarm_moi: dict[PDGroupKey, str] = {}
        self._probe_locks: dict[PDGroupKey, asyncio.Lock] = {}

    @property
    def _counter(self) -> ConsecutiveCounter:
        """Backward compat for tests using local fallback."""
        return self._local_counter

    def _lock(self, key: PDGroupKey) -> asyncio.Lock:
        if key not in self._probe_locks:
            self._probe_locks[key] = asyncio.Lock()
        return self._probe_locks[key]

    async def handle(self, sample: "DecodeSample") -> None:
        key: PDGroupKey = (sample.p_instance_id, sample.d_instance_id)
        lock = self._lock(key)
        clear_action: tuple[PDGroupKey, int, dict, str | None, str | None] | None = None
        raise_action: tuple[PDGroupKey, int, dict, str | None] | None = None
        async with lock:
            model = (sample.extra or {}).get("model") or None
            result = await self._checker.check(
                sample.prompt_token_ids,
                sample.output_token_ids,
                sample.logprobs,
                topk_logprobs=sample.topk_logprobs or None,
                model=model,
            )

            streak = await self._record_streak(key, result.has_issue, check_valid=result.valid)
            if streak is None:
                logger.warning(
                    "PrecisionReporter: streak record failed pd_group=(%s,%s), skip",
                    key[0],
                    key[1],
                )
                return
            if streak.skip:
                logger.debug(
                    "PrecisionReporter: probing active pd_group=(%s,%s), skip",
                    key[0],
                    key[1],
                )
                return

            if result.has_issue and result.valid:
                logger.debug(
                    "PrecisionReporter: issue detected pd_group=(%s,%s) consecutive=%s",
                    key[0],
                    key[1],
                    streak.consecutive,
                )
                self._trace_precision_anomaly(
                    sample=sample,
                    key=key,
                    result=result,
                    consecutive=streak.consecutive,
                    threshold_hit=streak.threshold_hit,
                )
            elif result.valid and not result.has_issue:
                logger.debug(
                    "PrecisionReporter: check ok pd_group=(%s,%s) consecutive=%s",
                    key[0],
                    key[1],
                    streak.consecutive,
                )

            if streak.clear_threshold_hit:
                extra = dict(sample.extra or {})
                extra.setdefault("model", extra.get("model") or "")
                clear_action = (
                    key,
                    streak.consecutive,
                    extra,
                    streak.action_token,
                    streak.alarm_moi,
                )
            elif streak.threshold_hit:
                extra = dict(sample.extra or {})
                extra.setdefault("d_infer_base_url", extra.get("d_infer_base_url") or "")
                extra.setdefault("model", extra.get("model") or "")
                raise_action = (key, streak.consecutive, extra, streak.action_token)

        if clear_action:
            action_key, issue_count, extra, action_token, alarm_moi = clear_action
            asyncio.create_task(
                self._run_action(
                    key=action_key,
                    issue_count=issue_count,
                    extra=extra,
                    action_token=action_token,
                    action="clear",
                    alarm_moi=alarm_moi,
                ),
                name=f"precision-clear-{action_key}",
            )
            return

        if raise_action:
            action_key, issue_count, extra, action_token = raise_action
            logger.warning(
                "PrecisionReporter: threshold reached pd_group=(%s,%s) count=%s, launch action",
                action_key[0],
                action_key[1],
                issue_count,
            )
            asyncio.create_task(
                self._run_action(
                    key=action_key,
                    issue_count=issue_count,
                    extra=extra,
                    action_token=action_token,
                    action="raise",
                ),
                name=f"precision-action-{action_key}",
            )

    async def _record_streak(self, key: PDGroupKey, has_issue: bool, *, check_valid: bool):
        from motor.coordinator.fault_tolerance.precision.streak_result import (
            PrecisionStreakResult,
        )

        if self._scheduler_client is not None:
            return await self._scheduler_client.record_precision_result(
                key,
                has_issue,
                self._threshold,
                clear_threshold=self._clear_threshold,
                check_valid=check_valid,
            )

        if self._local_raise_probing.get(key) or self._local_clear_probing.get(key):
            consecutive = self._local_normal_counter.get_count(key)
            if not self._local_alarm_active.get(key):
                consecutive = self._local_counter.get_count(key)
            return PrecisionStreakResult(skip=True, consecutive=consecutive)

        if not check_valid:
            consecutive = self._local_normal_counter.get_count(key)
            if not self._local_alarm_active.get(key):
                consecutive = self._local_counter.get_count(key)
            return PrecisionStreakResult(consecutive=consecutive)

        if self._local_alarm_active.get(key):
            if has_issue:
                await self._local_normal_counter.reset(key)
                return PrecisionStreakResult(consecutive=0)
            clear_hit = await self._local_normal_counter.record(key, True)
            if clear_hit:
                self._local_clear_probing[key] = True
                return PrecisionStreakResult(
                    clear_threshold_hit=True,
                    consecutive=self._local_normal_counter.get_count(key),
                    action_token=_LOCAL_ACTION_LABEL,
                    alarm_moi=self._local_alarm_moi.get(key),
                )
            return PrecisionStreakResult(
                consecutive=self._local_normal_counter.get_count(key),
            )

        threshold_hit = await self._local_counter.record(key, has_issue)
        if threshold_hit:
            self._local_raise_probing[key] = True
            return PrecisionStreakResult(
                threshold_hit=True,
                consecutive=self._local_counter.get_count(key),
                action_token=_LOCAL_ACTION_LABEL,
            )
        return PrecisionStreakResult(
            consecutive=self._local_counter.get_count(key),
        )

    @staticmethod
    def _trace_precision_anomaly(
        *,
        sample: DecodeSample,
        key: PDGroupKey,
        result: Any,
        consecutive: int,
        threshold_hit: bool,
    ) -> None:
        """Create a child span under the originating request's trace to record a
        precision anomaly detection event.

        When *sample* carries W3C trace headers, they are used to establish
        parent context so the anomaly span appears under the original inference
        trace in Tempo/Grafana.  When no external trace context is available
        (e.g. the client did not send a ``traceparent`` header), the current
        OTEL context is used as a fallback so the span is still recorded.
        """
        from motor.coordinator.tracer.tracing import TracerManager

        tracer = TracerManager().tracer
        if not tracer:
            return

        if sample.trace_headers:
            propagator = TraceContextTextMapPropagator()
            parent_ctx = propagator.extract(sample.trace_headers)
        else:
            parent_ctx = otel_context.get_current()

        span_name = "PrecisionAnomaly"
        with tracer.start_as_current_span(span_name, context=parent_ctx) as span:
            span.set_attribute("precision.has_issue", True)
            span.set_attribute("precision.issue_type", getattr(result, "issue_type", 0) or 0)
            span.set_attribute("precision.p_instance_id", str(key[0]) if key[0] is not None else "")
            span.set_attribute("precision.d_instance_id", str(key[1]))
            span.set_attribute("precision.req_id", sample.req_id)
            span.set_attribute("precision.consecutive_count", consecutive)
            span.set_attribute("precision.threshold_hit", threshold_hit)
            span.set_attribute("precision.prompt_token_count", len(sample.prompt_token_ids))
            span.set_attribute("precision.output_token_count", len(sample.output_token_ids))
            if sample.request_structure:
                span.set_attribute("precision.request_structure", sample.request_structure)
            if sample.output_structure:
                span.set_attribute("precision.output_structure", sample.output_structure)
            span.set_status(Status(StatusCode.ERROR, "Precision anomaly detected"))
            span.add_event(
                "Precision anomaly detected",
                attributes={
                    "precision.has_issue": True,
                    "precision.issue_type": getattr(result, "issue_type", 0) or 0,
                    "precision.consecutive_count": consecutive,
                    "precision.threshold_hit": threshold_hit,
                },
            )

    async def _run_action(
        self,
        *,
        key: PDGroupKey,
        issue_count: int,
        extra: dict,
        action_token: str | None,
        action: str = "raise",
        alarm_moi: str | None = None,
    ) -> None:
        outcome_success = False
        outcome_moi = alarm_moi or ""
        auto_recovery_cleared = False
        try:
            ctx = AlarmContext(
                p_instance_id=key[0],
                d_instance_id=key[1],
                issue_count=issue_count,
                extra=extra,
                action=action,
                alarm_moi=alarm_moi,
            )
            outcome = await self._action.execute(ctx)
            outcome_success = outcome.success
            outcome_moi = outcome.moi or outcome_moi
            auto_recovery_cleared = outcome.auto_recovery_cleared
        except Exception as e:
            logger.warning("PrecisionReporter: action failed pd_group=%s action=%s: %s", key, action, e)
        finally:
            if self._scheduler_client is not None and action_token:
                finished = await self._scheduler_client.finish_precision_action(
                    key,
                    action_token,
                    action_type=action,
                    success=outcome_success,
                    alarm_moi=outcome_moi if action == "raise" else None,
                    auto_recovery_cleared=auto_recovery_cleared,
                )
                if not finished:
                    logger.warning(
                        "PrecisionReporter: finish_precision_action failed pd_group=%s action=%s",
                        key,
                        action,
                    )
            else:
                lock = self._lock(key)
                async with lock:
                    if action == "clear":
                        self._local_clear_probing[key] = False
                        if outcome_success:
                            self._local_alarm_active.pop(key, None)
                            self._local_alarm_moi.pop(key, None)
                            await self._local_normal_counter.reset(key)
                        else:
                            await self._local_normal_counter.reset(key)
                    else:
                        self._local_raise_probing[key] = False
                        if outcome_success and auto_recovery_cleared:
                            self._local_alarm_active.pop(key, None)
                            self._local_alarm_moi.pop(key, None)
                            await self._local_counter.reset(key)
                            await self._local_normal_counter.reset(key)
                        elif outcome_success:
                            self._local_alarm_active[key] = True
                            if outcome_moi:
                                self._local_alarm_moi[key] = outcome_moi
                            await self._local_counter.reset(key)
                            await self._local_normal_counter.reset(key)
                        else:
                            await self._local_counter.reset(key)
                            await self._local_normal_counter.reset(key)
            logger.info(
                "PrecisionReporter: action finished pd_group=(%s,%s) action=%s success=%s",
                key[0],
                key[1],
                action,
                outcome_success,
            )
