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

from motor.common.resources.endpoint import Workload
from motor.common.resources.instance import Instance, PDRole
from motor.coordinator.scheduler.allocate_arbitration import ArbitrationContext
from motor.coordinator.scheduler.runtime.dual_worker import LocalWorkloadNotifier, RemoteWorkloadView
from motor.coordinator.scheduler.runtime.dual_workload_protocol import WorkloadEntry, endpoint_identity
from motor.coordinator.scheduler.runtime.scheduler_client import (
    AsyncSchedulerClient,
    SchedulerClientConfig,
    _SchedulerInstanceCache,
)


class DualSchedulerInstanceCache(_SchedulerInstanceCache):
    def __init__(self):
        super().__init__()
        self._local_active_tokens: dict[tuple[PDRole, int, int], float] = {}
        self._remote_active_tokens: dict[tuple[PDRole, int, int], float] = {}

    def patch_workload_from_shm(
        self,
        instance_id: int,
        endpoint_id: int,
        role: PDRole,
        active_tokens: float,
    ) -> None:
        """Replace the local ledger value while preserving the remote overlay."""
        key = (role, instance_id, endpoint_id)
        if key not in self._local_active_tokens:
            return
        self._local_active_tokens[key] = active_tokens
        effective_tokens = active_tokens + self._remote_active_tokens.get(key, 0.0)
        super().patch_workload_from_shm(instance_id, endpoint_id, role, effective_tokens)

    def replace_remote_workload(
        self,
        entries: tuple[WorkloadEntry, ...],
        role: PDRole | None,
        *,
        partial: bool = False,
    ) -> None:
        """Replace the role overlay or just the explicitly changed endpoints."""
        roles = (role,) if role is not None else (PDRole.ROLE_E, PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_U)
        desired: dict[tuple[PDRole, int, int], float] = {}
        for entry in entries:
            instance_id = int(entry["instance_id"])
            endpoint_id = int(entry["endpoint_id"])
            cached_endpoint = self._endpoint_map.get((instance_id, endpoint_id))
            if cached_endpoint is None or endpoint_identity(cached_endpoint) != str(entry["endpoint_identity"]):
                continue
            for candidate_role in roles:
                if instance_id in self._instance_map.get(candidate_role, {}):
                    desired[(candidate_role, instance_id, endpoint_id)] = float(entry["active_tokens"])
                    break

        if partial:
            scoped_existing = {
                (candidate_role, entry["instance_id"], entry["endpoint_id"])
                for entry in entries
                for candidate_role in roles
                if (candidate_role, entry["instance_id"], entry["endpoint_id"]) in self._remote_active_tokens
            }
        else:
            scoped_existing = {key for key in self._remote_active_tokens if role is None or key[0] == role}
        for workload_key in scoped_existing | set(desired):
            candidate_role, instance_id, endpoint_id = workload_key
            cached_instance = self._instance_map.get(candidate_role, {}).get(instance_id)
            cached_endpoint = self._endpoint_map.get((instance_id, endpoint_id))
            if cached_instance is None or cached_endpoint is None:
                self._remote_active_tokens.pop(workload_key, None)
                self._local_active_tokens.pop(workload_key, None)
                continue
            previous_tokens = self._remote_active_tokens.get(workload_key, 0.0)
            current_tokens = desired.get(workload_key, 0.0)
            delta = current_tokens - previous_tokens
            if delta:
                if cached_endpoint.workload is None:
                    cached_endpoint.workload = Workload()
                if cached_instance.gathered_workload is None:
                    cached_instance.gathered_workload = Workload()
                cached_endpoint.workload.active_tokens += delta
                cached_instance.gathered_workload.active_tokens += delta
            if current_tokens:
                self._remote_active_tokens[workload_key] = current_tokens
            else:
                self._remote_active_tokens.pop(workload_key, None)

    def local_active_tokens(self, role: PDRole, instance_id: int, endpoint_id: int) -> float:
        """Return the local value captured with the scheduling snapshot."""
        workload_key = (role, instance_id, endpoint_id)
        if workload_key not in self._local_active_tokens:
            raise RuntimeError(f"local workload is unavailable for instance={instance_id} endpoint={endpoint_id}")
        return self._local_active_tokens[workload_key]

    def add_remote_instance_totals(self, totals: dict[int, float]) -> None:
        for (_, instance_id, _), tokens in self._remote_active_tokens.items():
            totals[instance_id] = totals.get(instance_id, 0.0) + tokens

    def _drop_workload_state(self, instance_id: int, role: PDRole | None = None) -> None:
        for workload_state in (self._local_active_tokens, self._remote_active_tokens):
            stale_keys = [key for key in workload_state if key[1] == instance_id and (role is None or key[0] == role)]
            for key in stale_keys:
                workload_state.pop(key, None)

    def _record_local_load(self, inst: Instance, role: PDRole) -> None:
        for pod_eps in (inst.endpoints or {}).values():
            for ep in (pod_eps or {}).values():
                self._local_active_tokens[(role, inst.id, ep.id)] = float(
                    ep.workload.active_tokens if ep.workload is not None else 0.0
                )

    def _apply_role_under_lock(self, role: PDRole, instances: list[Instance]) -> None:
        for instance_id in self._instance_map.get(role, {}):
            self._drop_workload_state(instance_id, role)
        super()._apply_role_under_lock(role, instances)
        for inst in instances:
            self._record_local_load(inst, role)

    async def apply_add(self, instances: list[Instance]) -> bool:
        if not await super().apply_add(instances):
            return False
        # Keep the overlay in sync before yielding to another cache operation.
        for inst in instances:
            self._drop_workload_state(inst.id)
            self._record_local_load(inst, self._role_of(inst))
        return True

    async def apply_remove(self, instances: list[Instance]) -> None:
        await super().apply_remove(instances)
        for inst in instances:
            self._drop_workload_state(inst.id)


class DualAsyncSchedulerClient(AsyncSchedulerClient):
    @staticmethod
    def _create_cache() -> DualSchedulerInstanceCache:
        return DualSchedulerInstanceCache()

    def __init__(self, config: SchedulerClientConfig):
        super().__init__(config)
        self._remote_workload = RemoteWorkloadView()
        self._workload_notifier = LocalWorkloadNotifier() if config.enable_incremental_sync else None
        self._enable_staggered_scheduling = config.enable_staggered_scheduling
        self._stagger_score_tolerance = config.stagger_score_tolerance

    def _allocation_expected_tokens(self, role: PDRole, instance_id: int, endpoint_id: int, load: float) -> float:
        return self._cache.local_active_tokens(role, instance_id, endpoint_id)

    def _on_workload_changed(self) -> None:
        if self._workload_notifier is not None:
            self._workload_notifier.notify(self._workload_reader.shm_name)

    def _on_instances_replaced(self, role: PDRole | None) -> None:
        # Both ADD and full fetches replace objects even when the remote revision is unchanged.
        if self._workload_reader is not None:
            self._workload_reader.read_and_patch_cache(self._cache, role=role)
        self._remote_workload.apply_to_cache(self._cache, role)

    async def disconnect(self) -> None:
        try:
            await super().disconnect()
        finally:
            if self._workload_notifier is not None:
                self._workload_notifier.close()

    def _instance_active_tokens(self) -> dict[int, float]:
        tokens = super()._instance_active_tokens()
        self._cache.add_remote_instance_totals(tokens)
        return tokens

    async def _on_remote_workload_change(self, payload: dict) -> None:
        """Apply accepted changes only. Instance rebuilds still replay the full book."""
        if not self._remote_workload.update(payload):
            return
        if payload.get("kind") == "delta":
            self._remote_workload.apply_to_cache(self._cache, None, incremental=True)
        else:
            self._remote_workload.apply_to_cache(self._cache, None)

    def _arbitration_context(self, role: PDRole | None = None) -> ArbitrationContext:
        ctx = super()._arbitration_context(role)
        if self._enable_staggered_scheduling and role in (PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_U):
            ctx.stagger_preference = self._remote_workload.reverse_preference
            ctx.stagger_score_tolerance = self._stagger_score_tolerance
        return ctx
