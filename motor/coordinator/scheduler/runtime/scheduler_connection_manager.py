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
Scheduler client connection lifecycle.
Creates, connects, disconnects SchedulerClient for ManagementServer/InferenceServer and tests.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from motor.common.logger import get_logger
from motor.config.coordinator import CoordinatorConfig, DEFAULT_SCHEDULER_PROCESS_CONFIG
from motor.coordinator.scheduler.runtime.scheduler_client import (
    AsyncSchedulerClient as SchedulerClient,
    SchedulerClientConfig,
)

logger = get_logger(__name__)

_CONNECT_MAX_RETRIES = 3
_CONNECT_RETRY_SLEEP = 1.0


class SchedulerConnectionManager:
    """
    Manages SchedulerClient creation and connect/disconnect lifecycle.
    """

    def __init__(
        self,
        client: Any | None = None,
        client_config: Any | None = None,
    ) -> None:
        self._client = client
        self._client_config = client_config
        self._connected = False  # True only after connect(); False after disconnect(); disconnect is idempotent
        self._reconnect_task: asyncio.Task | None = None

    @classmethod
    def from_config(
        cls,
        coordinator_config: CoordinatorConfig,
        on_instance_refreshed: Callable[[list[tuple[str, str]]], Awaitable[None]] | None = None,
    ) -> SchedulerConnectionManager:
        """
        Build SchedulerClient from CoordinatorConfig and return Manager.
        Same construction logic as used by ManagementServer/InferenceServer.
        """
        scheduler_config = DEFAULT_SCHEDULER_PROCESS_CONFIG
        inference_workers_config = coordinator_config.inference_workers_config

        if coordinator_config.worker_index is not None:
            client_index = coordinator_config.worker_index
            client_count = inference_workers_config.num_workers
        else:
            client_index = 0
            client_count = 1

        client_config = SchedulerClientConfig(
            scheduler_address=scheduler_config.frontend_address,
            instance_pub_address=scheduler_config.instance_pub_address,
            timeout=scheduler_config.timeout,
            reconnect_interval=scheduler_config.reconnect_interval,
            prefill_scheduler_type=coordinator_config.scheduler_config.prefill_scheduler_type.value,
            decode_scheduler_type=coordinator_config.scheduler_config.decode_scheduler_type.value,
            policy_plugin=(
                coordinator_config.scheduler_config.policy_plugin
                if coordinator_config.worker_index is not None
                else None
            ),
            render_enabled=bool(getattr(getattr(coordinator_config, "render_config", None), "enable", False)),
            session_affinity_rebalance=coordinator_config.scheduler_config.session_affinity_rebalance,
            client_index=client_index,
            client_count=client_count,
            endpoint_instance_score_weight=(coordinator_config.scheduler_config.endpoint_instance_score_weight),
            dynamic_bucket_length_scales=coordinator_config.scheduler_config.dynamic_bucket_length_scales,
            dynamic_bucket_load_scales=coordinator_config.scheduler_config.dynamic_bucket_load_scales,
            dynamic_bucket_boundaries=coordinator_config.scheduler_config.dynamic_bucket_boundaries,
            dynamic_bucket_medians=coordinator_config.scheduler_config.dynamic_bucket_medians,
            dynamic_bucket_counts=coordinator_config.scheduler_config.dynamic_bucket_counts,
            dynamic_bucket_legacy_layout=coordinator_config.scheduler_config.dynamic_bucket_legacy_layout,
            kv_affinity=coordinator_config.scheduler_config.kv_affinity,
            dp_stats_window=coordinator_config.scheduler_config.dp_stats_window,
            priority_load_threshold=coordinator_config.scheduler_config.priority_load_threshold,
            priority_admission_level=coordinator_config.scheduler_config.priority_admission_level,
            affinity_load_gate_ratio=coordinator_config.scheduler_config.affinity_load_gate_ratio,
            log_dp_stats=coordinator_config.worker_index is not None,
            tls_config=coordinator_config.infer_tls_config,
            on_instance_refreshed=on_instance_refreshed,
            kvc_lifecycle=coordinator_config.kvc_lifecycle_config,
        )
        if coordinator_config.dual_active_enabled:
            client_config.dual_active_enabled = True
            dual = coordinator_config.dual_active_config
            client_config.enable_incremental_sync = dual.enable_incremental_sync
            client_config.enable_staggered_scheduling = dual.enable_staggered_scheduling
            client_config.stagger_score_tolerance = dual.stagger_score_tolerance
        client = SchedulerClient(client_config)
        return cls(client=client, client_config=scheduler_config)

    async def connect(self) -> None:
        """Connect Scheduler client (with retries; no exception on failure so service can keep starting)."""
        if not self._client or not self._client_config:
            return
        for i in range(_CONNECT_MAX_RETRIES):
            try:
                connected = await self._client.connect()
                if connected:
                    self._connected = True
                    logger.info(
                        "Scheduler client connected to %s",
                        self._client_config.frontend_address,
                    )
                    return
                logger.warning(
                    "Failed to connect to scheduler process (attempt %d/%d)",
                    i + 1,
                    _CONNECT_MAX_RETRIES,
                )
            except Exception as e:
                logger.error(
                    "Error connecting to scheduler process (attempt %d/%d): %s",
                    i + 1,
                    _CONNECT_MAX_RETRIES,
                    e,
                )
            if i < _CONNECT_MAX_RETRIES - 1:
                await asyncio.sleep(_CONNECT_RETRY_SLEEP)
        logger.error(
            "Failed to connect to scheduler process after %d retries; retrying in background every %.1fs",
            _CONNECT_MAX_RETRIES,
            self._reconnect_interval(),
        )
        self._start_background_reconnect()

    def _reconnect_interval(self) -> float:
        interval = getattr(self._client_config, "reconnect_interval", None)
        try:
            return float(interval) if interval else 5.0
        except (TypeError, ValueError):
            return 5.0

    def _start_background_reconnect(self) -> None:
        """Keep retrying connect() in the background once the initial retry budget is exhausted."""
        if not self._client:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._background_reconnect_loop())

    async def _background_reconnect_loop(self) -> None:
        interval = self._reconnect_interval()
        try:
            while not self._connected:
                await asyncio.sleep(interval)
                if self._connected:
                    return
                try:
                    connected = await self._client.connect()
                except Exception as e:
                    logger.debug("Background scheduler reconnect attempt failed: %s", e)
                    continue
                if connected:
                    self._connected = True
                    logger.info(
                        "Scheduler client reconnected (background retry) to %s",
                        getattr(self._client_config, "frontend_address", None),
                    )
                    return
        except asyncio.CancelledError:
            pass

    async def ensure_connected(self) -> None:
        if self._connected:
            return
        await self.connect()

    async def disconnect(self) -> None:
        """Disconnect Scheduler client (idempotent: only first call does work)."""
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        if not self._client or not self._connected:
            return
        try:
            await self._client.disconnect()
            logger.info("Scheduler client disconnected")
        except Exception as e:
            logger.warning("Error disconnecting scheduler client: %s", e)
        finally:
            self._connected = False

    def get_client(self):
        """Return current SchedulerClient when connected; None otherwise."""
        return self._client if self._connected else None
