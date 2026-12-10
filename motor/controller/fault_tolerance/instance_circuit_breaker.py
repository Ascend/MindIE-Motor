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
from collections.abc import Callable

from motor.common.logger import get_logger
from motor.common.resources import EventType, InsEventMsg, Instance, InsStatus, PDRole
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.config.controller import ControllerConfig

logger = get_logger(__name__)


class InstanceCircuitBreaker(ThreadSafeSingleton):
    def __init__(self, config: ControllerConfig | None = None) -> None:
        super().__init__()
        if hasattr(self, "_initialized"):
            if config is not None:
                self.update_config(config)
            return

        self.lock = threading.Lock()
        self.instance_circuit_breaker_window = 0
        self.has_encode_instances = False
        # Restart history and circuit breaker state by job_name.
        self.last_restart_instances: dict[str, float | None] = {}
        self.circuit_broken_instances: set[str] = set()
        self._push_event: Callable[[EventType], None] | None = None
        if config is not None:
            self.update_config(config)
        self._initialized = True

    @property
    def enable_instance_circuit_breaker(self) -> bool:
        """Whether instance circuit breaking is currently enabled."""
        with self.lock:
            return self.instance_circuit_breaker_window > 0

    def attach(self, push_event: Callable[[EventType], None]) -> None:
        """Register the event callback for circuit breaker changes."""
        with self.lock:
            self._push_event = push_event

    def update_config(self, config: ControllerConfig) -> None:
        with self.lock:
            previous_window = self.instance_circuit_breaker_window
            window = config.fault_tolerance_config.instance_circuit_breaker_window
            self.instance_circuit_breaker_window = window
            self.has_encode_instances = config.has_encode_instances
            if previous_window != window:
                logger.info(
                    "Instance circuit breaker window changed: "
                    "previous_minutes=%d, current_minutes=%d, released_jobs=%s",
                    previous_window,
                    window,
                    sorted(self.circuit_broken_instances) if window == 0 else [],
                )
            if window == 0:
                self.last_restart_instances.clear()
                self.circuit_broken_instances.clear()
        if previous_window > 0 and window == 0:
            self._push_serving_refresh()

    def clear(self) -> None:
        with self.lock:
            self.last_restart_instances.clear()
            self.circuit_broken_instances.clear()

    def get_circuit_broken_jobs(self) -> frozenset[str]:
        """Return the current circuit-broken jobs, or an empty snapshot when disabled."""
        with self.lock:
            if not self.instance_circuit_breaker_window:
                return frozenset()
            return frozenset(self.circuit_broken_instances)

    def record_instance_start(self, instance: Instance) -> int:
        """Record an instance start after successful command dispatch and check the restart threshold."""
        with self.lock:
            if not self.instance_circuit_breaker_window:
                return 0
            job_name = instance.job_name
            now = time.monotonic()
            if job_name not in self.last_restart_instances:
                self.last_restart_instances[job_name] = now
                logger.info(
                    "Instance first start recorded: job_name=%s, instance_id=%d, window_minutes=%d, count=1",
                    job_name,
                    instance.id,
                    self.instance_circuit_breaker_window,
                )
                return 0
            previous = self.last_restart_instances[job_name]
            self.last_restart_instances[job_name] = now
            elapsed = now - previous if previous is not None else None
            count = 2 if elapsed is not None and elapsed < self.instance_circuit_breaker_window * 60 else 1
            logger.info(
                "Instance restart recorded: job_name=%s, instance_id=%d, window_minutes=%d, count=%d, "
                "elapsed_seconds=%s",
                job_name,
                instance.id,
                self.instance_circuit_breaker_window,
                count,
                elapsed,
            )
            tripped = (
                count == 2
                and job_name not in self.circuit_broken_instances
                and self._register_circuit_break_if_capacity_allows(instance)
            )
        if tripped:
            self._push_serving_refresh()
        return count

    def apply_circuit_breaks_to_refresh_event(self, event: InsEventMsg) -> InsEventMsg | None:
        """Apply circuit breaker state to the outgoing message before publication."""
        with self.lock:
            if not self.instance_circuit_breaker_window:
                return event
            if event.event not in (EventType.ADD, EventType.SET, EventType.RESUME):
                return event
            broken = frozenset(self.circuit_broken_instances)
        if not any(instance.job_name in broken for instance in event.instances):
            return event
        if event.event == EventType.RESUME:
            instances = [instance for instance in event.instances if instance.job_name not in broken]
            return event.model_copy(update={"instances": instances}) if instances else None
        instances = [
            instance.model_copy(update={"recovery_paused": True}) if instance.job_name in broken else instance
            for instance in event.instances
        ]
        return event.model_copy(update={"instances": instances})

    def _push_serving_refresh(self) -> None:
        with self.lock:
            push_event = self._push_event
        if push_event is not None:
            push_event(EventType.SET)

    def _register_circuit_break_if_capacity_allows(self, target: Instance) -> bool:
        """Check remaining serving capacity and update the list while holding the circuit breaker lock."""
        from motor.controller.core.instance_manager import InstanceManager
        from motor.controller.fault_tolerance.engine_recovery.serving import ServingOverlay

        if target.role not in (PDRole.ROLE_U, PDRole.ROLE_E, PDRole.ROLE_P, PDRole.ROLE_D):
            return False

        instances = InstanceManager().get_instances(set(InsStatus) - {InsStatus.DELETED})
        if target.role == PDRole.ROLE_U:
            required_roles = {PDRole.ROLE_U}
        else:
            required_roles = {PDRole.ROLE_P, PDRole.ROLE_D}
            if (
                self.has_encode_instances
                or target.role == PDRole.ROLE_E
                or any(
                    instance.role == PDRole.ROLE_E and instance.model_name == target.model_name
                    for instance in instances
                )
            ):
                required_roles.add(PDRole.ROLE_E)

        remaining_roles: set[str] = set()
        for instance in instances:
            if (
                instance.status != InsStatus.ACTIVE
                or instance.model_name != target.model_name
                or instance.job_name == target.job_name
                or instance.job_name in self.circuit_broken_instances
                or instance.role not in required_roles
            ):
                continue
            serving = ServingOverlay.project(instance)
            if serving is not None and not serving.recovery_paused and serving.get_all_endpoints():
                remaining_roles.add(serving.role)
                if required_roles <= remaining_roles:
                    self.circuit_broken_instances.add(target.job_name)
                    logger.warning(
                        "Instance circuit opened: job_name=%s, instance_id=%d, role=%s, model=%s, broken_jobs=%s",
                        target.job_name,
                        target.id,
                        target.role,
                        target.model_name,
                        sorted(self.circuit_broken_instances),
                    )
                    return True
        logger.info("Instance circuit breaker skipped: job_name=%s, insufficient serving capacity", target.job_name)
        return False
