# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Coordinator circuit-breaker probe scheduling and endpoint classification."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import NamedTuple

import httpx

from motor.common.generation_probe import GenerationProbe, HealthProbe, ProbeStatus, VllmGenerationProbe
from motor.common.http.http_client import AsyncSafeHTTPSClient
from motor.common.logger import get_logger
from motor.common.resources.endpoint import Endpoint
from motor.common.resources.instance import Instance
from motor.common.utils.net import format_address
from motor.config.tls_config import TLSConfig
from motor.coordinator.domain.circuit_breaker import CircuitBreakerManager
from motor.coordinator.domain.instance_manager import InstanceManager

_Target = frozenset[tuple[int, str, str]] | None
_PROBE_CONFIRM_DELAY_SECS = 1.0
logger = get_logger(__name__)


class _ProbeState(NamedTuple):
    available: Instance | None
    target: _Target
    enabled: bool
    cancel_inflight: bool


_IMMEDIATE = (ProbeStatus.DEAD, ProbeStatus.SLEEPING, ProbeStatus.SCALING, ProbeStatus.TIMEOUT)


class CircuitBreakerProber:
    """Own CLOSED probes and OPEN recovery independently of the engine monitor."""

    def __init__(
        self,
        instance_manager: InstanceManager,
        cb_manager: CircuitBreakerManager,
        tls_config: TLSConfig,
        on_result: Callable[[int, ProbeStatus | None, bool], Awaitable[None]],
        probe_timeout_s: float,
        probe: GenerationProbe | None = None,
    ) -> None:
        self._instance_manager = instance_manager
        self._cb_manager = cb_manager
        self._tls_config = tls_config
        self._on_result = on_result
        self._loop_task: asyncio.Task | None = None
        # Allow vLLM another 5s to return its own 503 after the generation deadline.
        timeout = httpx.Timeout(probe_timeout_s + 5, connect=2)
        self._health = HealthProbe(timeout)
        self._generation = probe or VllmGenerationProbe(probe_timeout_s, timeout, body_timeout=1)
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._tasks: dict[int, asyncio.Task] = {}
        self._heartbeat_only: dict[int, set[str]] = {}

    async def _get_client(self, address: str) -> httpx.AsyncClient:
        # One transport pools connections by origin. Certificate loading must not block Mgmt.
        async with self._client_lock:
            if self._client is None:
                self._client = await asyncio.to_thread(
                    AsyncSafeHTTPSClient.create_client,
                    address=address,
                    tls_config=self._tls_config,
                    keepalive_expiry=self._cb_manager.probe_interval + 5,
                    trust_env=False,
                )
            return self._client

    def start(self) -> None:
        if self._cb_manager.enabled and self._loop_task is None:
            self._loop_task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._cb_manager.probe_interval)
            try:
                self.run_cycle()
            except Exception:
                logger.exception("Active probe cycle failed, retrying next interval")

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        if self._loop_task is not None:
            tasks.append(self._loop_task)
            self._loop_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._heartbeat_only.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _schedule(self, instance_id: int, probe: Callable[..., Awaitable[None]], *args) -> None:
        async def run():
            try:
                await probe(instance_id, *args)
            except asyncio.CancelledError:
                return
            finally:
                # A probe can schedule its own replacement before it finishes.
                if self._tasks.get(instance_id) is asyncio.current_task():
                    del self._tasks[instance_id]

        self.cancel(instance_id)
        self._tasks[instance_id] = asyncio.create_task(run())

    def cancel(self, instance_id: int) -> None:
        task = self._tasks.pop(instance_id, None)
        if task and task is not asyncio.current_task():
            task.cancel()

    def forget(self, instance_id: int) -> None:
        self.cancel(instance_id)
        self._heartbeat_only.pop(instance_id, None)

    def _probe_state(self, iid: int) -> _ProbeState:
        available = self._instance_manager.get_available_instance(iid)
        instance = available or self._instance_manager.find_instance_by_id(iid)
        return _ProbeState(
            available,
            self._probe_target(instance),
            available is not None and not available.recovery_paused,
            bool(instance and instance.cancel_inflight),
        )

    def snapshot_targets(self) -> dict[int, _ProbeState]:
        watched = set(self._tasks).union(self._cb_manager.get_open_instance_ids(), self._heartbeat_only)
        return {iid: self._probe_state(iid) for iid in watched}

    def refresh(self, targets: dict[int, _ProbeState], added: set[int] | None = None) -> list[int]:
        resumed = []
        for iid, previous in targets.items():
            current = self._probe_state(iid)
            # ADD also carries policy updates. A repeated paused ADD still describes the same recovery.
            registered = added and iid in added and current.enabled and current == previous
            replaced = (
                previous.available is not None
                and current.available is not None
                and current.available is not previous.available
            )
            if current.target != previous.target or registered or replaced:
                self.forget(iid)
            elif current.enabled != previous.enabled:
                self.cancel(iid)
            else:
                continue
            if current.enabled and self._cb_manager.is_open(iid):
                self.schedule_recovery(iid, 0)
                if not previous.enabled:
                    resumed.append(iid)
        return resumed

    async def _probe_endpoint(
        self, instance_id: int, endpoint: Endpoint, probe: GenerationProbe, client: httpx.AsyncClient
    ) -> ProbeStatus:
        address = format_address(endpoint.ip, endpoint.business_port)
        try:
            origin = f"{client.base_url.scheme}://{address}"
            if address in self._heartbeat_only.get(instance_id, ()):
                probe = self._health
            result = await probe.probe(client, origin)
            if result.status == ProbeStatus.UNSUPPORTED:
                self._heartbeat_only.setdefault(instance_id, set()).add(address)
                logger.warning("Instance %d endpoint %s: %s, using /health", instance_id, address, result.detail)
                result = await self._health.probe(client, origin)
            if result.status != ProbeStatus.OK:
                logger.warning(
                    "Probe failed: instance_id=%d endpoint_id=%s endpoint=%s status=%s detail=%s",
                    instance_id,
                    endpoint.id,
                    address,
                    result.status,
                    result.detail,
                )
            return result.status
        except Exception as exc:
            status = ProbeStatus.TIMEOUT if isinstance(exc, httpx.ReadTimeout) else ProbeStatus.ERROR
            logger.warning(
                "Probe failed: instance_id=%d endpoint=%s status=%s error=%r", instance_id, address, status, exc
            )
            return status

    def schedule_recovery(self, instance_id: int, timeout: float) -> None:
        self._schedule(instance_id, self._auto_recover, timeout)

    async def _auto_recover(self, instance_id: int, timeout: float) -> None:
        """Recovery timer callback. Report the result to the dispatcher."""
        await asyncio.sleep(timeout)
        status = await self._probe_instance_status(instance_id)
        if status is not None or self._instance_manager.find_instance_by_id(instance_id) is None:
            await self._on_result(instance_id, status, True)
        elif self._cb_manager.is_open(instance_id) and self._probe_state(instance_id).enabled:
            # No probe result: retry without counting a local failure against the engine.
            self.schedule_recovery(instance_id, self._cb_manager.probe_interval)

    async def _probe_instance_status(self, instance_id: int) -> ProbeStatus | None:
        """Probe every endpoint of an instance and return the aggregated status category."""
        instance = self._instance_manager.get_available_instance(instance_id)
        if instance is None or instance.recovery_paused:
            return None
        endpoints = instance.get_all_endpoints()
        if not endpoints:
            logger.warning(
                "CircuitBreaker probe: instance_id=%d has no endpoint",
                instance_id,
            )
            return ProbeStatus.ERROR
        address = format_address(endpoints[0].ip, endpoints[0].business_port)
        try:
            client = await self._get_client(address)
        except Exception as exc:
            logger.warning("Skipping probe for instance %d: HTTP client initialization failed: %r", instance_id, exc)
            return None

        probe = self._health if (instance.engine_type or "").lower() == "sglang" else self._generation
        tasks = [asyncio.create_task(self._probe_endpoint(instance_id, ep, probe, client)) for ep in endpoints]
        outcome = ProbeStatus.OK
        try:
            for completed in asyncio.as_completed(tasks):
                status = await completed
                if status in _IMMEDIATE:
                    return status
                if status != ProbeStatus.OK:
                    outcome = status
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return outcome

    @staticmethod
    def _probe_target(instance: Instance | None) -> _Target:
        if instance is None:
            return None
        return frozenset((ep.id, ep.ip, ep.business_port) for ep in instance.get_all_endpoints())

    async def _probe_closed_instance(
        self,
        instance_id: int,
        target: _Target,
        delay_s: float,
    ) -> None:
        """Actively probe a CLOSED instance and trip it after failure-typed confirmation."""
        if delay_s:
            await asyncio.sleep(delay_s)
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(_PROBE_CONFIRM_DELAY_SECS)
            if not self._cb_manager.is_closed(instance_id):
                return
            status = await self._probe_instance_status(instance_id)
            if status in (None, ProbeStatus.OK):
                return
            if status in _IMMEDIATE:
                break

        current = self._instance_manager.get_available_instance(instance_id)
        if current is None or current.recovery_paused or self._probe_target(current) != target:
            return
        await self._on_result(instance_id, status, False)

    def run_cycle(self) -> None:
        """Spawn active probes for all eligible CLOSED instances."""
        if not self._cb_manager.enabled:
            return
        instances = self._instance_manager.get_available_instances(None)
        spread = min(self._cb_manager.probe_interval, 5.0)
        for index, (instance_id, instance) in enumerate(instances.items()):
            if instance.recovery_paused or not self._cb_manager.is_closed(instance_id):
                continue
            if instance_id in self._tasks:
                continue
            delay = spread * index / len(instances)
            self._schedule(instance_id, self._probe_closed_instance, self._probe_target(instance), delay)
