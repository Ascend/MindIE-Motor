# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from motor.common.logger import get_logger
from motor.common.logger.rate_limited_logger import RateLimitedLogger
from motor.common.resources.instance import Instance, PDRole, Workload, Endpoint
from motor.common.resources.http_msg_spec import EventType
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.domain.scheduling import InstanceReadiness, readiness_from_instances
from motor.coordinator.api_client.conductor_api_client import ConductorApiClient


TYPE_SCHEDULER = "schedule"
TYPE_MGMT = "mgmt"
TYPE_OBS = "obs"

logger = get_logger(__name__)
_rl = RateLimitedLogger(logger)


class InstanceIdConflictError(ValueError):
    """Raised when an instance ID is already owned by a different instance identity."""


def _endpoint_identity(
    instance: Instance,
) -> tuple[tuple[str, int, str, str, int | None, int | None, int | None, bool], ...]:
    """Return stable endpoint structural fields, excluding runtime health and workload state."""
    return tuple(
        sorted(
            (
                pod_ip,
                endpoint.id,
                endpoint.ip,
                str(endpoint.business_port),
                endpoint.bootstrap_port,
                endpoint.kv_events_port,
                endpoint.kv_replay_port,
                endpoint.headless,
            )
            for pod_ip, pod_endpoints in (instance.endpoints or {}).items()
            for endpoint in (pod_endpoints or {}).values()
        )
    )


def _update_recovery_policy(existing: Instance, new: Instance) -> bool:
    """Publish policy-only changes without resetting endpoint workload or circuit state."""
    changed = False
    for name in ("recovery_paused", "cancel_inflight"):
        value = getattr(new, name)
        if getattr(existing, name) != value:
            setattr(existing, name, value)
            changed = True
    return changed


def _same_add_identity(existing: Instance, new: Instance) -> bool:
    return (
        existing.role == new.role
        and existing.job_name == new.job_name
        and _endpoint_identity(existing) == _endpoint_identity(new)
    )


def _delete_endpoint_identity(instance: Instance) -> tuple[tuple[str, str, int, bool], ...]:
    """Return physical endpoint identity without order-derived endpoint IDs or map keys."""
    return tuple(
        sorted(
            (
                endpoint.ip,
                str(endpoint.business_port),
                endpoint.bootstrap_port or 0,
                endpoint.headless,
            )
            for pod_endpoints in (instance.endpoints or {}).values()
            for endpoint in (pod_endpoints or {}).values()
        )
    )


def _same_delete_identity(existing: Instance, requested: Instance) -> bool:
    return existing.role == requested.role and _delete_endpoint_identity(existing) == _delete_endpoint_identity(
        requested
    )


def _role_to_pdrole(role: PDRole | str) -> PDRole:
    """Normalize role to PDRole for use as _available_role_pools key (avoid str/enum key mismatch)."""
    return PDRole(role) if isinstance(role, str) else role


def _clamp_workload_floor(workload: Workload) -> bool:
    """Clamp negative workload fields to 0 in place. Returns True if any field was clamped."""
    floored = False
    if workload.active_tokens < 0:
        workload.active_tokens = 0.0
        floored = True
    return floored


def _rebuild_instance_workload(instance: Instance) -> bool:
    """Rebuild an instance workload from its endpoint ledgers and floor invalid values."""
    active_tokens = 0.0
    floored = False
    for pod_endpoints in (instance.endpoints or {}).values():
        for endpoint in (pod_endpoints or {}).values():
            if endpoint.workload is None:
                endpoint.workload = Workload()
            floored = _clamp_workload_floor(endpoint.workload) or floored
            active_tokens += endpoint.workload.active_tokens
    instance.gathered_workload = Workload(
        active_tokens=active_tokens,
    )
    return floored


class UpdateInstanceMode(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"

    def __repr__(self) -> str:
        return str.__repr__(self.value)


class InstanceManager:
    """
    Available/unavailable instance pools; workload updates. Implements
    InstanceProvider. Created explicitly and injected; no singleton.
    """

    def __init__(self, config: CoordinatorConfig | None = None, typename: str = TYPE_SCHEDULER):
        if config is None:
            config = CoordinatorConfig()
        self._lock = asyncio.Lock()
        self.typename = typename
        self._workload_locks: dict[int, asyncio.Lock] = {}
        self._available_pool: dict[int, Instance] = {}
        self._unavailable_pool: dict[int, Instance] = {}
        self._paused_pool: dict[int, Instance] = {}

        self._encode_pool: dict[int, Instance] = {}
        self._prefill_pool: dict[int, Instance] = {}
        self._decode_pool: dict[int, Instance] = {}
        self._hybrid_pool: dict[int, Instance] = {}

        self._available_role_pools = {
            PDRole.ROLE_E: self._encode_pool,
            PDRole.ROLE_P: self._prefill_pool,
            PDRole.ROLE_D: self._decode_pool,
            PDRole.ROLE_U: self._hybrid_pool,
        }
        # instance_id -> {endpoint_id -> Endpoint} for update_instance_workload O(1) lookup
        self._endpoint_id_cache: dict[int, dict[int, Endpoint]] = {}
        logger.info("InstanceManager started.")

    def get_required_instances_status(self) -> InstanceReadiness:
        """Return readiness inferred from roles and compatible dispatch capabilities."""
        instances = (
            *self._encode_pool.values(),
            *self._prefill_pool.values(),
            *self._decode_pool.values(),
            *self._hybrid_pool.values(),
        )
        return readiness_from_instances(instances)

    def has_required_instances(self) -> bool:
        """True when the current instance topology can serve requests."""
        return self.get_required_instances_status().is_run()

    async def stop(self) -> None:
        """
        Stop instance_manager, delete all info.

        :returns:
        """
        async with self._lock:
            self._available_pool = {}
            self._unavailable_pool = {}
            self._paused_pool = {}
            self._encode_pool = {}
            self._prefill_pool = {}
            self._decode_pool = {}
            self._hybrid_pool = {}
            self._available_role_pools = {
                PDRole.ROLE_E: self._encode_pool,
                PDRole.ROLE_P: self._prefill_pool,
                PDRole.ROLE_D: self._decode_pool,
                PDRole.ROLE_U: self._hybrid_pool,
            }
            self._workload_locks.clear()
            self._endpoint_id_cache.clear()
        logger.info("InstanceManager stopped.")

    def get_available_instance(self, instance_id: int) -> Instance | None:
        """Look up a single available instance without copying the role pools."""
        return self._available_pool.get(instance_id)

    def get_available_instances(self, role: PDRole | None = None) -> Mapping[int, Instance]:
        """
        Return read-only view, zero-copy; caller must not mutate.
        role=None means all roles (for GET_AVAILABLE_INSTANCES without role or hybrid).
        """
        # no need to lock here, asynchrony is acceptable
        if role is None:
            merged = {
                **self._encode_pool,
                **self._prefill_pool,
                **self._decode_pool,
                **self._hybrid_pool,
            }
            return MappingProxyType(merged)
        instance_pool = self._available_role_pools.get(role)
        if instance_pool is None:
            logger.error("Unknown role: %s, while getting available instances", role)
            return MappingProxyType({})
        return MappingProxyType(instance_pool)

    async def get_all_instances(self) -> tuple[dict[int, Instance], dict[int, Instance]]:
        # Hold lock only for items() snapshot; build dict outside to shorten lock hold
        async with self._lock:
            avail_items = list(self._available_pool.items())
            unavail_items = list(self._unavailable_pool.items())
        return dict(avail_items), dict(unavail_items)

    async def snapshot_instances(self) -> list[Instance]:
        """Snapshot available, unavailable and paused instances."""
        async with self._lock:
            return [
                *self._available_pool.values(),
                *self._unavailable_pool.values(),
                *self._paused_pool.values(),
            ]

    def is_paused(self, instance_id: int) -> bool:
        instance = self._available_pool.get(instance_id)
        return instance_id in self._paused_pool or (instance is not None and instance.recovery_paused)

    def get_tracked_instance_pool(self, instance_id: int) -> str | None:
        if instance_id in self._available_pool:
            return "available"
        if instance_id in self._unavailable_pool:
            return "unavailable"
        if instance_id in self._paused_pool:
            return "paused"
        return None

    async def validate_refresh_instances(self, event_type: EventType, instances: list[Instance]) -> None:
        """Validate an instance refresh without modifying pools."""
        async with self._lock:
            self._validate_refresh_instances(event_type, instances)

    def update_instance_workload_sync(
        self,
        instance_id: int,
        endpoint_id: int,
        workload_change: Workload,
    ) -> tuple[PDRole | None, Workload | None]:
        """Synchronously update workload and return the endpoint's new workload."""
        instance = self._available_pool.get(instance_id)
        if instance is None:
            logger.warning("Instance ID %s not found in available pool while updating workload", instance_id)
            return (None, None)
        ep_cache = self._endpoint_id_cache.get(instance_id)
        if ep_cache is None:
            ep_cache = {}
            for pod_eps in (instance.endpoints or {}).values():
                for ep in (pod_eps or {}).values():
                    ep_cache[ep.id] = ep
            self._endpoint_id_cache[instance_id] = ep_cache
        endpoint = ep_cache.get(endpoint_id)
        if endpoint is None:
            logger.warning(
                "Endpoint ID %s not found in instance ID %s while updating workload",
                endpoint_id,
                instance_id,
            )
            return (None, None)
        endpoint.workload += workload_change
        # Ledger floor: workload is an unbounded signed accumulator updated by ALLOCATION(+) /
        # RELEASE(-) deltas. A release that exceeds the endpoint's outstanding allocation (e.g. a
        # duplicated/late release, or one whose allocation was reset) would drive the counter
        # negative and make this endpoint a permanent minimum-score scheduling magnet. Clamp to
        # zero so it self-heals, and warn (rate-limited) so the reconciliation gap stays visible.
        if _clamp_workload_floor(endpoint.workload):
            # Over-release path (rare): rebuild the aggregate from the endpoint ledgers so a floored
            # endpoint can't hide positive load on its siblings. Independently flooring the aggregate
            # would mask that sibling load.
            _rebuild_instance_workload(instance)
            _rl.error_window(
                f"workload_floor:{instance_id}:{endpoint_id}",
                "Workload floored to 0 (release exceeded allocation, accounting gap) "
                f"instance_id={instance_id} endpoint_id={endpoint_id} "
                f"change=(tokens={workload_change.active_tokens})",
                window_sec=60,
                level="WARNING",
            )
        else:
            # Fast path: the endpoint ledger stayed non-negative, so the invariant
            # gathered_workload == sum(endpoint ledgers) still holds; maintain it in O(1) instead of
            # rescanning every endpoint of the instance on this hot path.
            instance.gathered_workload += workload_change
        logger.debug(
            "Updated workload instance_id=%s endpoint_id=%s",
            instance_id,
            endpoint_id,
        )
        role = _role_to_pdrole(instance.role) if instance.role else PDRole.ROLE_U
        return (role, endpoint.workload)

    async def update_instance_workload(self, instance_id: int, endpoint_id: int, workload_change: Workload) -> None:
        """Update workload of instance and its endpoint in pool (ids only). O(1) lookup via _endpoint_id_cache."""
        self.update_instance_workload_sync(instance_id, endpoint_id, workload_change)

    def get_endpoint_workload_sync(self, instance_id: int, endpoint_id: int) -> tuple[PDRole | None, Workload | None]:
        """
        Get role and workload for endpoint by instance_id and endpoint_id.

        Returns:
            (role, workload): (instance.role, endpoint.workload) if found;
            (None, None) if instance or endpoint does not exist.
        """
        instance = self._available_pool.get(instance_id)
        if instance is None:
            return (None, None)
        ep_cache = self._endpoint_id_cache.get(instance_id)
        if ep_cache is None:
            ep_cache = {}
            for pod_eps in (instance.endpoints or {}).values():
                for ep in (pod_eps or {}).values():
                    ep_cache[ep.id] = ep
            self._endpoint_id_cache[instance_id] = ep_cache
        endpoint = ep_cache.get(endpoint_id)
        if endpoint is None:
            return (None, None)
        role = _role_to_pdrole(instance.role) if instance.role else PDRole.ROLE_U
        return (role, endpoint.workload)

    async def get_endpoint_workload(self, instance_id: int, endpoint_id: int) -> tuple[PDRole | None, Workload | None]:
        """
        Get role and workload for endpoint by instance_id and endpoint_id.

        Returns:
            (role, workload): (instance.role, endpoint.workload) if found;
            (None, None) if instance or endpoint does not exist.
        """
        return self.get_endpoint_workload_sync(instance_id, endpoint_id)

    async def has_instance_endpoint(self, instance_id: int, endpoint_id: int) -> bool:
        """Check if (instance_id, endpoint_id) exists in available pool. For ALLOCATE_ONLY validation."""
        async with self._lock:
            instance = self._available_pool.get(instance_id)
            if instance is None:
                return False
            ep_cache = self._endpoint_id_cache.get(instance_id)
            if ep_cache is None:
                for pod_eps in (instance.endpoints or {}).values():
                    for ep in (pod_eps or {}).values():
                        if ep.id == endpoint_id:
                            return True
                return False
            return endpoint_id in ep_cache

    async def delete_unavailable_instance(self, instance_id: int) -> None:
        async with self._lock:
            if instance_id not in self._unavailable_pool:
                logger.warning("Instance ID %s not found in unavailable instance pool yet, cannot delete", instance_id)
                return

            del self._unavailable_pool[instance_id]
            logger.info("Deleted unavailable instance with ID %s successfully", instance_id)

    async def update_instance_state(self, instance_id: int, update_mode: UpdateInstanceMode) -> None:
        if update_mode == UpdateInstanceMode.AVAILABLE:
            async with self._lock:
                if instance_id not in self._unavailable_pool:
                    logger.warning(
                        "Instance ID %s not found in unavailable instance pool, cannot update to available",
                        instance_id,
                    )
                    return

                instance = self._unavailable_pool[instance_id]
                del self._unavailable_pool[instance_id]

                if not self._add_instance_to_available_pool(instance):
                    logger.error(
                        "Failed to add instance ID %s to available pool, while updating to available",
                        instance_id,
                    )
                    return

                logger.info("Instance ID %s updated to available successfully", instance_id)

        elif update_mode == UpdateInstanceMode.UNAVAILABLE:
            async with self._lock:
                instance = self._available_pool.get(instance_id)
                if instance is None:
                    logger.warning(
                        "Instance ID %s not found in available instance pool, cannot update to unavailable",
                        instance_id,
                    )
                    return

                if not self._delete_instance_from_available_pool(instance_id):
                    logger.warning(
                        "Failed to delete instance ID %s from available pool, while updating to unavailable",
                        instance_id,
                    )
                    return

                self._unavailable_pool[instance_id] = instance
                logger.info("Instance ID %s updated to unavailable successfully", instance_id)

    async def refresh_instances(self, event_type: EventType, instances: list[Instance]) -> tuple[bool, list[int]]:
        """Return whether pools changed and IDs removed by SET or replaced by ADD."""
        removed_ids: list[int] = []
        async with self._lock:
            self._validate_refresh_instances(event_type, instances)
            # Log instance change summary: event type, count, and instance ids
            change_summary = [(inst.id, getattr(inst, "role", None)) for inst in instances]
            logger.info(
                "Refresh instances: event_type=%s, count=%d, instance_ids=%s",
                event_type,
                len(instances),
                change_summary,
            )
            if event_type == EventType.ADD:
                result = self._add_instances(instances, removed_ids)
                # The _register_kv_instance function is called in _add_instances.
            elif event_type == EventType.DEL:
                result = self._delete_instances(instances)
                self._register_kv_instance(instances, False)
            elif event_type == EventType.SET:
                result, removed_ids = self._apply_set_diff(instances)
                # The _register_kv_instance function is called in _apply_set_diff / _add_instances.
            elif event_type == EventType.PAUSE:
                result = self._pause_instances(instances)
            elif event_type == EventType.RESUME:
                result = self._resume_instances(instances)
            else:
                logger.error("Unknown event type: %s, cannot refresh instances", event_type)
                result = False
            logger.info(
                "Refresh instances done: E=%d, P=%d, D=%d, U=%d",
                len(self._encode_pool),
                len(self._prefill_pool),
                len(self._decode_pool),
                len(self._hybrid_pool),
            )
            return result, removed_ids

    def _find_available_pool(self, instance_id: int) -> dict[int, Instance] | None:
        # This is a private method that should only be called within locked contexts
        instance = self._available_pool.get(instance_id)
        if instance is None:
            return None
        return self._available_role_pools.get(_role_to_pdrole(instance.role))

    def find_instance_by_id(self, instance_id: int) -> Instance | None:
        """Find an instance by ID across all state pools."""
        return (
            self._available_pool.get(instance_id)
            or self._unavailable_pool.get(instance_id)
            or self._paused_pool.get(instance_id)
        )

    def _validate_refresh_instances(self, event_type: EventType, instances: list[Instance]) -> None:
        """Validate request-level uniqueness and existing identity ownership while locked."""
        instance_ids = [instance.id for instance in instances]
        if len(instance_ids) != len(set(instance_ids)):
            raise ValueError("duplicate instance IDs in one request")

        if event_type in (EventType.ADD, EventType.SET, EventType.RESUME):
            # Reject unmappable roles up front. The role is otherwise resolved in
            # _add_instance_to_available_pool, i.e. while the list is being applied, so a
            # single bad entry used to leave the earlier entries of the same request in
            # the pools while the caller only saw a bare 400. RESUME re-inserts into a role
            # pool as well, so it takes part in the same all-or-nothing check.
            for instance in instances:
                self._resolve_refresh_role(instance)

        if event_type == EventType.ADD:
            # ADD final topology = untouched pools + this batch. Same-ID updates replace
            # the old instance, so the replaced engine must not count toward the final set.
            replaced_ids: set[int] = set()
            for instance in instances:
                existing = self.find_instance_by_id(instance.id)
                if existing is not None:
                    if not _same_add_identity(existing, instance):
                        raise InstanceIdConflictError(f"instance ID {instance.id} already belongs to another instance")
                    replaced_ids.add(instance.id)
            # P/D pairing requires both engines to match (dispatch.py pairs only same-engine
            # instances), so the final pool must contain at most one engine family.
            final_engines = {
                str(getattr(existing, "engine_type", "") or "").strip().lower()
                for pool in (self._available_pool, self._unavailable_pool, self._paused_pool)
                for instance_id, existing in pool.items()
                if instance_id not in replaced_ids and str(getattr(existing, "engine_type", "") or "").strip()
            }
            final_engines.update(
                str(getattr(instance, "engine_type", "") or "").strip().lower()
                for instance in instances
                if str(getattr(instance, "engine_type", "") or "").strip()
            )
            if len(final_engines) > 1:
                raise ValueError(
                    f"cannot add instances: final pool would contain engine_type={sorted(final_engines)}; "
                    "P/D pairing requires a single engine family"
                )
        elif event_type == EventType.SET:
            # SET replaces the whole snapshot. Validate only the incoming snapshot so an
            # entire pool may switch from one engine family to another.
            set_engines = {
                str(getattr(instance, "engine_type", "") or "").strip().lower()
                for instance in instances
                if str(getattr(instance, "engine_type", "") or "").strip()
            }
            if len(set_engines) > 1:
                raise ValueError(
                    f"cannot set a snapshot containing mixed engine_type={sorted(set_engines)}; "
                    "P/D pairing requires a single engine family"
                )
        elif event_type == EventType.DEL:
            for instance in instances:
                existing = self.find_instance_by_id(instance.id)
                if existing is None or not instance.endpoints:
                    continue
                if not _same_delete_identity(existing, instance):
                    raise InstanceIdConflictError(f"instance ID {instance.id} does not match the registered instance")

    def _resolve_refresh_role(self, instance: Instance) -> PDRole:
        """Resolve a submitted role to a role-pool key, failing with the offending instance ID.

        ``_role_to_pdrole`` returns non-``str`` values unchanged, so a value that never came from
        JSON (e.g. ``None``) would otherwise slip through to ``_add_instance_to_available_pool``,
        which only logs ``Unknown role`` and reports success to the caller.
        """
        try:
            role = _role_to_pdrole(instance.role)
        except ValueError as exc:
            raise ValueError(f"instance ID {instance.id} has an invalid role {instance.role!r}: {exc}") from exc
        if not isinstance(role, PDRole) or role not in self._available_role_pools:
            raise ValueError(f"instance ID {instance.id} has an invalid role {instance.role!r}")
        return role

    def _register_kv_instance(self, instances: list[Instance], is_register: bool = True) -> None:
        """Only the Mgmt process registers KV instances (Scheduler/Obs are mirrors)."""
        if self.typename != TYPE_MGMT:
            return

        if is_register:
            ConductorApiClient.register_kv_instance(instances)
        else:
            ConductorApiClient.unregister_kv_instance(instances)

    def _find_instance_by_job_name(self, job_name: str) -> Instance | None:
        """Find an instance by job_name across all pools (available, unavailable, paused)."""
        for pool in (self._available_pool, self._unavailable_pool, self._paused_pool):
            for inst in pool.values():
                if inst.job_name == job_name:
                    return inst
        return None

    def _remove_instance_from_all_pools(self, instance_id: int) -> bool:
        """Remove an instance from whichever pool (available, unavailable, or paused) it belongs to."""
        if instance_id in self._available_pool:
            return self._delete_instance_from_available_pool(instance_id)
        if instance_id in self._unavailable_pool:
            del self._unavailable_pool[instance_id]
            logger.debug("Removed instance ID %d from unavailable pool", instance_id)
            return True
        if instance_id in self._paused_pool:
            del self._paused_pool[instance_id]
            logger.debug("Removed instance ID %d from paused pool", instance_id)
            return True
        return False

    def _add_instances(self, instances: list[Instance], removed_ids: list[int] | None = None) -> bool:
        """Add instances to pool. Return True if at least one instance was actually added (pool modified)."""
        # This is a private method that should only be called within locked contexts
        modified = False
        instances_tmp = []
        replaced_instances = []
        for instance in instances:
            existing_by_id = self.find_instance_by_id(instance.id)
            if existing_by_id is not None:
                if not _same_add_identity(existing_by_id, instance):
                    raise InstanceIdConflictError(f"instance ID {instance.id} already belongs to another instance")
                if _update_recovery_policy(existing_by_id, instance):
                    modified = True
                logger.warning(
                    "Instance ID %d (role: %s, job_name: %s) already exists in instance pool, cannot add again",
                    instance.id,
                    instance.role,
                    instance.job_name,
                )
                continue

            # Guard: a job_name must map to at most one active instance. If an instance
            # with the same job_name but a different ID already exists (e.g. after a pod
            # restart assigned a new instance ID), remove the stale entry before adding
            # the replacement so the pools never contain two instances for one job_name.
            existing = self._find_instance_by_job_name(instance.job_name)
            if existing is not None and existing.id != instance.id:
                logger.warning(
                    "Instance with job_name '%s' already exists (existing ID: %d, role: %s), "
                    "removing stale instance and refreshing with new instance ID %d (role: %s)",
                    instance.job_name,
                    existing.id,
                    existing.role,
                    instance.id,
                    instance.role,
                )
                self._remove_instance_from_all_pools(existing.id)
                replaced_instances.append(existing)
                if removed_ids is not None:
                    removed_ids.append(existing.id)

            if not self._add_instance_to_available_pool(instance):
                logger.warning(
                    "Failed to add instance ID %d (role: %s, job_name: %s) to available pool, while adding instance",
                    instance.id,
                    instance.role,
                    instance.job_name,
                )
                continue

            modified = True
            # Initialize workload info
            instance.gathered_workload = Workload()
            for pod_eps in (instance.endpoints or {}).values():
                for ep in (pod_eps or {}).values():
                    ep.workload = Workload()

            num_endpoints = sum(len(pod_eps) for pod_eps in (instance.endpoints or {}).values())
            logger.info(
                "Added instance ID %d (role: %s, job_name: %s) with %d endpoints to available pool successfully",
                instance.id,
                instance.role,
                instance.job_name,
                num_endpoints,
            )

            instances_tmp.append(instance)

        self._register_kv_instance(instances_tmp)
        self._register_kv_instance(replaced_instances, False)
        return modified

    def _delete_instances(self, instances: list[Instance]) -> bool:
        """Delete instances from pool. Return True if at least one instance was actually deleted (pool modified)."""
        # This is a private method that should only be called within locked contexts
        modified = False
        for instance in instances:
            if instance.id in self._unavailable_pool:
                del self._unavailable_pool[instance.id]
                modified = True
                logger.info(
                    "Deleted instance ID %d (role: %s, job_name: %s) from unavailable pool successfully",
                    instance.id,
                    instance.role,
                    instance.job_name,
                )
                continue

            if instance.id in self._paused_pool:
                del self._paused_pool[instance.id]
                modified = True
                logger.info(
                    "Deleted instance ID %d (role: %s, job_name: %s) from paused pool successfully",
                    instance.id,
                    instance.role,
                    instance.job_name,
                )
                continue

            if self._delete_instance_from_available_pool(instance.id):
                modified = True
            else:
                logger.warning(
                    "Instance ID %d (role: %s, job_name: %s) not found in instance pool, cannot delete instance",
                    instance.id,
                    instance.role,
                    instance.job_name,
                )
                continue

            logger.info(
                "Deleted instance ID %d (role: %s, job_name: %s) from available pool successfully",
                instance.id,
                instance.role,
                instance.job_name,
            )
        return modified

    @staticmethod
    def _instance_needs_update(existing: Instance, new: Instance) -> bool:
        """Compare structural fields (excluding runtime state) to detect if SET should update.

        Runtime state (workload, heartbeat timestamps, endpoint status) is ignored because
        it is managed by the coordinator, not by SET events.
        """
        structural_fields = [
            'job_name',
            'model_name',
            'engine_type',
            'dispatch_capabilities',
            'role',
            'parallel_config',
            'enable_multi_endpoints',
        ]
        for field in structural_fields:
            if getattr(existing, field) != getattr(new, field):
                return True

        # Compare node_managers by identity fields (not object identity)
        existing_nms = [(nm.pod_ip, nm.port, nm.device_num) for nm in (existing.node_managers or [])]
        new_nms = [(nm.pod_ip, nm.port, nm.device_num) for nm in (new.node_managers or [])]
        if existing_nms != new_nms:
            return True

        # Compare endpoints structurally: (pod_ip, endpoint_id, ip, business_port, kv_events_port,
        # kv_replay_port, bootstrap_port).
        # Runtime fields (workload, hb_timestamp, status) are ignored.
        def _ep_sig(eps: dict[str, dict[int, object]] | None) -> set[tuple]:
            if not eps:
                return set()
            return {
                (
                    pod_ip,
                    ep.id,
                    ep.ip,
                    ep.business_port,
                    ep.kv_events_port,
                    ep.kv_replay_port,
                    getattr(ep, "bootstrap_port", None),
                )
                for pod_ip, pod_eps in eps.items()
                for ep in (pod_eps or {}).values()
            }

        return _ep_sig(existing.endpoints) != _ep_sig(new.endpoints)

    def _compute_set_diff(self, instances: list[Instance]) -> tuple[list[Instance], list[Instance]]:
        """Compute to_add and to_remove for SET event.

        SET must faithfully make the pools contain exactly the given instances
        (no more, no less, and with the same structural information).

        Three categories:
          1. IDs in current but not in new  → remove (stale / deleted).
          2. IDs in new but not in current  → add (new).
          3. IDs in both but struct differs   → remove old + add new (update in-place).

        Must be called within _lock.
        """
        current_ids = (
            set(self._available_pool.keys()) | set(self._unavailable_pool.keys()) | set(self._paused_pool.keys())
        )
        new_inst_by_id = {inst.id: inst for inst in instances}
        new_ids = set(new_inst_by_id.keys())

        to_remove_ids: set[int] = current_ids - new_ids
        to_add_ids: set[int] = new_ids - current_ids

        # Detect same-ID instances that need updating or moving to available pool.
        # Cases that require remove+add:
        #   a) Instance is in unavailable or paused pool → must move to available.
        #   b) Instance is in available pool but structural fields differ → update in-place.
        common_ids = current_ids & new_ids
        updated_count = 0
        for inst_id in common_ids:
            existing = (
                self._available_pool.get(inst_id)
                or self._unavailable_pool.get(inst_id)
                or self._paused_pool.get(inst_id)
            )
            if existing is None:
                continue
            # Instance in unavailable/paused pool → always move to available.
            # Instance in available pool but structural fields differ → update in-place.
            if inst_id not in self._available_pool or self._instance_needs_update(existing, new_inst_by_id[inst_id]):
                to_remove_ids.add(inst_id)
                to_add_ids.add(inst_id)
                updated_count += 1

        to_remove: list[Instance] = []
        for inst_id in to_remove_ids:
            inst = (
                self._available_pool.get(inst_id)
                or self._unavailable_pool.get(inst_id)
                or self._paused_pool.get(inst_id)
            )
            if inst is not None:
                to_remove.append(inst)

        to_add = [new_inst_by_id[inst_id] for inst_id in to_add_ids if inst_id in new_inst_by_id]

        if updated_count:
            logger.info(
                "SET: %d instance(s) with same ID will be refreshed (moved to available / structural update)",
                updated_count,
            )

        return (to_add, to_remove)

    def _apply_set_diff(self, instances: list[Instance]) -> tuple[bool, list[int]]:
        """Apply SET as diff: delete removed, add new."""
        pause_changed = False
        for instance in instances:
            existing = self.find_instance_by_id(instance.id)
            if existing is not None and _update_recovery_policy(existing, instance):
                pause_changed = True
        to_add, to_remove = self._compute_set_diff(instances)
        new_ids = {inst.id for inst in instances}
        # CB cleanup applies only to ids dropped from the Controller snapshot, not in-place refresh.
        removed_ids = [inst.id for inst in to_remove if inst.id not in new_ids]
        if not to_remove and not to_add:
            logger.debug("SET: no diff, instance set unchanged")
            return pause_changed, removed_ids
        replacements = {instance.id: instance for instance in to_add}
        in_place = []
        for old in to_remove:
            new = replacements.get(old.id)
            if (
                new is not None
                and old.id in self._available_pool
                and old.job_name == new.job_name
                and old.role == new.role
                and not self._instance_needs_update(old, new.model_copy(update={"endpoints": old.endpoints}))
            ):
                # Keep the instance and survivor endpoint objects: active requests and
                # token release still refer to these objects during a topology update.
                previous = {ep.id: ep for ep in old.get_all_endpoints(True)}
                endpoints = {}
                for pod_ip, pod_endpoints in new.endpoints.items():
                    endpoints[pod_ip] = {}
                    for key, endpoint in pod_endpoints.items():
                        prior = previous.get(endpoint.id)
                        endpoints[pod_ip][key] = (
                            prior
                            if prior is not None
                            and (
                                prior.ip,
                                prior.business_port,
                                prior.kv_events_port,
                                prior.kv_replay_port,
                                prior.bootstrap_port,
                                prior.headless,
                            )
                            == (
                                endpoint.ip,
                                endpoint.business_port,
                                endpoint.kv_events_port,
                                endpoint.kv_replay_port,
                                endpoint.bootstrap_port,
                                endpoint.headless,
                            )
                            else endpoint
                        )
                self._register_kv_instance([old], False)
                old.endpoints = endpoints
                old.invalidate_endpoints_cache()
                _update_recovery_policy(old, new)
                self._endpoint_id_cache.pop(old.id, None)
                self._register_kv_instance([old])
                in_place.append(old.id)
        to_remove = [instance for instance in to_remove if instance.id not in in_place]
        to_add = [instance for instance in to_add if instance.id not in in_place]
        if to_remove:
            logger.info("SET: removing %d instance(s), adding %d", len(to_remove), len(to_add))
            self._delete_instances(to_remove)
            self._register_kv_instance(to_remove, False)
        if to_add:
            self._add_instances(to_add)
        return True, removed_ids

    def _pause_instances(self, instances: list[Instance]) -> bool:
        """Move instances from available pool to paused pool.

        Paused instances are excluded from get_available_instances(),
        continue serving existing connections, and can be resumed
        back to available pool via RESUME event.
        """
        modified = False
        for instance in instances:
            if instance.id in self._paused_pool:
                logger.warning("Instance ID %d already in paused pool, skipping", instance.id)
                continue
            if instance.id not in self._available_pool:
                logger.warning("Instance ID %d not in available pool, cannot pause", instance.id)
                continue
            if not self._delete_instance_from_available_pool(instance.id):
                continue
            self._paused_pool[instance.id] = instance
            modified = True
            logger.info(
                "Instance ID %d (role: %s, job_name: %s) moved to paused pool",
                instance.id,
                instance.role,
                instance.job_name,
            )
        return modified

    def _resume_instances(self, instances: list[Instance]) -> bool:
        """Move instances from paused pool back to available pool.

        Resumed instances resume normal scheduling for new requests.
        """
        modified = False
        for instance in instances:
            if instance.id not in self._paused_pool:
                logger.warning("Instance ID %d not in paused pool, cannot resume", instance.id)
                continue
            paused = self._paused_pool.pop(instance.id)
            if not self._add_instance_to_available_pool(instance):
                # Never drop an instance out of every pool: put the paused entry back so the
                # caller can retry instead of ending up with an instance that no pool tracks.
                self._paused_pool[instance.id] = paused
                logger.error(
                    "Failed to add instance ID %d back to available pool, restored it to paused pool",
                    instance.id,
                )
                continue
            modified = True
            logger.info(
                "Instance ID %d (role: %s, job_name: %s) resumed to available pool",
                instance.id,
                instance.role,
                instance.job_name,
            )
        return modified

    def _add_instance_to_available_pool(self, instance: Instance) -> bool:
        # This is a private method that should only be called within locked contexts
        update_pool = self._available_role_pools.get(_role_to_pdrole(instance.role))
        if update_pool is None:
            logger.error(
                "Unknown role for instance ID %d (role: %s, job_name: %s), cannot add instance",
                instance.id,
                instance.role,
                instance.job_name,
            )
            return False
        if instance.id in self._available_pool:
            logger.warning(
                "Instance ID %d (role: %s, job_name: %s) already exists in available pool, cannot add instance again",
                instance.id,
                instance.role,
                instance.job_name,
            )
            return False

        # Do not create HTTP client here: Instance is passed across processes; client is not serializable.
        # Router gets client from HTTPClientPool in API Server process.
        update_pool[instance.id] = instance
        self._available_pool[instance.id] = instance

        # Build endpoint_id -> Endpoint index for update_instance_workload O(1) lookup
        endpoint_cache: dict[int, Endpoint] = {}
        for pod_endpoints in (instance.endpoints or {}).values():
            for ep in (pod_endpoints or {}).values():
                endpoint_cache[ep.id] = ep
        self._endpoint_id_cache[instance.id] = endpoint_cache

        logger.debug(
            "Instance ID %d (role: %s, job_name: %s) added to available pool successfully",
            instance.id,
            instance.role,
            instance.job_name,
        )
        return True

    def _delete_instance_from_available_pool(self, instance_id: int) -> bool:
        # This is a private method that should only be called within locked contexts
        update_pool = self._find_available_pool(instance_id)
        if update_pool is None:
            logger.warning("Instance ID %s not found in available instance pool yet, cannot delete", instance_id)
            return False

        self._release_instance_resource(update_pool[instance_id])
        del update_pool[instance_id]
        del self._available_pool[instance_id]
        self._workload_locks.pop(instance_id, None)
        self._endpoint_id_cache.pop(instance_id, None)
        logger.debug("Instance ID %s deleted from available pool successfully", instance_id)
        return True

    def _release_instance_resource(self, instance: Instance):
        # HTTP client is managed by HTTPClientPool, not on Endpoint; nothing to close here
        pass
