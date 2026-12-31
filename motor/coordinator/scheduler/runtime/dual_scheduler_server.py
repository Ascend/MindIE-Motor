# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from __future__ import annotations

from typing import Callable

import msgspec

from motor.common.resources.endpoint import Endpoint
from motor.common.resources.instance import PDRole
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.domain.instance_manager import InstanceManager
from motor.coordinator.scheduler.runtime.dual_active import DualActiveWorkloadSync, workload_delta
from motor.coordinator.scheduler.runtime.dual_workload_protocol import (
    MAX_REMOTE_WORKLOAD_ENTRIES,
    WorkloadView,
    endpoint_identity,
)
from motor.coordinator.scheduler.runtime.scheduler_metrics import SchedulerMetricsSnapshot
from motor.coordinator.scheduler.runtime.scheduler_server import AsyncSchedulerServer
from motor.coordinator.scheduler.runtime.zmq_protocol import REMOTE_WORKLOAD_TOPIC


class DualAsyncSchedulerServer(AsyncSchedulerServer):
    def __init__(
        self,
        config: CoordinatorConfig,
        frontend_address: str = "ipc:///tmp/scheduler_frontend",
        *,
        instance_manager: InstanceManager | None = None,
    ):
        super().__init__(config, frontend_address, instance_manager=instance_manager)
        self._dual_workload_sync: DualActiveWorkloadSync | None = None
        self._remote_workload_view: WorkloadView | None = None

    async def stop(self):
        self._stop_event.set()
        try:
            if self._dual_workload_sync is not None:
                await self._dual_workload_sync.stop()
                self._dual_workload_sync = None
        finally:
            await super().stop()
            self._remote_workload_view = None

    async def _start_workload_sync(self, shm_name: str) -> Callable[[], WorkloadView]:
        self._dual_workload_sync = DualActiveWorkloadSync(
            self.config.dual_active_config,
            self._build_local_workload_snapshot,
            self._on_remote_workload_view,
            shm_name,
            self._local_endpoint_identities,
        )
        self._remote_workload_view = self._dual_workload_sync.current_view
        await self._dual_workload_sync.start()
        return self._get_remote_workload_view

    def _local_endpoint_identities(self) -> dict[tuple[int, int], str]:
        return {
            (instance.id, endpoint.id): endpoint_identity(endpoint)
            for instance in self.instance_manager.get_available_instances(None).values()
            for endpoint in instance.get_all_endpoints()
        }

    def _build_local_workload_snapshot(self) -> list[dict] | None:
        """Read only this Coordinator's CAS ledger for peer publication."""
        if self._workload_writer is None:
            return None
        tokens_by_endpoint = self._workload_writer.read_endpoint_workload()
        if tokens_by_endpoint is None:
            return None
        entries: list[dict] = []
        seen: set[tuple[int, int]] = set()
        for role in (PDRole.ROLE_E, PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_U):
            for instance in self.instance_manager.get_available_instances(role).values():
                for endpoint in instance.get_all_endpoints():
                    pair = (instance.id, endpoint.id)
                    if pair in seen:
                        continue
                    seen.add(pair)
                    active_tokens = tokens_by_endpoint.get(pair, (0.0, 0, 0))[0]
                    entries.append(
                        {
                            "instance_id": instance.id,
                            "endpoint_id": endpoint.id,
                            "endpoint_identity": endpoint_identity(endpoint),
                            "active_tokens": active_tokens,
                        }
                    )
        return entries

    def _remote_metric_lookup(self, snapshot: SchedulerMetricsSnapshot) -> Callable[[int, Endpoint], float]:
        # Pin one immutable view for the entire metrics collection cycle.
        view = self._get_remote_workload_view()
        snapshot.peer_sync_up = view["reverse_preference"] is not None
        tokens = {
            (entry["instance_id"], entry["endpoint_id"], entry["endpoint_identity"]): entry["active_tokens"]
            for entry in view["entries"]
        }
        return lambda iid, ep: tokens.get((iid, ep.id, endpoint_identity(ep)), 0.0)

    def _get_remote_workload_view(self) -> WorkloadView:
        if self._remote_workload_view is None:
            raise RuntimeError("remote workload view is unavailable in dual mode")
        return self._remote_workload_view

    async def _on_remote_workload_view(self, view: WorkloadView) -> None:
        """Keep full bootstrap/metrics state. Repeated periodic views repair missed PUBs."""
        previous = self._remote_workload_view
        self._remote_workload_view = view
        if self._pub_socket is None:
            raise RuntimeError("local workload PUB socket is unavailable")
        message = view
        if (
            self.config.dual_active_config.enable_incremental_sync
            and previous is not None
            and previous["view_id"] == view["view_id"]
            and previous["revision"] > 0
            and previous["revision"] + 1 == view["revision"]
        ):
            changes = workload_delta(
                {(e["instance_id"], e["endpoint_id"]): e for e in previous["entries"]},
                {(e["instance_id"], e["endpoint_id"]): e for e in view["entries"]},
            )
            if len(changes) <= MAX_REMOTE_WORKLOAD_ENTRIES:
                message = {**view, "kind": "delta", "entries": changes}
        await self._pub_socket.send_multipart([REMOTE_WORKLOAD_TOPIC, msgspec.msgpack.encode(message)])
