# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Elastic DP scale-up. Separate from the scale-down strategy."""

import concurrent.futures
import threading
import time
from dataclasses import dataclass
from typing import Any

from motor.common.logger import get_logger
from motor.common.resources.instance import DEFAULT_ACTIVE_HEARTBEAT_TIMEOUT
from motor.controller.fault_tolerance.engine_recovery.contracts import FailurePolicy
from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, FtRuntime, get_ft_runtime_store
from motor.controller.fault_tolerance.engine_recovery.serving import ServingOverlay
from motor.controller.fault_tolerance.pod_lifecycle import PodLifecycle
from motor.controller.fault_tolerance.strategy.engine_ft.dp_scaling.base import (
    _EngineFtStrategyBase,
    _build_node_manager_groups,
    _engine_http_url,
    _get_instance,
    _iter_raw_endpoints,
    _query_via_node_managers,
)
from motor.controller.fault_tolerance.strategy.engine_ft.dp_scaling.topology import TopologyResolver
from motor.controller.fault_tolerance.strategy.reconfiguration import InstanceReconfigurationStrategy

logger = get_logger(__name__)

# Consecutive live-healthy survivor polls required before recycling empty shells.
_SURVIVOR_HEALTHY_STABLE_POLLS = 3
# Roster registration completes before the joiner process is ready to be joined.
# Hold the survivor notification for this long after gate-1.
_SCALE_REQUEST_DELAY_SEC = 10.0


@dataclass(frozen=True)
class _ScaleDispatch:
    """In-flight ``/scale_elastic_ep`` POSTs.

    The endpoint only answers once the whole transition has committed, and
    commit is driven by gates that run after the dispatch, so the responses
    must be collected at the very end instead of at send time.
    """

    pool: Any
    futures: dict


@dataclass(frozen=True)
class ScaleUpFollowUp:
    """Scale-up's own decision, made before the shared recovery path runs.

    ``hold`` means scale-up still owns this moment, so the shared path must not
    start a plan. ``strategy`` is submitted through the shared submit call.
    """

    hold: bool = False
    strategy: type | None = None
    release_scale_up_pending: bool = False
    release_reconfigure: bool = False


def decide_scale_up_follow_up(metadata: Any, phase: str | None, stage: str | None, instance_id: int) -> ScaleUpFollowUp:
    """Decide the scale-up-only cases. Anything else is left to the shared path."""
    if metadata.kill_prepare is True:
        return ScaleUpFollowUp(hold=True)
    if phase == FtPhase.WARMING_UP.value and stage != "failed" and metadata.recover_reconfigure is not True:
        logger.info("Instance %d: skip new recovery plan while WARMING_UP (scale-up in progress)", instance_id)
        return ScaleUpFollowUp(hold=True)
    if metadata.recover_reconfigure is True:
        return ScaleUpFollowUp(
            strategy=InstanceReconfigurationStrategy,
            release_scale_up_pending=True,
            release_reconfigure=True,
        )
    if metadata.scale_up_pending is True and phase == FtPhase.SCALED_DOWN_RUNNING.value:
        return ScaleUpFollowUp(strategy=DpScaleUpStrategy, release_scale_up_pending=True)
    return ScaleUpFollowUp()


class DpScaleUpStrategy(_EngineFtStrategyBase):
    """Restore one scaled-down instance to its original DP size.

    This is not a fault-collection owner. The strategy center submits it only
    after a recover-driven scale-down has committed, and runs it while the
    strategy slot is occupied so no other recovery plan starts.
    """

    recovery_action = "SCALE_UP"
    failure_policy = FailurePolicy.IN_PLACE
    runs_under_recovery_owner = False
    requires_recovery_preparation = False

    # One cluster-wide scale-up at a time.
    _SCALE_UP_LOCK = threading.Lock()

    def __init__(self) -> None:
        super().__init__()
        self._announced_initial_skip: set[int] | None = None
        self._announced_ft_wait: str | None = None
        self._announced_scale_status_unread: str | None = None

    def execute(self, instance_id: int) -> None:
        """Recycle empty shells and scale back to the stored original DP size."""
        self.mutation_started = True
        runtime = get_ft_runtime_store().get(instance_id) or {}
        original = [int(rank) for rank in (runtime.get("original_dp_ranks") or [])]
        dead = {int(rank) for rank in (runtime.get("dead_committed") or [])}
        self.run_scale_up_recovery(instance_id, original, dead, None)

    def _owned_transition(self, store, instance_id: int, **changes: Any) -> FtRuntime:
        return store.transition(instance_id, expected_recovery_id=self.recovery_id or None, **changes)

    def _fail(self, runtime: FtRuntime, error: str) -> None:
        self._owned_transition(
            get_ft_runtime_store(),
            runtime.instance_id,
            phase=FtPhase.RECONFIGURING if self.mutation_started else FtPhase.SCALED_DOWN_RUNNING,
            stage="failed",
            action="RECONFIGURE" if self.mutation_started else "SCALE_UP",
            reconfiguration_dispatched=False,
            last_error=error,
        )
        self._finish(True, error)

    def _trigger_scale_elastic_ep(
        self,
        instance: Any,
        target_dp_size: int,
        old_rank_ids: set[int],
        timeout: float,
        existing_dp_ranks: list[int] | None = None,
        data_parallel_master_rank: int | None = None,
    ) -> _ScaleDispatch:
        """Fan out ``/scale_elastic_ep`` to every old-rank endpoint (external_scale.py).

        Shrink and expand both require **all** ranks that participate in the
        current (pre-scale) world to receive the POST — not only survivors.
        Ranks being dropped on scale-down must still be included in
        ``old_rank_ids``. Joiners for scale-up are admitted by prepare once
        they start; they are listed in ``old_rank_ids`` only after they are
        registered endpoints.
        """
        import json as _json
        import urllib.request

        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        old_ids = {int(x) for x in old_rank_ids}
        targets = [ep for ep in _iter_raw_endpoints(instance) if int(ep.id) in old_ids and ep.ip in registered]
        if not targets:
            raise RuntimeError("no old-rank endpoints for scale_elastic_ep (wanted %s)" % sorted(old_ids))
        missing = old_ids - {int(ep.id) for ep in targets}
        if missing:
            logger.warning(
                "scale_elastic_ep: registered endpoints missing old ranks %s",
                sorted(missing),
            )

        payload = {
            "new_data_parallel_size": int(target_dp_size),
            "drain_timeout": int(max(30, min(timeout, 300))),
        }
        if existing_dp_ranks is not None:
            payload["existing_dp_ranks"] = [int(x) for x in existing_dp_ranks]
        if data_parallel_master_rank is not None:
            payload["data_parallel_master_rank"] = int(data_parallel_master_rank)
        body = _json.dumps(payload).encode()

        def _post(ep) -> str:
            url = _engine_http_url(ep, "/scale_elastic_ep")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=max(180.0, float(timeout))) as resp:
                return f"{ep.id}@{ep.ip}:{ep.business_port} -> {resp.status} {resp.read()[:200]!r}"

        logger.info(
            "DP elastic /scale_elastic_ep new_data_parallel_size=%s existing_dp_ranks=%s "
            "data_parallel_master_rank=%s on old_ranks %s",
            target_dp_size,
            payload.get("existing_dp_ranks"),
            payload.get("data_parallel_master_rank"),
            sorted(ep.id for ep in targets),
        )
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, len(targets)),
            thread_name_prefix="eep-scale",
        )
        return _ScaleDispatch(pool=pool, futures={pool.submit(_post, ep): ep for ep in targets})

    @staticmethod
    def _scale_dispatch_error(dispatch: _ScaleDispatch) -> str | None:
        """Return the first already-failed POST, so gates can abort early."""
        for fut, ep in dispatch.futures.items():
            if not fut.done():
                continue
            try:
                exc = fut.exception(timeout=0)
            except Exception:
                continue
            if exc is not None:
                return f"{ep.id}@{ep.ip}:{ep.business_port}: {exc}"
        return None

    @staticmethod
    def _drain_scale_elastic_ep(dispatch: _ScaleDispatch, timeout: float) -> None:
        """Collect the deferred ``/scale_elastic_ep`` responses and release the pool."""
        errors = []
        try:
            for fut in concurrent.futures.as_completed(list(dispatch.futures), timeout=max(1.0, float(timeout))):
                ep = dispatch.futures[fut]
                try:
                    logger.info("scale_elastic_ep ok: %s", fut.result())
                except Exception as e:
                    errors.append(f"{ep.id}@{ep.ip}:{ep.business_port}: {e}")
        except Exception as e:
            logger.warning("scale_elastic_ep responses not all collected: %s", e)
        finally:
            dispatch.pool.shutdown(wait=False)
        if errors:
            logger.error("scale_elastic_ep reported errors: %s", " | ".join(errors))

    def _survivor_hard_fault(self, instance: Any, survivor_rank_ids: set[int]) -> str | None:
        """Reason to abort scale-up when a survivor pod has failed.

        Joiners are not inspected. A zero heartbeat timestamp has not been
        observed yet. Engine ``recovering`` is normal during elastic scale and
        is not decided here.
        """
        if instance is None:
            return "instance disappeared"
        survivors = {int(rank) for rank in survivor_rank_ids}
        if not survivors:
            return None
        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        by_id: dict[int, Any] = {}
        for endpoint in _iter_raw_endpoints(instance):
            if getattr(endpoint, "headless", False):
                continue
            by_id[int(endpoint.id)] = endpoint
        now = time.time()
        for rank in sorted(survivors):
            endpoint = by_id.get(rank)
            if endpoint is None or endpoint.ip not in registered:
                return "survivor rank %s node manager gone" % rank
            if endpoint.hb_timestamp > 0 and not endpoint.is_alive(now, DEFAULT_ACTIVE_HEARTBEAT_TIMEOUT):
                return "survivor rank %s heartbeat timeout" % rank
        return None

    @staticmethod
    def _survivor_engine_failed(statuses: dict, survivor_rank_ids: set[int]) -> str | None:
        """Engine ``failed``/``dead`` on a survivor. ``recovering`` keeps waiting."""
        survivors = {int(rank) for rank in survivor_rank_ids}
        for rank in sorted(survivors):
            status = statuses.get(rank) or {}
            if not isinstance(status, dict):
                continue
            engine_status = str(status.get("status") or "")
            if engine_status in ("failed", "dead"):
                return "survivor rank %s engine status %s" % (rank, engine_status)
            if status.get("ft_state") == "failed":
                return "survivor rank %s ft_state failed" % rank
        return None

    def _roster_ranks_present(self, instance: Any, wanted_ranks: list[int]) -> tuple[bool, list[int], list[int]]:
        """Return (all_present, missing_ranks, not_normal_ranks) from live roster.

        Presence = joiner registered + hb. NORMAL is post-commit / often post-scale.
        ``not_normal`` is logged for diagnostics only.
        """
        from motor.common.resources.endpoint import EndpointStatus

        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        by_id: dict[int, Any] = {}
        for ep in _iter_raw_endpoints(instance):
            if ep.ip not in registered:
                continue
            by_id[int(ep.id)] = ep
        missing = [r for r in wanted_ranks if r not in by_id]
        not_normal = [r for r in wanted_ranks if r in by_id and by_id[r].status != EndpointStatus.NORMAL]
        return (not missing), missing, not_normal

    def _wait_joiner_ranks_present(
        self,
        instance_id: int,
        original_dp_ranks: list[int],
        survivor_rank_ids: set[int],
        config: Any,
        deadline: float,
    ) -> bool:
        """Gate 1: every joiner rank is on the roster, before the scale is sent.

        Registration is independent of the scale, so this cannot deadlock, and
        it keeps ``_wait_for_ready_ranks`` (300s, counted from prepare) from
        being spent on Pod recreation.

        Presence is the only joiner signal available before commit. A joiner
        launched with ``VLLM_ELASTIC_EP_SCALE_UP_LAUNCH`` skips warmup and
        parks in ``_wait_for_external_scale_commit``, so its ``/health`` stays
        refused by design and must never be used as a gate.
        """
        scale_down_config = config.dp_scale_down_config
        poll = float(getattr(scale_down_config, "poll_interval_sec", 1.0) or 1.0)
        original = [int(x) for x in original_dp_ranks]
        survivors = {int(x) for x in survivor_rank_ids}
        joiners = sorted(set(original) - survivors)
        if not joiners:
            logger.info("DP scale-up gate-1: no joiner ranks; skip presence wait")
            return True
        logger.info("DP scale-up gate-1: waiting for joiner ranks %s on the roster", joiners)
        announced = (tuple(joiners), ())

        while not self.event.is_set() and time.monotonic() < deadline:
            instance = _get_instance(instance_id)
            if instance is None:
                logger.error("instance disappeared while waiting for joiner present")
                return False
            fault = self._survivor_hard_fault(instance, survivors)
            if fault:
                logger.error("DP scale-up aborted: %s", fault)
                return False
            ok, missing, not_normal = self._roster_ranks_present(instance, original)
            if ok:
                logger.info(
                    "DP scale-up gate-1 satisfied: ranks %s present (not_normal=%s)",
                    original,
                    not_normal,
                )
                return True
            snapshot = (tuple(missing), tuple(not_normal))
            if snapshot != announced:
                logger.info(
                    "DP scale-up gate-1 pending present missing=%s not_normal=%s",
                    missing,
                    not_normal,
                )
                announced = snapshot
            self.event.wait(poll)
        logger.error("DP scale-up gate-1 timed out waiting for joiner presence")
        return False

    def _poll_is_scaling_status(self, ep: Any, timeout: float) -> dict:
        import json as _json
        import urllib.request

        url = _engine_http_url(ep, "/is_scaling_elastic_ep")
        req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=max(30.0, float(timeout))) as resp:
            return _json.loads(resp.read().decode("utf-8", "replace"))

    @staticmethod
    def _epoch_text(epoch: Any) -> str | None:
        if epoch in (None, ""):
            return None
        return str(epoch)

    def _read_scale_epoch(self, instance: Any, survivor_rank_ids: set[int], timeout: float) -> str | None:
        """Epoch visible before this round's POST. None when the engine has none yet."""
        wanted = {int(x) for x in survivor_rank_ids}
        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        candidates = sorted(
            (ep for ep in _iter_raw_endpoints(instance) if int(ep.id) in wanted and ep.ip in registered),
            key=lambda ep: int(ep.id),
        )
        if not candidates:
            return None
        try:
            status = self._poll_is_scaling_status(candidates[0], timeout)
        except Exception as e:
            logger.info("DP scale-up: scale epoch unread before POST: %s", e)
            return None
        if not isinstance(status, dict):
            return None
        return self._epoch_text(status.get("epoch"))

    def _this_round_scale_error(
        self,
        instance: Any,
        survivor_rank_ids: set[int],
        timeout: float,
        prior_epoch: str | None,
    ) -> str | None:
        """Failure text when this round's scaling status is already failed.

        A poll error is not a scale failure. Status still on the pre-POST epoch
        belongs to the previous round and stays ignored, as in gate-2.
        """
        wanted = {int(rank) for rank in survivor_rank_ids}
        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        candidates = sorted(
            (ep for ep in _iter_raw_endpoints(instance) if int(ep.id) in wanted and ep.ip in registered),
            key=lambda ep: int(ep.id),
        )
        if not candidates:
            return None
        try:
            status = self._poll_is_scaling_status(candidates[0], timeout)
        except Exception as exc:
            message = str(exc)
            if message != self._announced_scale_status_unread:
                logger.info("DP scale-up ready loop: scale status unread: %s", exc)
                self._announced_scale_status_unread = message
            return None
        self._announced_scale_status_unread = None
        if not isinstance(status, dict):
            return None
        epoch_text = self._epoch_text(status.get("epoch"))
        if epoch_text is None or epoch_text == prior_epoch:
            return None
        phase = str(status.get("phase") or "")
        if phase == "failed" or (phase == "completed" and status.get("error")):
            return "phase=%s epoch=%s error=%s" % (phase, epoch_text, status.get("error"))
        return None

    def _wait_elastic_preparing(
        self,
        instance: Any,
        survivor_rank_ids: set[int],
        config: Any,
        deadline: float,
        dispatch: _ScaleDispatch,
        prior_epoch: str | None = None,
    ) -> str | None:
        """Return once this round publishes its bootstrap, or the engine completes it.

        ``prepare()`` writes phase=preparing together with the bootstrap that
        carries this round's coord store port, and only then binds the joiner
        handshake server. This vLLM then commits and resumes its own scheduler,
        so phase=completed with no error is success as well.

        ``prior_epoch`` is read before ``/scale_elastic_ep``. The engine bumps
        epoch only when that POST is accepted, and the previous ``completed``
        stays visible until then. Status still carrying ``prior_epoch`` is not
        this round. A rejected scale for the new epoch returns immediately.
        """
        scale_down_config = config.dp_scale_down_config
        poll = float(getattr(scale_down_config, "poll_interval_sec", 1.0) or 1.0)
        req_timeout = float(getattr(scale_down_config, "request_timeout_sec", 30.0) or 30.0)
        wanted = {int(x) for x in survivor_rank_ids}
        accepted = ("preparing", "paused", "committing")
        logger.info(
            "DP scale-up gate-2: waiting for survivors %s to publish scale bootstrap or complete (prior epoch=%s)",
            sorted(wanted),
            prior_epoch,
        )
        announced_phase = None
        announced_error = None
        announced_stale = None
        while not self.event.is_set() and time.monotonic() < deadline:
            fault = self._survivor_hard_fault(instance, wanted)
            if fault:
                logger.error("DP scale-up aborted: %s", fault)
                return None
            failed = self._scale_dispatch_error(dispatch)
            if failed:
                logger.error("DP scale-up gate-2 aborted, scale_elastic_ep failed: %s", failed)
                return None
            registered = {nm.pod_ip for nm in instance.get_node_managers()}
            candidates = sorted(
                (ep for ep in _iter_raw_endpoints(instance) if int(ep.id) in wanted and ep.ip in registered),
                key=lambda ep: int(ep.id),
            )
            if candidates:
                ep = candidates[0]
                try:
                    status = self._poll_is_scaling_status(ep, req_timeout)
                    phase = str(status.get("phase") or "")
                    epoch_text = self._epoch_text(status.get("epoch"))
                    this_round = epoch_text is not None and epoch_text != prior_epoch
                    if not this_round:
                        stale = (phase or "-", epoch_text)
                        if stale != announced_stale:
                            logger.info(
                                "DP scale-up gate-2: ignoring scale status until the epoch changes "
                                "phase=%s epoch=%s prior=%s",
                                phase or "-",
                                epoch_text,
                                prior_epoch,
                            )
                            announced_stale = stale
                    elif phase == "failed" or (phase == "completed" and status.get("error")):
                        logger.error("DP scale-up gate-2: scale already failed: %s", status)
                        return None
                    elif phase == "completed" or phase in accepted:
                        logger.info(
                            "DP scale-up gate-2 satisfied: rank=%s phase=%s epoch=%s",
                            ep.id,
                            phase,
                            epoch_text,
                        )
                        return epoch_text
                    else:
                        snapshot = (ep.id, phase or "-", epoch_text)
                        if snapshot != announced_phase:
                            logger.info(
                                "DP scale-up gate-2 pending: rank=%s phase=%s epoch=%s",
                                ep.id,
                                phase or "-",
                                epoch_text,
                            )
                            announced_phase = snapshot
                    announced_error = None
                except Exception as e:
                    err = (ep.id, str(e))
                    if err != announced_error:
                        logger.info("is_scaling_elastic_ep poll failed on rank %s: %s", ep.id, e)
                        announced_error = err
            self.event.wait(poll)
            instance = _get_instance(getattr(instance, "id", None) or -1) or instance
        logger.error("DP scale-up gate-2 timed out waiting for scale bootstrap or completion")
        return None

    def _resume_elastic_ep(
        self,
        instance: Any,
        epoch: str,
        timeout: float,
        rank_ids: set[int] | None = None,
    ) -> None:
        """POST /resume_elastic_ep to the lowest survivor (scale-status owner)."""
        import json as _json
        import urllib.request

        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        wanted = {int(x) for x in rank_ids} if rank_ids else None
        candidates = sorted(
            (
                ep
                for ep in _iter_raw_endpoints(instance)
                if ep.ip in registered and (wanted is None or int(ep.id) in wanted)
            ),
            key=lambda ep: int(ep.id),
        )
        if not candidates:
            raise RuntimeError("no endpoints available for resume_elastic_ep")
        ep = candidates[0]
        body = _json.dumps({"epoch": epoch}).encode()
        url = _engine_http_url(ep, "/resume_elastic_ep")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(60.0, float(timeout))) as resp:
            payload = resp.read()[:300]
            logger.info(
                "resume_elastic_ep ok: %s@%s:%s -> %s %r",
                ep.id,
                ep.ip,
                ep.business_port,
                resp.status,
                payload,
            )

    def _auto_scale_up(
        self,
        instance_id: int,
        original_dp_ranks: list[int],
        config: Any,
        survivor_rank_ids: set[int] | None = None,
    ) -> bool:
        """After empty-shell recycle: joiners present → scale survivors → bootstrap or completed.

        ``/scale_elastic_ep`` is posted to **survivors only**: a joiner drives
        its own scaling state from ``VLLM_ELASTIC_EP_SCALE_UP_LAUNCH`` startup
        and never receives the request. The POST does not answer until the
        engine finishes commit, so it is dispatched without waiting while
        gate-2 polls status.

        Joiners are left to start as soon as they register. They park in the
        startup handshake until survivor rank 0 binds the handshake server
        inside ``prepare()``, which absorbs their startup cost instead of
        spending the 300s ``_wait_for_ready_ranks`` budget on it.

        Only one scale-up round runs in the cluster at a time. The round
        restores every dead rank of this instance back to ``original_dp_ranks``.
        On warmup success the Controller issues one Coordinator SET of the
        full restored topology. On failure the caller still dispatches
        whole-instance reconfiguration.
        """
        with self._SCALE_UP_LOCK:
            return self._auto_scale_up_locked(instance_id, original_dp_ranks, config, survivor_rank_ids)

    def _auto_scale_up_locked(
        self,
        instance_id: int,
        original_dp_ranks: list[int],
        config: Any,
        survivor_rank_ids: set[int] | None,
    ) -> bool:
        """Run scale-up while ``_SCALE_UP_LOCK`` is held."""
        store = get_ft_runtime_store()
        scale_down_config = config.dp_scale_down_config
        wait_sec = float(getattr(scale_down_config, "execution_deadline_sec", 30.0) or 30.0)
        wait_sec = max(wait_sec, 600.0)
        deadline = time.monotonic() + wait_sec
        req_timeout = float(getattr(scale_down_config, "request_timeout_sec", 30.0) or 30.0)
        original = [int(x) for x in original_dp_ranks]
        survivors = {int(x) for x in survivor_rank_ids} if survivor_rank_ids is not None else set(original)
        if not survivors:
            survivors = set(original)
        existing_dp_ranks = sorted(int(x) for x in survivors)
        recorded = store.get(instance_id) or {}
        recorded_rank = recorded.get("dp_master_rank")
        if recorded_rank is not None and int(recorded_rank) in survivors:
            data_parallel_master_rank = int(recorded_rank)
        else:
            data_parallel_master_rank = min(existing_dp_ranks)
        # Mark in-progress so soft-fault collection cannot reconfig mid scale-up.
        # serving_dp_ranks is the roster Coordinator may keep using until
        # publish_restored(). Joiners are not in it, and must not be written
        # into dead_committed (heartbeat ignores that list during warmup).
        self._owned_transition(
            store,
            instance_id,
            phase=FtPhase.WARMING_UP,
            serving_dp_ranks=sorted(survivors),
            last_error=None,
        )
        logger.info(
            "DP scale-up waiting up to %.0fs for ranks %s "
            "(gate-1 joiners present → scale survivors=%s → gate-2 bootstrap or completed)",
            wait_sec,
            original,
            sorted(survivors),
        )

        if not self._wait_joiner_ranks_present(instance_id, original, survivors, config, deadline):
            logger.error("DP scale-up gate-1 (joiner presence) timed out")
            return False
        logger.info(
            "DP scale-up roster ready; delaying %.0fs before /scale_elastic_ep",
            _SCALE_REQUEST_DELAY_SEC,
        )
        if self.event.wait(_SCALE_REQUEST_DELAY_SEC):
            logger.error("DP scale-up cancelled during pre-scale delay")
            return False

        try:
            instance0 = _get_instance(instance_id)
            if instance0 is None:
                logger.error("instance disappeared before scale_elastic_ep")
                return False
            # Epoch bumps only when this POST is accepted. A previous completed
            # status stays visible until then, so gate-2 must ignore it.
            prior_epoch = self._read_scale_epoch(instance0, survivors, req_timeout)
            logger.info("DP scale-up pre-POST scale epoch=%s", prior_epoch)
            dispatch = self._trigger_scale_elastic_ep(
                instance0,
                target_dp_size=len(original),
                old_rank_ids=survivors,
                timeout=wait_sec,
                existing_dp_ranks=existing_dp_ranks,
                data_parallel_master_rank=data_parallel_master_rank,
            )
        except Exception as e:
            logger.error("DP scale-up scale_elastic_ep dispatch failed: %s", e)
            return False

        try:
            return self._run_scale_up_gates(
                instance_id,
                original,
                survivors,
                config,
                deadline,
                req_timeout,
                dispatch,
                store,
                prior_epoch=prior_epoch,
            )
        finally:
            self._drain_scale_elastic_ep(dispatch, timeout=max(1.0, deadline - time.monotonic()))

    def _run_scale_up_gates(
        self,
        instance_id: int,
        original: list[int],
        survivors: set[int],
        config: Any,
        deadline: float,
        req_timeout: float,
        dispatch: _ScaleDispatch,
        store: Any,
        prior_epoch: str | None = None,
    ) -> bool:
        """Gate sequence after ``/scale_elastic_ep`` is in flight."""
        scale_down_config = config.dp_scale_down_config

        instance1 = _get_instance(instance_id)
        if instance1 is None:
            logger.error("instance disappeared after scale_elastic_ep dispatch")
            return False
        if not self._wait_elastic_preparing(
            instance1,
            survivors,
            config,
            deadline,
            dispatch,
            prior_epoch=prior_epoch,
        ):
            logger.error("DP scale-up gate-2 (scale bootstrap or completion) failed")
            return False

        while not self.event.is_set() and time.monotonic() < deadline:
            instance = _get_instance(instance_id)
            if instance is None:
                logger.error("instance disappeared during scale-up")
                return False
            fault = self._survivor_hard_fault(instance, survivors)
            if fault:
                logger.error("DP scale-up aborted: %s", fault)
                return False
            scale_error = self._this_round_scale_error(instance, survivors, req_timeout, prior_epoch)
            if scale_error:
                logger.error("DP scale-up aborted, scaling status failed: %s", scale_error)
                return False
            ready, statuses = self._scale_up_ready(instance, original, scale_down_config.request_timeout_sec)
            engine_fault = self._survivor_engine_failed(statuses, survivors)
            if engine_fault:
                logger.error("DP scale-up aborted: %s", engine_fault)
                return False
            if ready:
                logger.info(
                    "DP scale-up ranks healthy for instance %d: %s; publishing restored view",
                    instance_id,
                    sorted(original),
                )
                self._owned_transition(store, instance_id, phase=FtPhase.WARMING_UP)
                try:
                    published = ServingOverlay.publish_restored(instance)
                except Exception as e:
                    logger.error("failed to publish restored serving view: %s", e)
                    self._owned_transition(store, instance_id, phase=FtPhase.SCALED_DOWN_RUNNING)
                    return False
                if not published:
                    logger.error("failed to publish restored serving view")
                    self._owned_transition(store, instance_id, phase=FtPhase.SCALED_DOWN_RUNNING)
                    return False
                return True
            self.event.wait(scale_down_config.poll_interval_sec)
        logger.error("DP scale-up recovery deadline exceeded for instance %d", instance_id)
        return False

    def run_scale_up_recovery(
        self,
        instance_id: int,
        original_dp_ranks: list[int],
        dead_ranks: set[int],
        config: Any,
        survivor_rank_ids: set[int] | None = None,
    ) -> bool:
        """Wait survivors healthy → stop empty shells → ``_auto_scale_up``.

        When submitted by user recover this method owns the FaultManager
        strategy slot, so every exit must ``_finish()``. ``_fail`` records the
        failure and finishes the strategy so the next round can restart the instance.
        """
        if config is None:
            config = self.ft_config
        original = [int(x) for x in original_dp_ranks]
        dead = {int(x) for x in dead_ranks}
        survivors = {int(x) for x in survivor_rank_ids} if survivor_rank_ids is not None else set(original) - dead
        store = get_ft_runtime_store()
        instance = _get_instance(instance_id)
        if instance is None:
            logger.error("instance %d disappeared before empty-shell recycle", instance_id)
            self._fail(store.get_or_create(instance_id), "instance disappeared before empty-shell recycle")
            return False
        recyclable = TopologyResolver.recyclable_pods(instance, dead)
        if recyclable:
            if not self._wait_survivors_healthy_before_recycle(
                instance_id,
                survivors,
                config,
                empty_shell_ips=list(recyclable),
            ):
                self._fail(
                    store.get_or_create(instance_id),
                    "survivors not stably healthy before empty-shell recycle",
                )
                return False
            instance = _get_instance(instance_id)
            if instance is None:
                logger.error("instance %d disappeared before empty-shell recycle", instance_id)
                self._fail(store.get_or_create(instance_id), "instance disappeared before empty-shell recycle")
                return False
            logger.info(
                "Instance %d: survivors healthy; stopping empty-shell pods %s",
                instance_id,
                recyclable,
            )
            failed = PodLifecycle.stop_recyclable_pods(instance, recyclable)
            if failed:
                self._fail(
                    store.get_or_create(instance_id),
                    "failed to stop recyclable pods: %s" % sorted(failed),
                )
                return False
            self._owned_transition(
                store,
                instance_id,
                dead_committed=[],
                pending_removed_ranks=[],
            )
        if self._auto_scale_up(instance_id, original, config, survivor_rank_ids=survivors):
            self._finish(False)
            return True
        self._fail(store.get_or_create(instance_id), "DP scale-up failed")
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

    def _query_survivor_ft_statuses_live(
        self,
        instance: Any,
        survivor_ranks: list[int],
        timeout: float,
    ) -> dict[int, dict[str, Any]]:
        """Fresh survivor FT statuses. NM first; on failure probe engines directly.

        Raises on total failure — caller must not treat stale store as healthy.
        """
        survivors = [int(x) for x in survivor_ranks]
        try:
            groups = _build_node_manager_groups(instance, dead_ranks=set())
            query_groups = [
                group for group in groups if set(int(x) for x in group.survivor_endpoint_ids) & set(survivors)
            ]
            if query_groups:
                statuses = _query_via_node_managers(query_groups, timeout)
                return {
                    int(rank): (info if isinstance(info, dict) else {})
                    for rank, info in statuses.items()
                    if int(rank) in set(survivors)
                }
        except Exception as e:
            logger.info(
                "pre-recycle NM FT query failed (%s); falling back to direct engine status",
                e,
            )

        by_id: dict[int, Any] = {}
        for ep in _iter_raw_endpoints(instance):
            by_id[int(ep.id)] = ep
        statuses: dict[int, dict[str, Any]] = {}
        failed: list[str] = []
        for rank in survivors:
            ep = by_id.get(rank)
            if ep is None:
                failed.append("rank_%d=missing_endpoint" % rank)
                continue
            info = self._probe_endpoint_ft_status(ep, timeout)
            if info is None:
                failed.append("rank_%d=ft_status_unreachable" % rank)
                continue
            statuses[rank] = info
        if failed or set(statuses) != set(survivors):
            raise RuntimeError("live survivor FT status incomplete: %s" % (", ".join(failed) or "mismatch"))
        return statuses

    def _wait_survivors_healthy_before_recycle(
        self,
        instance_id: int,
        survivor_rank_ids: set[int],
        config: Any,
        deadline: float | None = None,
        empty_shell_ips: list[str] | None = None,
    ) -> bool:
        """Wait until survivors are *live*-healthy before stopping empty shells.

        Kill/scale-down of the high Pod often wounds survivors via gloo
        (``Connection closed by peer``) while the Controller store still shows
        commit-time ``healthy``. Recycling then / scale-up prepare yields
        ``HcclCreateOpResCtx ret:24``.

        Rules:
        - Ignore commit-time store; require a successful live FT query each poll
          (NM, else direct ``/v1/fault_tolerance/status``).
        - Query failure does **not** count as healthy (stable counter resets).
        - Need ``_SURVIVOR_HEALTHY_STABLE_POLLS`` consecutive live-healthy polls.
        - Do not wait for the empty shell's business or bootstrap ports to close.
          Recycle as soon as the survivors stay live-healthy.
        """
        survivors = sorted({int(x) for x in survivor_rank_ids})
        if not survivors:
            return True
        scale_down_config = config.dp_scale_down_config
        poll = float(getattr(scale_down_config, "poll_interval_sec", 1.0) or 1.0)
        req_timeout = float(getattr(scale_down_config, "request_timeout_sec", 30.0) or 30.0)
        wait_sec = float(getattr(scale_down_config, "execution_deadline_sec", 30.0) or 30.0)
        wait_sec = max(wait_sec, 600.0)
        need = _SURVIVOR_HEALTHY_STABLE_POLLS
        if deadline is None:
            deadline = time.monotonic() + wait_sec
        stable = 0
        shell_ips = [str(x) for x in (empty_shell_ips or []) if x]
        logger.info(
            "Instance %d: waiting for LIVE survivor FT healthy %s (stable_polls=%d, empty_shells=%s) before recycling",
            instance_id,
            survivors,
            need,
            shell_ips,
        )
        announced_query_error = None
        announced_unhealthy = None
        while not self.event.is_set() and time.monotonic() < deadline:
            instance = _get_instance(instance_id)
            if instance is None:
                logger.error(
                    "instance %d disappeared while waiting for survivors healthy",
                    instance_id,
                )
                return False
            try:
                statuses = self._query_survivor_ft_statuses_live(instance, survivors, min(10.0, req_timeout))
            except Exception as e:
                stable = 0
                err = str(e)
                if err != announced_query_error:
                    logger.info(
                        "Instance %d: pre-recycle live FT query pending (not healthy yet): %s",
                        instance_id,
                        e,
                    )
                    announced_query_error = err
                self.event.wait(poll)
                continue

            missing = [rank for rank in survivors if rank not in statuses]
            unhealthy = [
                rank
                for rank in survivors
                if (statuses.get(rank) or {}).get("status") != "healthy"
                or (statuses.get(rank) or {}).get("ft_state") in ("recovering", "failed")
            ]
            if missing or unhealthy:
                stable = 0
                snapshot = (tuple(missing), tuple(unhealthy))
                if snapshot != announced_unhealthy:
                    logger.info(
                        "Instance %d: pre-recycle survivors not live-healthy yet missing=%s unhealthy=%s",
                        instance_id,
                        missing,
                        unhealthy,
                    )
                    announced_unhealthy = snapshot
                announced_query_error = None
                self.event.wait(poll)
                continue
            announced_unhealthy = None
            announced_query_error = None
            stable += 1
            logger.info(
                "Instance %d: pre-recycle survivors live-healthy (%d/%d)",
                instance_id,
                stable,
                need,
            )
            if stable < need:
                self.event.wait(poll)
                continue
            logger.info(
                "Instance %d: survivors live-healthy; recycle empty shells %s without waiting for ports",
                instance_id,
                shell_ips,
            )
            return True
        logger.error(
            "Instance %d: timed out waiting for live survivors healthy before recycle",
            instance_id,
        )
        return False

    def _scale_up_ready(
        self, instance: Any, original_dp_ranks: list[int], timeout: float
    ) -> tuple[bool, dict[int, dict]]:
        """True when all original ranks are present and engine FT status is healthy.

        Ranks still reporting ``initial`` are not in the NodeManager fault roster
        yet. Asking for them only returns 502, so this poll skips them until the
        heartbeat leaves ``initial``.
        """
        from motor.common.resources.endpoint import EndpointStatus

        registered = {nm.pod_ip for nm in instance.get_node_managers()}
        # get_all_endpoints() drops every rank except id 0 when multi-endpoints
        # is off, so a 16-rank scale-up would wait forever. Walk the raw roster.
        roster = {
            int(endpoint.id): endpoint
            for endpoint in _iter_raw_endpoints(instance)
            if endpoint.ip in registered and not getattr(endpoint, "headless", False)
        }
        missing = set(original_dp_ranks) - set(roster)
        if missing:
            return False, {}
        initial_ranks = {int(rank) for rank in original_dp_ranks if roster[int(rank)].status == EndpointStatus.INITIAL}
        if initial_ranks != getattr(self, "_announced_initial_skip", None):
            if initial_ranks:
                logger.info(
                    "DP scale-up FT query skips initial ranks %s",
                    sorted(initial_ranks),
                )
            self._announced_initial_skip = set(initial_ranks)
        try:
            groups = _build_node_manager_groups(instance, dead_ranks=set(initial_ranks))
            query_groups = [group for group in groups if group.survivor_endpoint_ids]
            if not query_groups:
                return False, {}
            statuses = _query_via_node_managers(query_groups, timeout)
            self._announced_ft_wait = None
        except Exception as e:
            message = str(e)
            if message != getattr(self, "_announced_ft_wait", None):
                logger.info("DP scale-up waiting for engine FT status: %s", e)
                self._announced_ft_wait = message
            return False, {}
        missing_status = set(original_dp_ranks) - set(statuses)
        if missing_status:
            return False, statuses
        for rank in original_dp_ranks:
            status = statuses.get(rank) or {}
            if status.get("status") != "healthy":
                return False, statuses
            if status.get("ft_state") in ("recovering", "failed"):
                return False, statuses
        return True, statuses
