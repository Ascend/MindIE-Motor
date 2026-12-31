# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Circuit breaker state per Instance, managed by SchedulerServer."""

from __future__ import annotations
from dataclasses import dataclass

from motor.common.logger import get_logger
from motor.config.coordinator import CircuitConfig

logger = get_logger(__name__)

_CB_STATE_OPEN = "open"  # circuit tripped, instance blocked from scheduling
_CB_STATE_CLOSED = "closed"  # normal, instance can be scheduled


@dataclass
class CircuitBreakerState:
    """Per-instance circuit breaker state.

    ``state``: ``"closed"`` (normal, schedulable) or ``"open"`` (tripped, blocked).
    When any endpoint of an instance fails, the whole instance is blocked.
    """

    state: str = _CB_STATE_CLOSED
    trip_count: int = 0
    failure_count: int = 0  # consecutive failures; reset on success or auto-recovery
    current_timeout: float = 0.0
    requires_probe_success: bool = False

    def is_open(self) -> bool:
        return self.state == _CB_STATE_OPEN

    def is_closed(self) -> bool:
        return self.state == _CB_STATE_CLOSED


class CircuitBreakerManager:
    """Global circuit breaker pool + state machine, owned by SchedulerServer.

    Tunables (trip threshold, fixed probe interval, master enable) come from
    ``CircuitConfig``. Values are snapshotted at construction (process
    startup), so a config hot-reload does not mutate a live manager.
    """

    def __init__(self, circuit_config: CircuitConfig | None = None) -> None:
        cfg = circuit_config if circuit_config is not None else CircuitConfig()
        self._enabled = cfg.enable
        self._failure_threshold = cfg.failure_threshold
        self._probe_interval = cfg.probe_interval_s
        self._pool: dict[int, CircuitBreakerState] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def probe_interval(self) -> float:
        return self._probe_interval

    def get(self, instance_id: int) -> CircuitBreakerState | None:
        return self._pool.get(instance_id)

    def is_open(self, instance_id: int) -> bool:
        state = self._pool.get(instance_id)
        return state is not None and state.is_open()

    def is_closed(self, instance_id: int) -> bool:
        state = self._pool.get(instance_id)
        return state is None or state.is_closed()

    def _get_or_create(self, instance_id: int) -> CircuitBreakerState:
        if instance_id not in self._pool:
            self._pool[instance_id] = CircuitBreakerState()
        return self._pool[instance_id]

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------

    def process_failure(self, instance_id: int) -> tuple[bool, float]:
        """Report a failure for an instance (any endpoint failure blocks the instance).

        Failures are counted consecutively.  On the third consecutive failure the
        circuit trips.  success() or auto_recover() resets failure_count to zero.

        Returns:
            (should_trip, timeout) — caller should trip if ``should_trip`` is True,
            using ``timeout`` as the trip timeout.
        """
        if not self._enabled:
            return (False, 0)

        state = self._get_or_create(instance_id)

        if state.is_open():
            # Already tripped; ignore extra failure reports (race window).
            return (False, 0)

        state.failure_count += 1

        if state.failure_count < self._failure_threshold:
            logger.warning(
                "CircuitBreaker failure #%d: instance_id=%d",
                state.failure_count,
                instance_id,
            )
            return (False, 0)

        return self._trip_state(instance_id, state, f"failure #{state.failure_count} tripped")

    def process_success(self, instance_id: int) -> bool:
        """Report a successful request to an instance.

        Returns True if the success triggered an early recovery from OPEN → CLOSED
        (caller should cancel the recovery timer and publish the state change).
        Returns False otherwise (no state change, or key not found).
        """
        if not self._enabled:
            return False

        state = self._pool.get(instance_id)
        # A delayed success from one rank cannot certify the other endpoints.
        if state is None or state.requires_probe_success:
            return False

        prev_trip = state.trip_count
        prev_timeout = state.current_timeout
        state.trip_count = 0
        state.failure_count = 0
        state.current_timeout = 0

        if state.is_open():
            # Early recovery: a worker that has not yet received the PUB "open"
            # notification reports a success.  Trust the success and re-close
            # the circuit so the instance becomes schedulable immediately.
            state.state = _CB_STATE_CLOSED
            logger.info(
                "CircuitBreaker early-recovered via success: instance_id=%d prev_trip_count=%d prev_timeout=%.0fs",
                instance_id,
                prev_trip,
                prev_timeout,
            )
            return True

        if prev_trip > 0:
            logger.info(
                "CircuitBreaker success reported, resetting: instance_id=%d prev_trip_count=%d",
                instance_id,
                prev_trip,
            )
        return False

    def trip_by_probe(self, instance_id: int, reason: str = "probe_failed") -> tuple[bool, float]:
        """Trip a CLOSED instance proactively after active /health_generate probe failures."""
        if not self._enabled:
            return (False, 0)

        state = self._get_or_create(instance_id)
        if state.is_open():
            return (False, 0)

        state.requires_probe_success = True
        return self._trip_state(instance_id, state, f"active probe tripped: reason={reason}")

    def process_probe_failure(self, instance_id: int) -> float | None:
        """Auto-recovery probe failed; keep the circuit open and retry after the fixed probe interval.
        Returns the next probe interval, or None when the instance is not open.
        """
        if not self._enabled:
            return None
        state = self._pool.get(instance_id)
        if state is None or not state.is_open():
            return None
        state.requires_probe_success = True
        state.trip_count += 1
        timeout = self._probe_interval
        state.current_timeout = timeout
        logger.warning(
            "CircuitBreaker probe failed, keeping open and retrying: instance_id=%d trip_count=%d probe_interval=%.0fs",
            instance_id,
            state.trip_count,
            timeout,
        )
        return timeout

    # ------------------------------------------------------------------
    # Auto-recovery
    # ------------------------------------------------------------------

    def auto_recover(self, instance_id: int) -> bool:
        """Called by recovery timer. Returns True if state was actually recovered."""
        if not self._enabled:
            return False
        state = self._pool.get(instance_id)
        if state is None or not state.is_open():
            return False

        timeout = state.current_timeout
        state.state = _CB_STATE_CLOSED
        state.requires_probe_success = False
        state.failure_count = 0
        state.trip_count = 0
        state.current_timeout = 0
        logger.info(
            "CircuitBreaker auto-recovered: instance_id=%d timeout=%.0fs",
            instance_id,
            timeout,
        )
        return True

    def clear_instance(self, instance_id: int):
        """Remove circuit breaker record for an instance. Returns 1 if cleared, 0 otherwise."""
        existed = instance_id in self._pool
        if existed:
            del self._pool[instance_id]
            logger.info(
                "CircuitBreaker cleared by Controller sync: instance_id=%d",
                instance_id,
            )

    def clear_all(self) -> int:
        """Remove all circuit breaker records. Returns count cleared."""
        count = len(self._pool)
        self._pool.clear()
        if count:
            logger.info("CircuitBreaker cleared all: count=%d", count)
        return count

    def get_open_instance_ids(self) -> list[int]:
        """Return IDs of all currently-open (tripped) instances."""
        return [iid for iid, state in self._pool.items() if state.is_open()]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _trip_state(self, instance_id: int, state: CircuitBreakerState, cause: str) -> tuple[bool, float]:
        state.trip_count += 1
        state.state = _CB_STATE_OPEN
        state.current_timeout = self._probe_interval
        logger.error(
            "CircuitBreaker %s instance_id=%d trip_count=%d probe_interval=%.0fs",
            cause,
            instance_id,
            state.trip_count,
            self._probe_interval,
        )
        return True, self._probe_interval
