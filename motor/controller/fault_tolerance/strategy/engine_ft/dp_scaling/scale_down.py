# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""DP scale-down strategy."""

import concurrent.futures
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient
from motor.common.logger import get_logger
from motor.common.resources.instance import AgentCapability
from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, FtRuntime, get_ft_runtime_store
from motor.controller.fault_tolerance.strategy.engine_ft.dp_scaling.base import (
    _EngineFtStrategyBase,
    _NodeManagerFtGroup,
    _build_node_manager_groups,
    _engine_http_url,
    _fanout_node_managers,
    _get_instance,
    _iter_raw_endpoints,
    _query_via_node_managers,
)
from motor.controller.fault_tolerance.strategy.engine_ft.dp_scaling.context import ScaleDownContext
from motor.controller.fault_tolerance.strategy.engine_ft.dp_scaling.topology import TopologyResolver
from motor.controller.fault_tolerance.engine_recovery.serving import ServingOverlay

# Planner loads concrete strategies only inside decision functions.
from motor.controller.fault_tolerance.engine_recovery.planner import (  # pylint: disable=cyclic-import
    scale_down_gate,
)
from motor.controller.fault_tolerance.engine_recovery.contracts import (
    FailurePolicy,
    GateSnapshot,
    SoftwareFaultEvidence,
)

logger = get_logger(__name__)


# External requests already inside the engine are left to finish after serving
# withdrawal and before workers are killed. Killing peers while any DP rank still
# runs a forward leaves survivors' NPUs in an aicore error state.
_USER_RECOVER_INFLIGHT_DRAIN_TIMEOUT_SEC = 300.0
_USER_RECOVER_INFLIGHT_POLL_SEC = 1.0
_USER_RECOVER_INFLIGHT_METRICS_TIMEOUT_SEC = 3.0
# Consecutive all-idle polls required, so a request the Coordinator dispatched
# just before withdrawal cannot slip in between two reads.
_USER_RECOVER_INFLIGHT_IDLE_POLLS = 3
# After the last request finishes, DP ranks keep running dummy forwards until
# the next DP state sync (every 32 steps) ends the wave.
_USER_RECOVER_IDLE_SETTLE_SEC = 10.0
_INFLIGHT_METRICS = ("vllm:num_requests_running", "vllm:num_requests_waiting")


class DpScaleDownStrategy(_EngineFtStrategyBase):
    """Apply one cumulative DP rank removal round to every surviving engine."""

    recovery_action = "SCALE_DOWN"
    failure_policy = FailurePolicy.IN_PLACE
    runs_under_recovery_owner = True
    requires_recovery_preparation = True

    def __init__(self) -> None:
        super().__init__()
        self.context_provider: Callable[[], ScaleDownContext] | None = None
        self.evidence_provider: Callable[[], SoftwareFaultEvidence] | None = None
        self.readiness_deadline = None
        self._guard_renew_at = 0.0
        self._prepare_released = False
        self.restart_instance = False
        self._cancellation_reason: str | None = None

    @property
    def scale_down_context(self) -> ScaleDownContext:
        if not isinstance(self._strategy_context, ScaleDownContext):
            raise RuntimeError("scale-down fault context is not bound")
        return self._strategy_context

    def evaluate_update(self, context: ScaleDownContext) -> None:
        initial = self.strategy_context
        if not self.mutation_started or self.event.is_set() or not isinstance(initial, ScaleDownContext):
            return
        new_dead = set(context.pending_removed_ranks) - set(initial.pending_removed_ranks)
        new_keys = (set(context.fault_keys) - set(context.l1_hardware_fault_keys)) - (
            set(initial.fault_keys) - set(initial.l1_hardware_fault_keys)
        )
        new_versions = bool(initial.hardware_evidence_versions) and (
            set(context.hardware_evidence_versions) - set(initial.hardware_evidence_versions)
        )
        if new_dead or new_keys or new_versions:
            self._cancellation_reason = (
                "scale-down cancelled: new DEAD ranks=%s, hardware fault keys=%s, hardware versions=%s"
                % (sorted(new_dead), sorted(new_keys), sorted(new_versions or ()))
            )
            self.invalidated = True
            self.stop()

    def execute(self, instance_id: int) -> None:
        config = self.ft_config
        scale_down_config = config.dp_scale_down_config
        context = self.scale_down_context
        store = get_ft_runtime_store()
        instance = _get_instance(instance_id)
        if instance is None:
            self._finish(True, "instance not found")
            return
        gate = self._gate(config, instance)
        if not gate.allowed:
            self._finish(True, "scale-down gate rejected: %s" % ",".join(gate.reason_codes))
            return
        self.readiness_deadline = context.readiness_deadline or (
            time.monotonic() + config.fault_collection_timeout_seconds
        )
        previous_runtime = store.get_or_create(instance_id)
        logger.info(
            "Instance %d recovery decision evidence: stage=scale_down_selected, recovery_id=%s, context=%s",
            instance_id,
            self.recovery_id,
            context,
        )
        context_ranks = set(context.pending_removed_ranks)
        if context_ranks and context_ranks.issubset(set(previous_runtime.dead_committed)):
            if previous_runtime.phase == FtPhase.SCALED_DOWN_RUNNING:
                self._finish(False)
                return
            self._finish(True, "duplicate scale-down fault arrived outside scaled-down running state")
            return
        request_id = "scale-down-%s" % uuid.uuid4().hex
        runtime = self._transition(
            instance_id,
            phase=FtPhase.WAITING_ENGINE_FAULT,
            request_id=request_id,
            fallback_strategy=context.fallback_strategy,
            last_error=None,
        )
        try:
            original_dp_ranks = TopologyResolver.original_dp_ranks(instance)
        except ValueError as e:
            self._fail(runtime, str(e))
            return
        runtime = self._transition(instance_id, original_dp_ranks=original_dp_ranks)

        pending_candidates = context_ranks
        invalid_candidates = pending_candidates - set(original_dp_ranks)
        if invalid_candidates:
            self._fail(
                runtime,
                "fault context contains invalid DP ranks: %s" % sorted(invalid_candidates),
            )
            return
        previous_dead = set(runtime.dead_committed)
        dead_ranks = previous_dead | pending_candidates
        pending = sorted(dead_ranks - previous_dead)
        endpoints = list(instance.get_all_endpoints(include_headless=False))
        survivors = [ep for ep in endpoints if ep.id not in dead_ranks]
        try:
            groups = _build_node_manager_groups(instance, dead_ranks)
        except RuntimeError as e:
            self._fail(runtime, str(e))
            return
        survivor_groups = [group for group in groups if group.survivor_endpoint_ids]
        runtime = self._transition(instance_id, pending_removed_ranks=pending)
        if not survivors:
            self._fail(runtime, "no surviving rank")
            return
        if not pending:
            self._fail(runtime, "no new removable rank")
            return
        committed = False
        timeout = scale_down_config.request_timeout_sec
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(groups))
        try:
            try:
                self._renew_guard(groups, request_id, config, executor, deadline=self.readiness_deadline)
            except Exception as e:
                self._fail(runtime, "failed to guard NodeManager FT transaction: %s" % e)
                return
            ready_plan = self._wait_until_apply_ready(runtime, instance, dead_ranks, groups, config, executor)
            if ready_plan is None:
                return
            runtime, groups, survivor_groups, survivors = ready_plan
            self.bind_context(replace(self.scale_down_context, pending_removed_ranks=tuple(sorted(dead_ranks))))
            try:
                withdrawn = ServingOverlay.pause_for_recovery(instance)
            except Exception as e:
                self._fail(runtime, "failed to confirm serving withdrawal before scale-down: %s" % e)
                return
            if not withdrawn:
                self._fail(runtime, "failed to confirm serving withdrawal before scale-down")
                return
            # vLLM elects the minimum surviving rank as the new DP master. The
            # DP store port remains a NodeManager-local engine detail and still
            # uses the stored endpoint id. Identity-preserving engines keep
            # original DP ranks, so scale-down must send those stored ids.
            new_master = min(survivors, key=lambda ep: ep.id)
            scale_down_fields = {
                "phase": FtPhase.SCALING_DOWN,
                "serving_published": False,
            }
            if getattr(config, "enable_dp_scale_up", False):
                scale_down_fields["dp_master_rank"] = int(new_master.id)
                scale_down_fields["dp_master_ip"] = str(new_master.ip)
                # Incremental: only ranks newly dead since the last shrink.
                # Survivors keep original ids, so after rank 0 the next
                # shrink must send [1..15].
                removed_for_engine = sorted(int(x) for x in (dead_ranks - previous_dead))
            else:
                removed_for_engine = sorted(int(x) for x in dead_ranks)
            runtime = self._transition(instance_id, **scale_down_fields)
            logger.info(
                "Instance %d: engine scale-down removed_dp_ranks=%s stored_dead=%s",
                instance_id,
                removed_for_engine,
                sorted(dead_ranks),
            )
            params = {
                "removed_dp_ranks": removed_for_engine,
                "dp_master_ip": new_master.ip,
                "dp_master_rank": new_master.id,
            }
            deadline = self._apply_scale_down(runtime, dead_ranks, groups, survivor_groups, params, config, executor)
            if deadline is None:
                return
            completed_runtime = self._wait_scale_down_result(
                runtime, groups, survivor_groups, config, deadline, executor
            )
            if completed_runtime is None:
                return
            runtime = completed_runtime
            if not self._commit_scale_down(runtime, groups, dead_ranks, new_master.id, config, deadline, executor):
                return
            committed = True
            self._after_scale_down_commit(runtime, instance, context, original_dp_ranks, dead_ranks, new_master, config)
        finally:
            try:
                if not committed:
                    try:
                        self._finalize_node_managers(groups, dead_ranks, request_id, False, None, timeout, executor)
                    except Exception as error:
                        self.cleanup_failed = True
                        self._fail(runtime, "NodeManager cleanup failed: %s" % error)
            finally:
                executor.shutdown(wait=True)

    def _apply_scale_down(
        self,
        runtime: FtRuntime,
        dead_ranks: set[int],
        groups: list[_NodeManagerFtGroup],
        survivor_groups: list[_NodeManagerFtGroup],
        params: dict[str, Any],
        config: Any,
        executor: concurrent.futures.ThreadPoolExecutor,
    ) -> float | None:
        """Dispatch apply and return the shared execution deadline, or mark failure."""
        instance_id, request_id = runtime.instance_id, runtime.request_id
        scale_down_config = config.dp_scale_down_config
        timeout = scale_down_config.request_timeout_sec
        if self.event.is_set():
            self._fail(runtime, self._cancellation_reason or "scale-down cancelled before apply")
            return None
        if self.evidence_provider is not None:
            self.consumed_evidence = {
                key: observed
                for key, observed in self.evidence_provider().items()
                if observed[1].engine_status != 1 or observed[1].engine_id in dead_ranks
            }
        deadline = time.monotonic() + scale_down_config.execution_deadline_sec
        self._transition(instance_id, stage="applying")
        try:
            self._renew_guard(groups, request_id, config, executor, deadline=deadline)
            if self.event.is_set():
                self._fail(runtime, self._cancellation_reason or "scale-down cancelled during pre-apply guard renewal")
                return None
            apply_timeout = self._remaining_timeout(deadline, timeout)
            self.mutation_started = True
            self._apply_via_node_managers(survivor_groups, params, request_id, apply_timeout, executor=executor)
        except Exception as e:
            self._fail(runtime, "scale-down apply failed: %s" % e)
            return None
        return deadline

    def _wait_scale_down_result(
        self,
        runtime: FtRuntime,
        groups: list[_NodeManagerFtGroup],
        survivor_groups: list[_NodeManagerFtGroup],
        config: Any,
        deadline: float,
        executor: concurrent.futures.ThreadPoolExecutor,
    ) -> FtRuntime | None:
        """Poll engine completion under the same owner, guard and deadline."""
        instance_id, request_id = runtime.instance_id, runtime.request_id
        scale_down_config = config.dp_scale_down_config
        timeout = scale_down_config.request_timeout_sec
        self._transition(instance_id, stage="polling")
        while not self.event.is_set() and time.monotonic() < deadline:
            try:
                self._renew_guard(groups, request_id, config, executor, deadline=deadline)
                survivor_statuses = _query_via_node_managers(
                    survivor_groups, self._remaining_timeout(deadline, timeout), executor
                )
            except Exception as e:
                self._fail(runtime, "scale-down status query failed: %s" % e)
                return None
            # Recheck ownership after the engine query returns.
            runtime = self._transition(instance_id)
            if self.event.is_set():
                break
            outcome, failed_status = self._scale_down_outcome(
                survivor_statuses,
                wait_for_store_migration=bool(getattr(config, "enable_dp_scale_up", False)),
            )
            if outcome == "failed":
                self._fail(
                    runtime,
                    self._status_failure("surviving engine reported scale-down failure", failed_status),
                )
                return None
            if outcome == "succeeded":
                return runtime
            self.event.wait(min(scale_down_config.poll_interval_sec, max(0.0, deadline - time.monotonic())))
        self._fail(
            runtime,
            (self._cancellation_reason or "scale-down cancelled by stop request")
            if self.event.is_set()
            else "DP scale-down recovery deadline exceeded",
        )
        return None

    def _commit_scale_down(
        self,
        runtime: FtRuntime,
        groups: list[_NodeManagerFtGroup],
        dead_ranks: set[int],
        new_master_rank: int,
        config: Any,
        deadline: float,
        executor: concurrent.futures.ThreadPoolExecutor,
    ) -> bool:
        """Commit NodeManagers and confirm cancellation/deadline before accepting it."""
        request_id = runtime.request_id
        timeout = config.dp_scale_down_config.request_timeout_sec
        if self.event.is_set() or time.monotonic() >= deadline:
            self._fail(
                runtime,
                (self._cancellation_reason or "scale-down cancelled before commit")
                if self.event.is_set()
                else "scale-down deadline exceeded before commit",
            )
            return False
        try:
            self._finalize_node_managers(
                groups,
                dead_ranks,
                request_id,
                True,
                new_master_rank,
                self._remaining_timeout(deadline, timeout),
                executor,
            )
        except Exception as e:
            self._fail(runtime, "failed to commit NodeManager FT transaction: %s" % e)
            return False
        if time.monotonic() > deadline or self.event.is_set():
            self._fail(
                runtime,
                (self._cancellation_reason or "scale-down cancelled during commit")
                if self.event.is_set()
                else "scale-down deadline exceeded during commit",
            )
            return False
        return True

    def _after_scale_down_commit(
        self,
        runtime: FtRuntime,
        instance: Any,
        context: ScaleDownContext,
        original_dp_ranks: list[int],
        dead_ranks: set[int],
        new_master: Any,
        config: Any,
    ) -> None:
        """Publish the committed scale-down. Scale-up is a separate strategy."""
        instance_id, request_id = runtime.instance_id, runtime.request_id
        # ``context`` / ``config`` stay in the signature for the existing caller.
        # Recycle and scale-up are not done here.
        del context, config
        self._transition(
            instance_id,
            dead_committed=sorted(dead_ranks),
            pending_removed_ranks=[],
            phase=FtPhase.POST_SCALE_CLEANUP,
        )
        self._transition(instance_id, phase=FtPhase.SCALED_DOWN_RUNNING)
        try:
            published = ServingOverlay.publish(instance, cancelled=self.event.is_set)
        except Exception as e:
            published = False
            publication_error = "ServingOverlay publication pending: %s" % e
        else:
            publication_error = None if published else "ServingOverlay publication pending"
        self._transition(
            instance_id,
            serving_published=published,
            last_error=publication_error,
        )
        surviving_ids = sorted(set(int(x) for x in original_dp_ranks) - set(int(x) for x in dead_ranks))
        log_args = (
            self.name,
            instance_id,
            request_id,
            sorted(dead_ranks),
            surviving_ids,
            new_master.id,
        )
        if published:
            logger.info(
                "%s succeeded: instance_id=%d, request_id=%s, removed_dp_ranks=%s, "
                "surviving_dp_ranks=%s, new_master_rank=%d",
                *log_args,
            )
        else:
            logger.warning(
                "%s committed but serving publication is pending: instance_id=%d, request_id=%s, "
                "removed_dp_ranks=%s, surviving_dp_ranks=%s, new_master_rank=%d",
                *log_args,
            )
        self._transition(instance_id, stage="completed" if published else "publication_pending")
        self._finish(False)

    def _wait_until_apply_ready(
        self,
        runtime: Any,
        instance: Any,
        dead_ranks: set[int],
        groups: list[Any],
        config: Any,
        executor: Any,
    ) -> (
        tuple[
            Any,
            list[Any],
            list[Any],
            list[Any],
        ]
        | None
    ):
        scale_down_config = config.dp_scale_down_config
        deadline = self.readiness_deadline
        self._transition(runtime.instance_id, stage="readiness")
        while not self.event.is_set() and time.monotonic() < deadline:
            if self.context_provider is not None:
                latest = self.context_provider()
                reported_dead = set(latest.pending_removed_ranks)
                if reported_dead - dead_ranks:
                    dead_ranks.update(reported_dead)
                    runtime = self._transition(
                        runtime.instance_id, pending_removed_ranks=sorted(dead_ranks - set(runtime.dead_committed))
                    )
                if latest.hardware_fault_observed and (
                    not latest.hardware_mapping_complete or set(latest.hardware_affected_ranks) - dead_ranks
                ):
                    self.invalidated = True
                    self._fail(runtime, "hardware evidence invalidated scale-down preparation")
                    return None
                self.bind_context(replace(latest, pending_removed_ranks=tuple(sorted(dead_ranks))))
                groups = _build_node_manager_groups(instance, dead_ranks)
            survivor_groups = [group for group in groups if group.survivor_endpoint_ids]
            try:
                self._renew_guard(groups, runtime.request_id, config, executor, deadline=deadline)
                statuses = _query_via_node_managers(
                    survivor_groups, self._remaining_timeout(deadline, scale_down_config.request_timeout_sec), executor
                )
            except Exception as e:
                self._fail(runtime, "pre-scale-down status query failed: %s" % e)
                return None
            # Recheck ownership after the engine query returns.
            runtime = self._transition(runtime.instance_id)
            newly_dead = {
                rank for rank, status in statuses.items() if status.get("status") == "dead" and rank not in dead_ranks
            }
            if newly_dead:
                dead_ranks.update(newly_dead)
                runtime = self._transition(
                    runtime.instance_id,
                    pending_removed_ranks=sorted(dead_ranks - set(runtime.dead_committed)),
                )
            survivors = [
                endpoint
                for endpoint in instance.get_all_endpoints(include_headless=False)
                if endpoint.id not in dead_ranks
            ]
            if not survivors:
                self._fail(runtime, "no surviving rank")
                return None
            if newly_dead:
                try:
                    groups = _build_node_manager_groups(instance, dead_ranks)
                except RuntimeError as e:
                    self._fail(runtime, str(e))
                    return None
                survivor_groups = [group for group in groups if group.survivor_endpoint_ids]
                logger.info(
                    "Instance %d adds newly DEAD ranks %s before scale-down apply",
                    runtime.instance_id,
                    sorted(newly_dead),
                )
            survivor_statuses = {rank: status for rank, status in statuses.items() if rank not in dead_ranks}
            readiness, failed_status = self._apply_readiness(survivor_statuses)
            if readiness == "failed":
                self._fail(
                    runtime,
                    self._status_failure("surviving engine is not eligible for scale-down", failed_status),
                )
                return None
            # A failed collective makes this a domain-level fault.  vLLM
            # accepts FT commands only while the engine is unhealthy, so all
            # surviving ranks must first observe the fault.
            if readiness == "ready":
                return runtime, groups, survivor_groups, survivors
            runtime = self._transition(runtime.instance_id, phase=FtPhase.WAITING_ENGINE_FAULT)
            self.event.wait(min(scale_down_config.poll_interval_sec, max(0.0, deadline - time.monotonic())))
        self._fail(
            runtime,
            "scale-down preparation cancelled by stop request"
            if self.event.is_set()
            else "surviving engine did not become apply-ready before deadline",
        )
        return None

    def run_problem_pod_recover(
        self,
        instance_id: int,
        original_dp_ranks: list[int],
        expanded_ranks: set[int],
        target_dp_size: int,
        config: Any,
    ) -> bool:
        """Withdraw, drain, and kill problem-Pod workers, then wait for native scale-down.

        1. Withdraw the instance from Coordinator so new external requests stop.
        2. Drain requests already inside the engine.
        3. Before the kill, every still-live marked rank must be HEALTHY.
           Anything else requests one whole-instance restart and does not kill.
        4. SIGKILL ``VLLM::Worker`` on the problem Pods.
        5. Wait until native ``DpScaleDownStrategy`` commits those ranks.

        Recycle and scale-up belong to ``DpScaleUpStrategy``. This method does
        not call ``execute()`` and does not occupy the strategy slot, so the
        native scale-down plan can commit while the wait is in progress.
        """
        try:
            original = sorted(set(original_dp_ranks))
            expanded = set(expanded_ranks)
            if target_dp_size < 1 or target_dp_size != len(original) - len(expanded):
                logger.error(
                    "elastic pod recover invalid cut: target_dp=%s original=%s expanded=%s",
                    target_dp_size,
                    original,
                    sorted(expanded),
                )
                return False
            if set(original) & expanded != expanded:
                logger.error(
                    "problem-pod recover expanded=%s not subset of original=%s",
                    sorted(expanded),
                    original,
                )
                return False

            instance = _get_instance(instance_id)
            if instance is None:
                logger.error("instance %d disappeared before kill-worker", instance_id)
                return False

            ServingOverlay.hold(instance_id)
            try:
                if not self._withdraw_kill_and_wait_scale_down(instance_id, instance, original, expanded, config):
                    return False
            finally:
                # Once native scale-down commits, the FT phase governs the serving view.
                ServingOverlay.release(instance_id)
            logger.info(
                "Instance %d: native scale-down committed ranks=%s; scale-up waits for its own strategy",
                instance_id,
                sorted(expanded),
            )
            return True
        finally:
            self._release_kill_prepare(False)

    def _wait_native_scale_down(self, instance_id: int, expanded_ranks: set[int], config: Any) -> bool:
        """Block until native FT has committed ``expanded_ranks`` as dead."""
        scale_down_config = config.dp_scale_down_config
        wait_sec = float(getattr(scale_down_config, "execution_deadline_sec", 30.0) or 30.0)
        wait_sec = max(wait_sec, 600.0)
        poll = float(getattr(scale_down_config, "poll_interval_sec", 1.0) or 1.0)
        deadline = time.monotonic() + wait_sec
        store = get_ft_runtime_store()
        logger.info(
            "Instance %d: waiting up to %.0fs for native scale-down of ranks=%s",
            instance_id,
            wait_sec,
            sorted(expanded_ranks),
        )
        while not self.event.is_set() and time.monotonic() < deadline:
            runtime = store.get(instance_id)
            if runtime is not None:
                phase = runtime.get("phase")
                dead = set(runtime.get("dead_committed") or [])
                if (
                    phase
                    in (
                        FtPhase.SCALED_DOWN_RUNNING.value,
                        FtPhase.WARMING_UP.value,
                    )
                    and expanded_ranks <= dead
                ):
                    logger.info(
                        "Instance %d: native scale-down committed ranks=%s phase=%s",
                        instance_id,
                        sorted(expanded_ranks),
                        phase,
                    )
                    return True
            self.event.wait(poll)
        return False

    def _probe_endpoint_ft_status(self, ep: Any, timeout: float) -> dict[str, Any] | None:
        """GET engine ``/v1/fault_tolerance/status`` for one endpoint."""
        import json
        import urllib.request

        url = _engine_http_url(ep, "/v1/fault_tolerance/status")
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=max(2.0, float(timeout))) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return None
        engines = payload.get("engines") if isinstance(payload, dict) else None
        if not isinstance(engines, list) or not engines:
            return None
        want = int(ep.id)
        chosen = None
        for eng in engines:
            if not isinstance(eng, dict):
                continue
            rank = eng.get("dp_rank", eng.get("id"))
            try:
                if int(rank) == want:
                    chosen = eng
                    break
            except (TypeError, ValueError):
                continue
        if chosen is None:
            return None
        return {
            "id": int(ep.id),
            "dp_rank": int(chosen.get("dp_rank", want)),
            "status": str(chosen.get("status") or ""),
            "ft_state": chosen.get("ft_state"),
        }

    def _release_kill_prepare(self, restart: bool = False) -> None:
        """Drop the prepare latch. ``restart`` asks for one whole-instance restart."""
        if getattr(self, "_prepare_released", False):
            return
        self._prepare_released = True
        if restart:
            self.restart_instance = True
        release = getattr(self, "release_kill_prepare", None)
        if callable(release):
            release(restart)

    def _marked_ranks_healthy(self, instance: Any, ranks: set[int]) -> bool:
        """True when every still-live rank about to be killed reports HEALTHY."""
        by_id: dict[int, Any] = {}
        for endpoint in _iter_raw_endpoints(instance):
            by_id[int(endpoint.id)] = endpoint
        for rank in sorted(ranks):
            endpoint = by_id.get(rank)
            if endpoint is None:
                return False
            info = self._probe_endpoint_ft_status(endpoint, 3.0)
            if not info or info.get("status") != "healthy":
                return False
            if info.get("ft_state") in ("failed", "recovering"):
                return False
        return True

    def _withdraw_kill_and_wait_scale_down(
        self,
        instance_id: int,
        instance: Any,
        original: list[int],
        expanded: set[int],
        config: Any,
    ) -> bool:
        """Withdraw serving, drain, kill the problem-Pod workers, wait for native scale-down."""
        store = get_ft_runtime_store()
        try:
            withdrawn = ServingOverlay.withdraw(instance)
        except Exception as e:
            logger.error("Instance %d: serving withdraw failed: %s", instance_id, e)
            store.transition(instance_id, last_error="serving withdraw failed: %s" % e)
            return False
        if not withdrawn:
            logger.error("Instance %d: serving withdraw was not accepted", instance_id)
            store.transition(instance_id, last_error="serving withdraw was not accepted")
            return False
        logger.info(
            "Instance %d: serving withdrawn; waiting for in-flight requests to finish (timeout %.0fs)",
            instance_id,
            _USER_RECOVER_INFLIGHT_DRAIN_TIMEOUT_SEC,
        )
        if self._drain_inflight_requests(instance):
            logger.info("Instance %d: recover stopped during in-flight drain", instance_id)
            return False

        runtime_now = store.get(instance_id) or {}
        already_dead = {int(rank) for rank in (runtime_now.get("dead_committed") or [])}
        marked = {int(rank) for rank in expanded} - already_dead
        if marked and not self._marked_ranks_healthy(instance, marked):
            logger.error(
                "Instance %d: marked ranks %s were not healthy before kill; requesting instance restart",
                instance_id,
                sorted(marked),
            )
            store.transition(instance_id, last_error="marked ranks not healthy before kill")
            self._release_kill_prepare(True)
            return False

        try:
            store.transition(
                instance_id,
                original_dp_ranks=original,
                pending_removed_ranks=sorted(expanded),
                last_error=None,
            )
            self._kill_problem_pod_workers(instance, expanded)
        except Exception as e:
            logger.error("kill-worker problem-pod recover failed for instance %d: %s", instance_id, e)
            store.transition(
                instance_id,
                last_error="kill-worker failed: %s" % e,
            )
            self._release_kill_prepare(True)
            return False
        # The prepare latch must drop before the wait, so the scale-down plan can commit.
        self._release_kill_prepare(False)
        logger.info(
            "Instance %d: killed problem-pod workers ranks=%s; waiting for native FT scale-down without a survivor probe",
            instance_id,
            sorted(expanded),
        )

        if not self._wait_native_scale_down(instance_id, expanded, config):
            store.transition(
                instance_id,
                last_error="native FT scale-down did not finish after kill-worker",
            )
            logger.error(
                "Instance %d: timed out waiting for native scale-down of ranks=%s",
                instance_id,
                sorted(expanded),
            )
            return False
        return True

    def _drain_inflight_requests(self, instance: Any) -> bool:
        """Wait until no rank has running or waiting requests. True when recover was stopped.

        Ranks already in ``dead_committed`` are omitted. Their ``/metrics`` cannot
        answer, and ``-1`` would otherwise stay busy until the drain timeout.
        Ranks in ``pending_removed_ranks`` are still polled; those workers are alive.

        On timeout recovery continues anyway: serving is already withdrawn and
        cannot be republished outside ``WARMING_UP``.
        """
        instance_id = getattr(instance, "id", -1)
        runtime = get_ft_runtime_store().get(instance_id) or {}
        dead = {int(rank) for rank in (runtime.get("dead_committed") or [])}
        endpoints = [endpoint for endpoint in _iter_raw_endpoints(instance) if int(endpoint.id) not in dead]
        if dead:
            logger.info(
                "Instance %d: in-flight drain skips dead_committed ranks %s",
                instance_id,
                sorted(dead),
            )
        deadline = time.monotonic() + _USER_RECOVER_INFLIGHT_DRAIN_TIMEOUT_SEC
        next_log = 0.0
        idle_polls = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(len(endpoints), 32))) as pool:
            while True:
                counts = dict(
                    zip(
                        (int(ep.id) for ep in endpoints),
                        pool.map(self._read_inflight_requests, endpoints),
                    )
                )
                busy = {rank: n for rank, n in counts.items() if n != 0}
                idle_polls = idle_polls + 1 if not busy else 0
                if idle_polls >= _USER_RECOVER_INFLIGHT_IDLE_POLLS:
                    logger.info(
                        "Instance %d: all %d ranks idle; settling %.0fs for DP wave end",
                        instance_id,
                        len(endpoints),
                        _USER_RECOVER_IDLE_SETTLE_SEC,
                    )
                    return self.event.wait(_USER_RECOVER_IDLE_SETTLE_SEC)
                now = time.monotonic()
                if now >= deadline:
                    logger.warning(
                        "Instance %d: in-flight drain timed out after %.0fs; busy ranks "
                        "(-1 = metrics unreadable): %s; continuing recover",
                        instance_id,
                        _USER_RECOVER_INFLIGHT_DRAIN_TIMEOUT_SEC,
                        busy,
                    )
                    return False
                if busy and now >= next_log:
                    logger.info(
                        "Instance %d: waiting for in-flight requests; busy ranks (-1 = metrics unreadable): %s",
                        instance_id,
                        busy,
                    )
                    next_log = now + 10.0
                if self.event.wait(_USER_RECOVER_INFLIGHT_POLL_SEC):
                    return True

    @staticmethod
    def _read_inflight_requests(ep: Any) -> int:
        """Running + waiting requests from one rank's ``/metrics``; -1 if unreadable."""
        import urllib.request

        url = _engine_http_url(ep, "/metrics")
        try:
            with urllib.request.urlopen(url, timeout=_USER_RECOVER_INFLIGHT_METRICS_TIMEOUT_SEC) as resp:
                text = resp.read().decode("utf-8", "replace")
        except Exception:
            return -1
        total = 0.0
        found = False
        for line in text.splitlines():
            name = line.split("{", 1)[0].split(" ", 1)[0]
            if name in _INFLIGHT_METRICS:
                try:
                    total += float(line.rsplit(" ", 1)[1])
                except (IndexError, ValueError):
                    return -1
                found = True
        return int(total) if found else -1

    def _kill_problem_pod_workers(self, instance: Any, expanded_ranks: set[int]) -> None:
        """Fan out kill-workers to NodeManagers that own the problem-Pod ranks."""
        scale_down_config = self.ft_config.dp_scale_down_config
        timeout = float(getattr(scale_down_config, "request_timeout_sec", 30.0) or 30.0)
        by_ip: dict[str, list[int]] = {}
        for endpoint in _iter_raw_endpoints(instance):
            if endpoint.id not in expanded_ranks:
                continue
            by_ip.setdefault(endpoint.ip, []).append(int(endpoint.id))
        if not by_ip:
            raise RuntimeError("no endpoints for expanded ranks %s" % sorted(expanded_ranks))
        managers = {nm.pod_ip: nm for nm in instance.get_node_managers()}
        missing = sorted(set(by_ip) - set(managers))
        if missing:
            raise RuntimeError("no NodeManager for problem-pod IPs %s" % missing)
        for pod_ip, endpoint_ids in sorted(by_ip.items()):
            result = NodeManagerApiClient.kill_engine_workers(
                managers[pod_ip],
                sorted(endpoint_ids),
                timeout,
            )
            logger.info(
                "kill-workers on %s endpoints=%s result=%s",
                pod_ip,
                sorted(endpoint_ids),
                result,
            )

    @staticmethod
    def _apply_via_node_managers(groups, params, request_id, timeout, instruction="scale_down", executor=None):
        requests = _fanout_node_managers(
            groups,
            lambda group: NodeManagerApiClient.apply_engine_ft_instructions(
                group.node_manager,
                list(group.survivor_endpoint_ids),
                instruction,
                params,
                request_id,
                timeout,
            ),
            executor,
        )
        for _, future in requests:
            future.result()

    @staticmethod
    def _guard_node_managers(groups, request_id, lease_sec, timeout, executor=None):
        requests = _fanout_node_managers(
            groups,
            lambda group: NodeManagerApiClient.guard_engine_ft(
                group.node_manager,
                request_id,
                lease_sec,
                timeout,
            ),
            executor,
        )
        for _, future in requests:
            future.result()

    @staticmethod
    def _finalize_node_managers(groups, dead_ranks, request_id, commit, dp_master_rank, timeout, executor=None):
        first_error = None
        requests = _fanout_node_managers(
            groups,
            lambda group: NodeManagerApiClient.finalize_engine_ft(
                group.node_manager,
                request_id,
                [endpoint_id for endpoint_id in group.local_endpoint_ids if endpoint_id in dead_ranks],
                commit,
                dp_master_rank,
                timeout,
            ),
            executor,
        )
        for group, future in requests:
            try:
                future.result()
            except Exception as error:
                logger.error(
                    "Failed to %s NodeManager FT transaction at %s: %s",
                    "commit" if commit else "abort",
                    group.node_manager.pod_ip,
                    error,
                )
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error

    @staticmethod
    def _guard_lease_sec(config) -> float:
        scale_down_config = config.dp_scale_down_config
        # Keep the existing NodeManager 300s limit; longer transactions renew the same owner.
        return min(
            300.0,
            max(
                3 * (scale_down_config.request_timeout_sec + scale_down_config.poll_interval_sec),
                getattr(config, "fault_collection_timeout_seconds", 60.0)
                + scale_down_config.execution_deadline_sec
                + 4 * scale_down_config.request_timeout_sec
                + 5.0,
            ),
        )

    @staticmethod
    def _apply_readiness(statuses: dict[int, dict]) -> tuple[str, dict | None]:
        """Classify whether survivors can accept an external scale-down."""
        return DpScaleDownStrategy._classify_statuses(
            statuses,
            success_states={("unhealthy", None)},
            waiting_states={("healthy", None), ("unhealthy", "recovering")},
            success_outcome="ready",
        )

    @staticmethod
    def _scale_down_outcome(
        statuses: dict[int, dict],
        *,
        wait_for_store_migration: bool = False,
    ) -> tuple[str, dict | None]:
        """Classify the asynchronous scale-down result from survivors.

        With scale-up enabled, ``("healthy", "recovering")`` means EngineCore
        finished but the frontend is still migrating its coordination store
        after the DP master was removed. Ordinary scale-down treats that state
        as a failure, matching the previous classifier.
        """
        waiting_states = {("unhealthy", None), ("unhealthy", "recovering")}
        if wait_for_store_migration:
            waiting_states.add(("healthy", "recovering"))
        return DpScaleDownStrategy._classify_statuses(
            statuses,
            success_states={("healthy", None)},
            waiting_states=waiting_states,
            success_outcome="succeeded",
        )

    @staticmethod
    def _classify_statuses(
        statuses: dict[int, dict],
        success_states: set[tuple[str, str | None]],
        waiting_states: set[tuple[str, str | None]],
        success_outcome: str,
    ) -> tuple[str, dict | None]:
        if not statuses:
            return "failed", {"status": "missing"}
        waiting = False
        for status in statuses.values():
            state = (status.get("status"), status.get("ft_state"))
            if state in success_states:
                continue
            if state in waiting_states:
                waiting = True
                continue
            return "failed", status
        return ("waiting", None) if waiting else (success_outcome, None)

    @staticmethod
    def _status_failure(message: str, status: dict | None) -> str:
        if status is None:
            return message
        ft_error = status.get("ft_error")
        if ft_error:
            return "%s: %s" % (message, ft_error)
        return "%s: status=%s, ft_state=%s" % (
            message,
            status.get("status"),
            status.get("ft_state"),
        )

    @staticmethod
    def _gate(config, instance) -> GateSnapshot:
        gate = scale_down_gate(config, instance)
        if instance.supports_capability(AgentCapability.ENGINE_FT):
            return gate
        return GateSnapshot(allowed=False, reason_codes=[*gate.reason_codes, "AGENT_FT_UNSUPPORTED"])

    def _transition(self, instance_id: int, **changes: Any) -> FtRuntime:
        return get_ft_runtime_store().transition(instance_id, expected_recovery_id=self.recovery_id or None, **changes)

    def _renew_guard(self, groups, request_id, config, executor, *, deadline: float | None = None) -> None:
        if time.monotonic() < getattr(self, "_guard_renew_at", 0.0):
            return
        lease = self._guard_lease_sec(config)
        timeout = config.dp_scale_down_config.request_timeout_sec
        if deadline is not None:
            timeout = self._remaining_timeout(deadline, timeout)
        self._guard_node_managers(groups, request_id, lease, timeout, executor)
        self._guard_renew_at = time.monotonic() + lease / 3

    def _fail(self, runtime: FtRuntime, error: str) -> None:
        current = get_ft_runtime_store().get(runtime.instance_id)
        if current is not None and current["stage"] == "failed" and current.get("last_error"):
            error = "%s; %s" % (current["last_error"], error)
        changes = {}
        if (
            not self.mutation_started
            and not self.cleanup_failed
            and current is not None
            and current["phase"] == FtPhase.SCALING_DOWN
        ):
            changes["phase"] = FtPhase.WAITING_ENGINE_FAULT
        self._transition(
            runtime.instance_id,
            stage="failed",
            reconfiguration_dispatched=False,
            last_error=error,
            **changes,
        )
        self._finish(True, error)
