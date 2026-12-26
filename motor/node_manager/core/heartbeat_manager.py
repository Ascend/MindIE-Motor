# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import threading
import time

from motor.common.resources.endpoint import Endpoint, EndpointStatus
from motor.common.resources.http_msg_spec import StartCmdMsg, HeartbeatMsg
from motor.common.logger import get_logger
from motor.common.logger.rate_limited_logger import RateLimitedLogger
from motor.common.utils.net import format_address
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.common.utils.snapshot_utils import is_restored_from_host_side_snapshot, RETRY_LOG_FREQUENCY
from motor.config.node_manager import NodeManagerConfig
from motor.node_manager.api_client.controller_api_client import ControllerApiClient
from motor.node_manager.core.register_manager import RegisterManager
from motor.node_manager.core.services.native_engine.models import RuntimeState


logger = get_logger(__name__)
_rl = RateLimitedLogger(logger)


class HeartbeatManager(ThreadSafeSingleton):
    def __init__(self, config: NodeManagerConfig | None = None) -> None:
        if hasattr(self, "_initialized"):
            return

        self._endpoint_lock = threading.Lock()
        self.config_lock = threading.RLock()
        self.stop_event = threading.Event()

        if config is None:
            config = NodeManagerConfig.from_json()

        self._config = config
        self.heartbeat_interval_seconds = config.basic_config.heartbeat_interval_seconds

        self._job_name = ""
        self._role = "prefill"
        self._instance_id = -1
        self._endpoints: list[Endpoint] = []
        self._retired_endpoint_ids: set[int] = set()
        self._heartbeat_report_thread = threading.Thread(
            target=self._report_heartbeat_loop,
            daemon=True,
            name="heartbeat_report",
        )
        # The status thread is created in start() — it needs the Daemon's
        # engine-ready event injected at that point.
        self._engine_status_thread: threading.Thread | None = None
        self._thread_started = False
        self._engine_status_thread_start_time = None
        self._is_within_grace_period = True
        # for snapshot
        self._register_after_restore_retry_count = 0
        self._checkpoint_done_inspect_retry_count = 0
        self._is_registered_after_restore = False
        self._is_started_after_restore = False
        self._started_after_restore_lock = threading.Lock()
        self._endpoints_generation = 0
        self._heartbeat_frozen = threading.Event()

        self._initialized = True
        logger.info("HeartBeatManager module start.")

    def start(self, engine_ready_event: threading.Event | None = None) -> None:
        """Start the heartbeat and engine-status threads.

        ``engine_ready_event`` (the Daemon's engine-ready handoff) gates the
        status polling: the status thread waits for it before probing the
        engines, so the HeartbeatManager has no engine-readiness logic of its
        own. None (snapshot-restore path, no engines pulled) starts probing
        immediately.
        """
        if self._thread_started is False:
            self._engine_status_thread = threading.Thread(
                target=self._refresh_endpoints_status_loop,
                args=(engine_ready_event,),
                daemon=True,
                name="endpoint_status_fetch",
            )
            self._heartbeat_report_thread.start()
            self._engine_status_thread.start()
            self._thread_started = True
        else:
            logger.info("Heartbeat thread has been started...")

    def update_config(self, config: NodeManagerConfig) -> None:
        """Update configuration for the heartbeat manager"""
        with self.config_lock:
            # Update config fields
            self.heartbeat_interval_seconds = config.basic_config.heartbeat_interval_seconds
            logger.info("HeartbeatManager configuration updated")

    def freeze_heartbeat(self) -> None:
        """Pause engine status probing and heartbeat reporting during role switch."""
        self._heartbeat_frozen.set()
        logger.info("Heartbeat reporting frozen")

    def unfreeze_heartbeat(self) -> None:
        """Resume engine status probing and heartbeat reporting."""
        self._heartbeat_frozen.clear()
        logger.info("Heartbeat reporting unfrozen")

    def is_heartbeat_frozen(self) -> bool:
        """Return True while heartbeat probing and reporting are frozen."""
        return self._heartbeat_frozen.is_set()

    def apply_role_switch_config(self, config: NodeManagerConfig, target_role: str) -> None:
        """Apply reloaded config and clear old endpoints for the new role."""
        with self.config_lock:
            self._config = config
            self.heartbeat_interval_seconds = config.basic_config.heartbeat_interval_seconds
        with self._endpoint_lock:
            self._job_name = config.basic_config.job_name
            self._role = target_role
            self._instance_id = -1
            self._endpoints.clear()
            self._retired_endpoint_ids.clear()
            self._endpoints_generation += 1
            self._is_within_grace_period = True
        logger.info("HeartbeatManager configuration updated for role switch to %s", target_role)

    def update_endpoint(self, node_manager_info: StartCmdMsg) -> None:
        with self._endpoint_lock:
            self._job_name = node_manager_info.job_name
            self._role = node_manager_info.role
            self._instance_id = node_manager_info.instance_id
            self._endpoints.clear()
            self._retired_endpoint_ids.clear()
            for item in node_manager_info.endpoints:
                self._endpoints.append(item)
            self._endpoints_generation += 1
        self._is_within_grace_period = True
        if self._thread_started:
            self._engine_status_thread_start_time = time.time()

    def reset_after_engine_restart(self, endpoints: list[Endpoint]) -> None:
        """Start a fresh heartbeat generation for the complete launch topology."""
        with self._endpoint_lock:
            self._retired_endpoint_ids.clear()
            self._endpoints = [endpoint.model_copy(deep=True) for endpoint in endpoints]
            for endpoint in self._endpoints:
                endpoint.status = EndpointStatus.INITIAL
                endpoint.engine_rank = None
            self._endpoints_generation += 1
            self._is_within_grace_period = True
            self._engine_status_thread_start_time = time.time()

    def has_abnormal_endpoints(self) -> bool:
        """True when any managed endpoint is ABNORMAL.

        State fact for the Daemon's heartbeat arbitration — the heartbeat
        module only maintains endpoint state; the Daemon decides whether to
        report a fault.
        """
        with self._endpoint_lock:
            return any(
                item.id not in self._retired_endpoint_ids and item.status == EndpointStatus.ABNORMAL
                for item in self._endpoints
            )

    def normal_endpoint_ids(self) -> list[int]:
        """Ids of the endpoints currently NORMAL.

        State fact for the Daemon's heartbeat arbitration: an endpoint that was
        never NORMAL is still cold-starting (model loading) — its ABNORMAL
        observations must not be reported as engine death.
        """
        with self._endpoint_lock:
            return [
                item.id
                for item in self._endpoints
                if item.id not in self._retired_endpoint_ids and item.status == EndpointStatus.NORMAL
            ]

    def abnormal_endpoint_ids(self) -> list[int]:
        """Ids of the endpoints currently ABNORMAL.

        ABNORMAL covers both native-engine process death and business-level
        failure (engine alive but its internal executor died — vLLM EngineCore
        crash) — either way the engine is unusable and must be relaunched.
        """
        with self._endpoint_lock:
            return [
                item.id
                for item in self._endpoints
                if item.id not in self._retired_endpoint_ids and item.status == EndpointStatus.ABNORMAL
            ]

    def retire_endpoints(self, endpoint_ids: list[int]) -> None:
        """Exclude committed scale-down ranks from heartbeat and arbitration facts."""
        with self._endpoint_lock:
            self._validate_retire_endpoints_locked(endpoint_ids)
            self._retired_endpoint_ids.update(endpoint_ids)
            self._endpoints_generation += 1
        logger.info("Retired local DP ranks after scale-down commit: %s", sorted(endpoint_ids))

    def validate_retire_endpoints(self, endpoint_ids: list[int]) -> None:
        """Validate a retirement set without changing heartbeat state."""
        with self._endpoint_lock:
            self._validate_retire_endpoints_locked(endpoint_ids)

    def _validate_retire_endpoints_locked(self, endpoint_ids: list[int]) -> None:
        managed_ids = {item.id for item in self._endpoints}
        missing = set(endpoint_ids) - managed_ids
        if missing:
            raise ValueError("cannot retire unmanaged endpoint ids: %s" % sorted(missing))

    def endpoints_generation(self) -> int:
        """Incremented on every endpoint update (Daemon resets its arbitration
        count when this changes).
        """
        with self._endpoint_lock:
            return self._endpoints_generation

    def get_endpoints(self, include_headless: bool = False) -> list[Endpoint]:
        """Return a stable snapshot of all endpoints owned by this NodeManager."""
        with self._endpoint_lock:
            return [e for e in self._endpoints if include_headless or not e.headless]

    def get_active_endpoints(self, include_headless: bool = False) -> list[Endpoint]:
        """Return endpoints that have not been committed as retired."""
        with self._endpoint_lock:
            return [
                endpoint
                for endpoint in self._endpoints
                if endpoint.id not in self._retired_endpoint_ids and (include_headless or not endpoint.headless)
            ]

    def is_within_grace_period(self) -> bool:
        """True during the 120s cold-start window after endpoints were set."""
        with self._endpoint_lock:
            return self._is_within_grace_period

    def stop(self) -> None:
        self.stop_event.set()
        if self._heartbeat_report_thread.is_alive():
            self._heartbeat_report_thread.join(timeout=2.0)
        if self._engine_status_thread is not None and self._engine_status_thread.is_alive():
            self._engine_status_thread.join(timeout=2.0)
        logger.info("HeartBeatManager stopped.")

    def check_all_endpoints_recovering(self) -> bool:
        """True when no managed endpoint is ABNORMAL.

        Relaxed readiness for the engine-relaunch flow: an engine that was
        just relaunched reports INITIAL while loading its model — the relaunch
        succeeded as soon as every endpoint is past ABNORMAL (engine process
        alive); model readiness is tracked separately by NORMAL.
        """
        with self._endpoint_lock:
            if not self._endpoints:
                return False
            for endpoint in self._endpoints:
                if endpoint.id in self._retired_endpoint_ids:
                    continue
                if endpoint.status == EndpointStatus.ABNORMAL:
                    return False
        return True

    def check_all_endpoints_normal(self) -> bool:
        """
        Check if all endpoints are in normal status.

        Returns:
            bool: True if all endpoints are normal, False if no endpoints or any endpoint is abnormal
        """
        with self._endpoint_lock:
            if not self._endpoints:
                logger.debug("[snapshot] No endpoints were pulled up yet")
                return False
            for endpoint in self._endpoints:
                if endpoint.id in self._retired_endpoint_ids:
                    continue
                if endpoint.status != EndpointStatus.NORMAL:
                    logger.warning(
                        "Endpoint %d at %s:%s is in status %s",
                        endpoint.id,
                        endpoint.ip,
                        endpoint.business_port,
                        endpoint.status,
                    )
                    return False
        logger.debug("All endpoints are in normal status")
        return True

    def pause_all_endpoints(self) -> None:
        """Set all managed endpoints to PAUSED status for PreStop graceful shutdown.

        After this call:
        - check_all_endpoints_normal() returns False → readiness probe fails
        - Heartbeat reports PAUSED status to Controller
        - Controller triggers instance PAUSE flow
        """
        with self._endpoint_lock:
            for endpoint in self._endpoints:
                endpoint.status = EndpointStatus.PAUSED
            self._endpoints_generation += 1
        logger.info("All endpoints set to PAUSED for graceful shutdown")

    def get_engine_metrics_targets(self) -> list[str]:
        """Return native metrics URLs for routable local endpoints."""
        # Lazy import: the Daemon imports this module at top level; this
        # runtime lookup keeps the module graph acyclic.
        from motor.node_manager.core.daemon import Daemon  # pylint: disable=cyclic-import

        with self._endpoint_lock:
            endpoints = [
                endpoint
                for endpoint in self._endpoints
                if endpoint.id not in self._retired_endpoint_ids and not endpoint.headless
            ]
        daemon = Daemon()
        return [target for endpoint in endpoints if (target := daemon.get_engine_metrics_target(endpoint)) is not None]

    def resume_all_endpoints(self) -> None:
        """Resume all endpoints from PAUSED back to NORMAL status.

        Used when PreStop is cancelled. The next heartbeat will report
        NORMAL status, and Controller will trigger instance RESUME flow.
        """
        with self._endpoint_lock:
            for endpoint in self._endpoints:
                if endpoint.status == EndpointStatus.PAUSED:
                    endpoint.status = EndpointStatus.NORMAL
            self._endpoints_generation += 1
        logger.info("All endpoints resumed to NORMAL")

    def is_started_after_restore(self) -> bool:
        with self._started_after_restore_lock:
            return self._is_started_after_restore

    def set_started_after_restore(self, is_started: bool) -> None:
        with self._started_after_restore_lock:
            self._is_started_after_restore = is_started

    def _refresh_endpoints_status_loop(self, engine_ready_event: threading.Event | None = None) -> None:
        # Wait for the Daemon's engine-ready handoff (native /health on
        # business_port) before probing — readiness is the Daemon/native
        # engine service's concern, not this module's. The event is always set
        # eventually (also when the engines died), so this never blocks forever.
        if engine_ready_event is not None:
            while not self.stop_event.is_set():
                if engine_ready_event.wait(timeout=1.0):
                    break
            if self.stop_event.is_set():
                return
        while not self.stop_event.is_set():
            self._refresh_native_engine_status()
            self.stop_event.wait(1)

    def _refresh_native_engine_status(self) -> None:
        if self._heartbeat_frozen.is_set():
            return
        with self._endpoint_lock:
            endpoints_snapshot = [endpoint.model_copy() for endpoint in self._endpoints]
            generation_at_start = self._endpoints_generation
            instance_id_at_start = self._instance_id

        if not endpoints_snapshot:
            return

        # Lazy import: the Daemon imports this module at top level; this
        # runtime lookup keeps the module graph acyclic.
        from motor.node_manager.core.daemon import Daemon  # pylint: disable=cyclic-import

        updated_endpoints = []
        daemon = Daemon()
        for item in endpoints_snapshot:
            original_status = item.status

            if is_restored_from_host_side_snapshot() and (
                not self.is_started_after_restore() or item.ip != self._config.api_config.pod_ip
            ):
                # Both IPs can still be stale and equal before registration preparation.
                logger.debug(
                    "[snapshot] Node manager is restored and continued from stale endpoints_snapshot query loop, "
                    "keeping stale status: %s, old endpoint ip=%s, new endpoint ip=%s",
                    item.status,
                    item.ip,
                    self._config.api_config.pod_ip,
                )
                updated_endpoints.append(item)
                continue

            try:
                runtime_state = daemon.get_engine_runtime_state(item, instance_id_at_start)
            except Exception as e:
                logger.error(
                    "Failed to probe native engine at %s: %s",
                    format_address(item.ip, item.business_port),
                    e,
                )
                runtime_state = RuntimeState.UNHEALTHY

            detected_status = {
                RuntimeState.RUNNING: EndpointStatus.WAIT2START,
                RuntimeState.READY: EndpointStatus.NORMAL,
                RuntimeState.UNHEALTHY: EndpointStatus.ABNORMAL,
                RuntimeState.STOPPED: EndpointStatus.ABNORMAL,
            }.get(runtime_state)

            if is_restored_from_host_side_snapshot() and (
                not self.is_started_after_restore() or item.ip != self._config.api_config.pod_ip
            ):
                # A probe can span restore; reject its result before restore start completes.
                logger.info(
                    "[snapshot] Node manager is restored from host side snapshot and not started after restore, "
                    "ignore stale status: %s, old endpoint ip=%s, new endpoint ip=%s",
                    original_status,
                    item.ip,
                    self._config.api_config.pod_ip,
                )
                item.status = original_status
            elif runtime_state in (RuntimeState.STARTING, RuntimeState.STOPPING):
                # Loading is not a failure. Keep INITIAL (or the last reported
                # status) until the native readiness probe succeeds.
                logger.debug(
                    "Native engine %s is %s, keeping status %s",
                    format_address(item.ip, item.business_port),
                    runtime_state.value,
                    original_status,
                )
                item.status = original_status
            # Preserve manually-set PAUSED status (PreStop) — do not overwrite with engine-reported status
            elif original_status == EndpointStatus.PAUSED:
                item.status = original_status
            else:
                item.status = detected_status

            if item.status != original_status:
                logger.info(
                    "Native engine rank %d, status change from %s to %s ",
                    item.id,
                    original_status,
                    item.status,
                )

            updated_endpoints.append(item)

        with self._endpoint_lock:
            if generation_at_start != self._endpoints_generation:
                return
            for endpoint, updated in zip(self._endpoints, updated_endpoints, strict=True):
                endpoint.status = updated.status
            # Once an endpoint has proved READY, subsequent ABNORMAL states
            # are runtime failures rather than cold-start noise.  Ending the
            # global grace period lets the Daemon report those failures; its
            # per-endpoint NORMAL history still protects endpoints that have
            # not completed startup yet.
            if any(item.status == EndpointStatus.NORMAL for item in updated_endpoints):
                self._is_within_grace_period = False

    def _report_heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            if self._heartbeat_frozen.is_set():
                with self.config_lock:
                    sleep_interval = min(float(self.heartbeat_interval_seconds), 0.5)
                self.stop_event.wait(sleep_interval)
                continue
            is_normal = True
            is_all_paused = False
            sent_after_restore_start = False
            try:
                # A stale heartbeat with stale ins_id will block next instance snapshot restore
                # since controller set re-register flag for this instance
                # stale heartbeat should be filtered by the boolean: sent_after_restore_start
                if is_restored_from_host_side_snapshot():
                    sent_after_restore_start = self.is_started_after_restore()

                with self._endpoint_lock:
                    active_endpoints = [item for item in self._endpoints if item.id not in self._retired_endpoint_ids]
                    is_normal = all(item.status == EndpointStatus.NORMAL for item in active_endpoints)
                    is_all_paused = bool(active_endpoints) and all(
                        item.status == EndpointStatus.PAUSED for item in active_endpoints
                    )

                    endpoint_status_list = {item.id: item.status for item in active_endpoints}

                # If container snapshot enabled
                # During cold start, when suspend done, node manager should not report heartbeat to controller until engine checkpoint is done
                if (
                    is_normal
                    and not is_restored_from_host_side_snapshot()
                    and not RegisterManager().is_engine_checkpoint_done()
                ):
                    if self._checkpoint_done_inspect_retry_count % RETRY_LOG_FREQUENCY == 0:
                        logger.info(
                            "[snapshot] Container snapshot enabled, current container checkpoint is not done, do not report heartbeat to controller..."
                        )
                    self._checkpoint_done_inspect_retry_count += 1
                else:
                    # Container snapshot checkpoint is barrier here, so that a new register can be first triggered after restore from snapshot
                    if is_restored_from_host_side_snapshot() and not self._is_registered_after_restore:
                        logger.warning("[snapshot] Node manager is restored from host side snapshot, registering...")
                        self._register_after_restore()
                        time.sleep(self.heartbeat_interval_seconds)
                        continue

                    # Build message and send request outside of lock
                    heartbeat_msg = HeartbeatMsg(
                        job_name=self._job_name,
                        ins_id=self._instance_id,
                        ip=self._config.api_config.pod_ip,
                        status=endpoint_status_list,
                    )

                    ControllerApiClient.report_heartbeat(heartbeat_msg)

            except Exception as e:
                # Exception triggered by host side snapshot restore, nodeManager re-send register message
                if is_restored_from_host_side_snapshot() and not self._is_registered_after_restore:
                    logger.warning("[snapshot] Node manager is restored from host side snapshot, registering...")
                    self._register_after_restore()
                elif "503" in str(e):
                    if is_restored_from_host_side_snapshot() and not sent_after_restore_start:
                        logger.info("[snapshot] Ignoring heartbeat 503 sent before restore start completed")
                    elif self._heartbeat_frozen.is_set() or is_all_paused:
                        logger.info("Ignoring heartbeat 503 while endpoints are paused or heartbeat is frozen")
                    else:
                        logger.warning("Received 503, maybe controller has been restarted, reregistering...")
                        self._reregister()
                else:
                    with self.config_lock:
                        _rl.error_window(
                            "heartbeat.report_error",
                            "Exception occurred while reporting endpoint status to controller: %s" % e,
                            window_sec=60,
                        )

            # Heartbeat arbitration moved to the Daemon:
            # this module only reports the endpoint-state facts.
            with self.config_lock:
                time.sleep(self.heartbeat_interval_seconds)

    def _register_after_restore(self) -> None:
        # refresh config: job_name from snapshot metadata and new pod ip
        try:
            RegisterManager().register_prepare_after_restore()
        except Exception as e:
            if self._register_after_restore_retry_count % RETRY_LOG_FREQUENCY == 0:
                logger.error("[snapshot] Failed to register prepare after restore: %s", e)
            self._register_after_restore_retry_count += 1
            return

        # Register for post-snapshot brandnew job name
        # Do not consider retry
        # If current register failed, next register will be triggered by next heartbeat report exception
        ret = RegisterManager().post_register_msg()
        self._is_registered_after_restore = ret is True

    def _reregister(self) -> None:
        ret = RegisterManager().post_reregister_msg()
        if ret is False:
            logger.error("reregister failed")
        else:
            logger.info("reregister success")
