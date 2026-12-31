# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import contextlib
import queue
import threading
import time
from dataclasses import dataclass

from motor.common.resources import Instance, ReadOnlyInstance, InsEventMsg, EventType
from motor.common.logger import get_logger
from motor.common.logger.rate_limited_logger import RateLimitedLogger
from motor.config.controller import ControllerConfig
from motor.controller.api_client.coordinator_api_client import CoordinatorApiClient
from motor.controller.core import Observer, ObserverEvent

logger = get_logger(__name__)
_rl = RateLimitedLogger(logger)

# Consecutive Coordinator heartbeat failures before pushing a full SET. A promoted
# standby serves 503 until it holds the instances, so recovery time is dominated by
# this debounce; one failure already means the master is unreachable.
_HB_LOSS_SET_THRESHOLD = 1

# After heartbeat-loss SET, keep retrying until POST /instances/refresh succeeds.
# The demoted master stays in the Coordinator Service endpoints until kubelet's
# readiness threshold expires, so a single burst may land on it and fail.
_HA_SET_RETRY_DELAY_SEC = 1.0


def _get_serving_overlay():
    # Import after motor.controller.core finishes initialization to avoid the
    # fault_tolerance package importing InstanceManager through FaultManager.
    from motor.controller.fault_tolerance.engine_recovery.serving import ServingOverlay

    return ServingOverlay


@dataclass
class Event:
    event_type: EventType
    instance: Instance | None
    repair: bool = False


class EventPusher(Observer):
    def __init__(self, config: ControllerConfig | None = None) -> None:
        super().__init__()
        # Use default config if not provided
        if config is None:
            self.config = ControllerConfig()
        else:
            self.config = config

        self.is_coordinator_reset = False
        self.is_first_heartbeat_success = False  # Track if we've ever successfully connected to coordinator
        self.event_queue = queue.Queue()
        self.instances: dict[str, Instance] = {}
        self.lock = threading.Lock()
        self.config_lock = threading.RLock()
        self.stop_event = threading.Event()

        # Condition variable for on-demand wake-up instead of busy-waiting.
        self.work_condition = threading.Condition()

        # Extract required config fields
        with self.config_lock:
            self.coordinator_heartbeat_interval = config.event_config.coordinator_heartbeat_interval
            self._set_sync_interval = config.event_config.coordinator_set_sync_interval
            ft_config = config.fault_tolerance_config
            self.enable_dp_scale_down = ft_config.enable_fault_tolerance and (
                ft_config.enable_dp_scale_down or ft_config.enable_fast_recovery
            )

        # Track last periodic SET sync time (initialized to now so first sync fires after interval)
        self._last_set_sync_time = time.time()

        # Last successfully sent instance-ID fingerprint; used to suppress noisy periodic SET logs
        self._last_sent_fingerprint: tuple[tuple[int, tuple[int, ...]], ...] | None = None

        # Coalesce consecutive incremental refresh failures into one queued SET.
        self._failed_incremental_set_pending = False
        # Until our first instance is known, an empty controller cache is not an authoritative SET.
        self._roster_initialized = False
        self._next_peer_check = 0.0

        # Track whether we've already sent SET for the current ready=False period.
        # Prevents repeated SET pushes when Coordinator stays not-ready (e.g. only
        # decode instances remain after a prefill failure).
        self._ready_false_set_sent = False

        # True after consecutive heartbeat losses until a SET actually succeeds.
        self._resync_after_hb_loss = False

        self.event_consumer_thread = None
        self.heartbeat_detector_thread = None

        logger.info("EventPusher initialized.")

    def start(self) -> None:
        """Start the event pusher threads"""
        # Reset stop_event if it was previously set (for singleton reuse)
        if self.stop_event.is_set():
            self.stop_event.clear()

        # Create event pusher threads
        self.event_consumer_thread = threading.Thread(target=self._event_consumer, daemon=True, name="EventConsumer")
        self.heartbeat_detector_thread = threading.Thread(
            target=self._coordinator_heartbeat_detector,
            daemon=True,
            name="HeartbeatDetector",
        )

        self.event_consumer_thread.start()
        self.heartbeat_detector_thread.start()
        logger.info("EventPusher started.")

    def stop(self) -> None:
        self.stop_event.set()
        with self.work_condition:
            self.work_condition.notify_all()
        # Only join threads that have been started
        if (
            hasattr(self, "event_consumer_thread")
            and self.event_consumer_thread is not None
            and self.event_consumer_thread.is_alive()
        ):
            self.event_consumer_thread.join()
        if (
            hasattr(self, "heartbeat_detector_thread")
            and self.heartbeat_detector_thread is not None
            and self.heartbeat_detector_thread.is_alive()
        ):
            self.heartbeat_detector_thread.join()
        if hasattr(self, "heart_client"):
            self.heart_client.close()
        logger.info("EventPusher stopped.")

    def is_alive(self) -> bool:
        """Check if the event_pusher threads are alive"""
        return (
            self.event_consumer_thread is not None
            and self.event_consumer_thread.is_alive()
            and self.heartbeat_detector_thread is not None
            and self.heartbeat_detector_thread.is_alive()
        )

    def update_config(self, config: ControllerConfig) -> None:
        """Update configuration for the event pusher"""
        with self.config_lock:
            self.coordinator_heartbeat_interval = config.event_config.coordinator_heartbeat_interval
            self._set_sync_interval = config.event_config.coordinator_set_sync_interval
            ft_config = config.fault_tolerance_config
            self.enable_dp_scale_down = ft_config.enable_fault_tolerance and (
                ft_config.enable_dp_scale_down or ft_config.enable_fast_recovery
            )

    def _project_instance(self, instance: ReadOnlyInstance) -> Instance | None:
        if not self.enable_dp_scale_down:
            return instance.to_instance()
        return _get_serving_overlay().project(instance)

    def _serving_snapshot(self) -> tuple[list[Instance], tuple]:
        with self.lock:
            instances = list(self.instances.values())
        if not self.enable_dp_scale_down:
            projected = [instance.to_instance() for instance in instances]
            return projected, tuple(sorted(instance.id for instance in projected))
        serving_overlay = _get_serving_overlay()
        projected = serving_overlay.project_many(instances)
        return projected, serving_overlay.fingerprint(projected)

    def update(self, instance: ReadOnlyInstance, event: ObserverEvent) -> None:
        # Event pusher will interact with coordinator and send instances.
        # So it should just use Instance instead of ReadOnlyInstance.
        if event == ObserverEvent.INSTANCE_READY:
            with self.lock:
                self.instances[instance.job_name] = instance
                self._roster_initialized = True
            # Deep copy the instance to ensure data consistency during async HTTP sending
            projected = self._project_instance(instance)
            if projected is None:
                logger.info("Instance serving view remains withdrawn: %s", instance.job_name)
                return
            event = Event(EventType.ADD, projected)
            logger.info("Instance ready: %s", instance.job_name)
        elif event == ObserverEvent.INSTANCE_SEPARATED:
            with self.lock:
                if instance.job_name not in self.instances:
                    return
                if self.enable_dp_scale_down and instance.recovery_paused:
                    self.instances[instance.job_name] = instance
                    projected = self._project_instance(instance)
                    if projected is None:
                        return
                    event = Event(EventType.ADD, projected)
                else:
                    del self.instances[instance.job_name]
                    event = Event(EventType.DEL, instance.to_instance())
            logger.info("Instance serving state changed: %s", instance.job_name)
        elif event == ObserverEvent.INSTANCE_PAUSED:
            with self.lock:
                if instance.job_name in self.instances:
                    del self.instances[instance.job_name]
                else:
                    return
            event = Event(EventType.PAUSE, instance.to_instance())
            logger.info("Instance paused: %s", instance.job_name)
        elif event == ObserverEvent.INSTANCE_RESUMED:
            with self.lock:
                self.instances[instance.job_name] = instance
                self._roster_initialized = True
            projected = self._project_instance(instance)
            if projected is None:
                logger.info("Instance serving view remains withdrawn: %s", instance.job_name)
                return
            event = Event(EventType.RESUME, projected)
            logger.info("Instance resumed: %s", instance.job_name)
        elif event == ObserverEvent.INSTANCE_REMOVED:
            with self.lock:
                live = self.instances.get(instance.job_name)
                live_id = getattr(live, "id", None) if live is not None else None
                removed_id = getattr(instance, "id", None)
                # A newer READY instance already occupies this job_name. Coordinator
                # keys by instance id, so DEL of the zombie is a no-op; skip it so a
                # future job-name-based unregister cannot drop the live instance.
                if isinstance(live_id, int) and isinstance(removed_id, int) and live_id > removed_id:
                    logger.info(
                        "Skip Coordinator DEL for superseded instance. job_name=%s, removed_id=%d, current_id=%d",
                        instance.job_name,
                        removed_id,
                        live_id,
                    )
                    return
                # Full SETs must not replay an instance after its DEL.
                self.instances.pop(instance.job_name, None)
            event = Event(EventType.DEL, instance.to_instance())
            logger.info("Instance removed: %s", instance.job_name)
        else:
            # Other event we don't handle, just return
            return

        self.event_queue.put(event)

    def push_event(self, event_type: EventType) -> None:
        event = Event(event_type, None)
        self.event_queue.put(event)
        logger.info("Pushed event: %s", event_type)

    def register_missing_serving_instance(self, instance_id: int) -> bool:
        """Publish an ADD using the current serving projection."""
        with _get_serving_overlay().publish_lock():
            instances, _ = self._serving_snapshot()
            for instance in instances:
                if instance.id == instance_id:
                    return CoordinatorApiClient.send_instance_refresh(
                        InsEventMsg(event=EventType.ADD, instances=[instance])
                    )
        return False

    def _queue_peer_repair(self) -> None:
        """Poll the cached peer list during idle periods too. Keep one repair behind queued events."""
        now = time.monotonic()
        if not self._roster_initialized or now < self._next_peer_check:
            return
        self._next_peer_check = now + 1.0
        if CoordinatorApiClient.unsynced_targets():
            self.event_queue.put(Event(EventType.SET, None, repair=True))
            self._next_peer_check = float("inf")

    def _event_consumer(self) -> None:
        dual = CoordinatorApiClient.is_dual_active()
        # Use get(timeout=1.0) to process events without forced throttling
        # while still checking stop_event every second when the queue is idle.
        while not self.stop_event.is_set():
            try:
                if dual:
                    self._queue_peer_repair()
                event = self.event_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if event is not None:
                event_type = event.event_type
                if dual and event_type == EventType.RESUME:
                    # A repair SET may have dropped the paused entry on one peer. RESUME would
                    # silently skip it there. Publish the current serving roster to both peers.
                    event_type = EventType.SET
                targets = None
                if event.repair:
                    self._next_peer_check = time.monotonic() + 1.0
                    targets = CoordinatorApiClient.unsynced_targets()
                    if not targets:
                        continue
                if event_type == EventType.SET:
                    self._failed_incremental_set_pending = False
                set_fingerprint: tuple | None = None
                event_msg = None
                success = False
                # Snapshot and POST one SET under the overlay lock so a
                # publish_restored() cut-over cannot interleave a stale roster.
                send_lock = (
                    _get_serving_overlay().publish_lock() if event_type == EventType.SET else contextlib.nullcontext()
                )
                with send_lock:
                    publication_owners = (
                        _get_serving_overlay().publication_owners() if self.enable_dp_scale_down else None
                    )
                    if event_type == EventType.ADD:
                        projected = (
                            _get_serving_overlay().project(event.instance)
                            if self.enable_dp_scale_down
                            else event.instance
                        )
                        if projected is not None:
                            event_msg = InsEventMsg(event=event_type, instances=[projected])
                    elif event_type == EventType.DEL:
                        event_msg = InsEventMsg(event=event_type, instances=[event.instance])
                    elif event_type == EventType.PAUSE:
                        event_msg = InsEventMsg(event=event_type, instances=[event.instance])
                    elif event_type == EventType.RESUME:
                        projected = (
                            _get_serving_overlay().project(event.instance)
                            if self.enable_dp_scale_down
                            else event.instance
                        )
                        if projected is not None:
                            event_msg = InsEventMsg(event=event_type, instances=[projected])
                    elif event_type == EventType.SET:
                        instances, set_fingerprint = self._serving_snapshot()
                        if instances or (dual and self._roster_initialized):
                            event_msg = InsEventMsg(event=event_type, instances=instances)
                        else:
                            logger.debug(
                                "SET event skipped: no instances in memory "
                                "(Controller may have lost its own instances)."
                            )
                    else:
                        logger.error("Unknown event type: %s", event_type)
                        continue

                    if event_msg is not None:
                        try:
                            if targets is None:
                                success = CoordinatorApiClient.send_instance_refresh(event_msg)
                            else:
                                success = CoordinatorApiClient.send_instance_refresh(event_msg, targets=targets)
                        except Exception as e:
                            logger.error("Failed to send instance refresh event, error: %s", e)
                            success = False

                if event_msg is None:
                    continue
                if not success:
                    if dual:
                        # Coalesce all failures into the next targeted SET, never replay stale deltas.
                        continue
                    if event_type == EventType.SET and self._resync_after_hb_loss:
                        _rl.error_window(
                            "event_pusher.ha_set_retry",
                            "Instance SET failed after Coordinator heartbeat loss; retrying",
                            window_sec=60,
                            level="WARNING",
                        )
                        if self.stop_event.wait(timeout=_HA_SET_RETRY_DELAY_SEC):
                            continue
                        self.event_queue.put(Event(EventType.SET, None))
                        continue
                    if event_type != EventType.SET and not self._failed_incremental_set_pending:
                        self._failed_incremental_set_pending = True
                        self.event_queue.put(Event(EventType.SET, None))
                        logger.warning(
                            "Incremental instance refresh %s failed; queued a full SET reconciliation",
                            event_type,
                        )
                    continue
                if event_type == EventType.SET:
                    self._last_sent_fingerprint = set_fingerprint
                    self.is_coordinator_reset = False
                    self._resync_after_hb_loss = False
                if self.enable_dp_scale_down and event_type in {EventType.ADD, EventType.RESUME, EventType.SET}:
                    _get_serving_overlay().mark_published(event_msg.instances, publication_owners)

    def notify_coordinator_failover(self, master_host: str | None = None) -> None:
        """Push all instances after a Coordinator reported it became master.

        The promoted standby starts with an empty Scheduler pool. The mgmt
        Service still routes to the isolated old master (or to no Ready
        endpoint), so SET must target the reporting pod IP when we have it.
        """
        CoordinatorApiClient.set_refresh_host(master_host)
        self._resync_after_hb_loss = True
        self._enqueue_full_instance_set()
        logger.warning(
            "Coordinator reported a master switch; pushing all instances now. refresh_host=%s",
            master_host or "service-dns",
        )

    def _enqueue_full_instance_set(self) -> None:
        """Queue a full-instance SET so the new Coordinator master can become ready."""
        self.event_queue.put(Event(EventType.SET, None))
        logger.debug("Controller will reset coordinator instance info.")

    def _coordinator_heartbeat_detector(self) -> None:
        """
        Detect Coordinator heartbeat, when Coordinator need Controller sent all
        instances resource, this function will produce a SET event.
        """
        hb_loss_cnt = 0  # Consecutive heartbeat failures (path 2 debounce)
        not_ready_log_interval = 12  # Only log "not ready" every 12 iterations
        not_ready_log_counter = 0

        while not self.stop_event.is_set():
            refresh_host = CoordinatorApiClient.get_refresh_host()
            try:
                params = {"status": "normal"}
                response = CoordinatorApiClient.query_status(params)
                # Mark that we've successfully connected to coordinator at least once
                if not self.is_first_heartbeat_success:
                    self.is_first_heartbeat_success = True
                    logger.info("Coordinator heartbeat established successfully.")
                    not_ready_log_counter = 0

                if response is None or response.get("ready") is None or not response.get("ready"):
                    # When get info 'coordinator is not ready', controller will reset coordinator
                    # Only log not ready message periodically to avoid spam
                    not_ready_log_counter += 1
                    if not_ready_log_counter >= not_ready_log_interval:
                        logger.info("Coordinator is alive but is not ready.")
                        not_ready_log_counter = 0
                    # Only trigger SET on the first not-ready detection — not every
                    # iteration.  This avoids repeated SET pushes when Coordinator
                    # stays not-ready (e.g. only decode instances remain after a
                    # prefill failure).  The flag is reset when ready becomes True.
                    if not self._ready_false_set_sent:
                        self.is_coordinator_reset = True
                        self._ready_false_set_sent = True
                else:
                    self._ready_false_set_sent = False

                if self.is_coordinator_reset:
                    # SET event means push all instances to coordinator,
                    # so job_name is not a instance job_name, it is "coordinator_restart".
                    self._enqueue_full_instance_set()
                    self.is_coordinator_reset = False
                    hb_loss_cnt = 0

            except StopIteration:
                raise
            except Exception as e:
                # Drop Keep-Alive immediately: the next SET must not reuse a TCP
                # connection pinned to the isolated master Coordinator pod.
                CoordinatorApiClient.reset_refresh_client()
                if refresh_host:
                    CoordinatorApiClient.clear_refresh_host(refresh_host)
                # Only count heartbeat loss after we've successfully connected at least once
                if self.is_first_heartbeat_success:
                    hb_loss_cnt += 1
                    if hb_loss_cnt >= _HB_LOSS_SET_THRESHOLD:
                        # Queue SET now. Waiting for the next successful heartbeat
                        # leaves the promoted standby with an empty instance pool
                        # until K8s endpoints catch up and /readiness succeeds.
                        # Keep retrying until SET succeeds: the first burst often
                        # still load-balances to the demoted master pod.
                        self.is_coordinator_reset = True
                        already_resyncing = self._resync_after_hb_loss
                        self._resync_after_hb_loss = True
                        if not already_resyncing:
                            self._enqueue_full_instance_set()
                            logger.warning("Coordinator heartbeat lost. Possible restart detected.")
                        hb_loss_cnt = 0
                    # Rate-limit repeated connection-failure logs via error_window.
                    _rl.error_window(
                        "event_pusher.coordinator_hb_fail",
                        "Send Coordinator heartbeat failed, Exception occurred %s" % e,
                        window_sec=60,
                        level="WARNING",
                    )
                else:
                    # Rate-limit the "not yet available" message during initial startup.
                    _rl.error_window(
                        "event_pusher.coordinator_not_available",
                        "Coordinator not yet available, waiting for first successful heartbeat.",
                        window_sec=60,
                        level="INFO",
                    )

            # Periodic full-instance SET sync to coordinator (fallback for controller restart / missed events)
            if self._set_sync_interval > 0:
                now = time.time()
                if now - self._last_set_sync_time >= self._set_sync_interval:
                    event = Event(EventType.SET, None)
                    self.event_queue.put(event)
                    self._last_set_sync_time = now
                    _, fingerprint = self._serving_snapshot()
                    if fingerprint != self._last_sent_fingerprint:
                        logger.info(
                            "Periodic SET sync triggered (interval=%ds)",
                            self._set_sync_interval,
                        )

            with self.config_lock:
                heartbeat_interval = self.coordinator_heartbeat_interval
            with self.work_condition:
                self.work_condition.wait(timeout=heartbeat_interval)
