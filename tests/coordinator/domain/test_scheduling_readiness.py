# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.

"""Tests for topology readiness policy."""

from unittest.mock import MagicMock

import pytest

from motor.config.coordinator import CoordinatorConfig
from motor.common.resources.dispatch import DispatchPlan
from motor.common.resources.instance import Instance, PDRole
from motor.coordinator.api_server.inference_server import InferenceServer
from motor.coordinator.domain.probe import (
    ReadinessProbe,
    ReadinessResult,
    RoleHeartbeatResult,
)
from motor.coordinator.domain.routing_availability import PoolRoutingView
from motor.coordinator.domain.scheduling import (
    InstanceReadiness,
    readiness_from_instances,
)


class _InstancePool:
    """Minimal instance manager for the management routing view."""

    def __init__(self, instances: list[Instance]):
        self._instances = {instance.id: instance for instance in instances}

    def get_available_instances(self, role: PDRole | None = None) -> dict[int, Instance]:
        if role is None:
            return dict(self._instances)
        return {instance_id: instance for instance_id, instance in self._instances.items() if instance.role == role}

    def get_required_instances_status(self) -> InstanceReadiness:
        return readiness_from_instances(self._instances.values())


class _Breaker:
    def __init__(self, open_ids: set[int]):
        self._open_ids = open_ids

    def is_open(self, instance_id: int) -> bool:
        return instance_id in self._open_ids


class _SchedulerView:
    """Worker-side scheduler surface used by inference availability."""

    def __init__(self, instances: list[Instance], blocked: set[int] | None = None):
        self._instances = {instance.id: instance for instance in instances}
        self._blocked = blocked or set()

    async def get_available_instance_roles(self) -> set[PDRole]:
        return {instance.role for instance in self._instances.values()}

    async def get_unblocked_instances(self, role: PDRole) -> list[int]:
        return [
            instance.id
            for instance in self._instances.values()
            if instance.role == role and instance.id not in self._blocked
        ]

    async def get_local_instances(self, role: PDRole | None = None) -> dict[int, Instance]:
        if role is None:
            return dict(self._instances)
        return {instance.id: instance for instance in self._instances.values() if instance.role == role}


def _instance(
    instance_id: int,
    role: PDRole,
    engine_type: str = "vllm",
    capabilities: list[str] | None = None,
) -> Instance:
    return Instance(
        job_name=role.value,
        model_name="model",
        id=instance_id,
        role=role,
        engine_type=engine_type,
        dispatch_capabilities=capabilities or [],
    )


def _daemon() -> MagicMock:
    daemon = MagicMock()
    daemon.read_role_and_heartbeat.return_value = RoleHeartbeatResult(
        is_master=True,
        heartbeat_stale=False,
        orphaned=False,
    )
    return daemon


def test_decode_only_requires_explicit_fallback_capability():
    """Decode-only must not bypass the gate unless co-location is enabled."""
    readiness = InstanceReadiness.ONLY_DECODE

    assert readiness.is_run() is False
    assert readiness.is_run(allow_decode_only=False) is False
    assert readiness.is_run(allow_decode_only=True) is True


def test_existing_runnable_topologies_are_unchanged():
    """The new capability flag must not alter established readiness states."""
    assert InstanceReadiness.REQUIRED_MET.is_run() is True
    assert InstanceReadiness.ONLY_PREFILL.is_run() is True
    assert InstanceReadiness.ENCODE_PREFILL.is_run() is True
    assert InstanceReadiness.NONE.is_run(allow_decode_only=True) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fallback_enabled", "engine_type", "capabilities", "expected"),
    [
        (False, "vllm", [DispatchPlan.DECODE_COLOCATION.value], False),
        (True, "sglang", [DispatchPlan.DECODE_COLOCATION.value], False),
        (True, "vllm", [], False),
        (True, "vllm", [DispatchPlan.DECODE_COLOCATION.value], True),
    ],
)
async def test_inference_gate_requires_eligible_decode_candidate(fallback_enabled, engine_type, capabilities, expected):
    """Decode-only inference availability uses the same routability decision as routing."""
    server = object.__new__(InferenceServer)
    server.coordinator_config = CoordinatorConfig()
    server.coordinator_config.scheduler_config.enable_pd_separation_fallback_to_hybrid = fallback_enabled
    decode = _instance(1, PDRole.ROLE_D, engine_type, capabilities)
    server._scheduler_connection = MagicMock()
    server._scheduler_connection.get_client.return_value = _SchedulerView([decode])

    assert await server._is_available() is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allow_decode_only", "engine_type", "capabilities", "expected"),
    [
        (False, "vllm", [DispatchPlan.DECODE_COLOCATION.value], False),
        (True, "sglang", [DispatchPlan.DECODE_COLOCATION.value], False),
        (True, "vllm", [], False),
        (True, "vllm", [DispatchPlan.DECODE_COLOCATION.value], True),
    ],
)
async def test_management_readiness_requires_eligible_decode_candidate(
    allow_decode_only, engine_type, capabilities, expected
):
    """Management readiness follows routability, including decode co-location."""
    config = CoordinatorConfig()
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = allow_decode_only
    pool = _InstancePool([_instance(1, PDRole.ROLE_D, engine_type, capabilities)])
    probe = ReadinessProbe(
        _daemon(),
        pool,
        enable_master_standby=False,
        routing_view=PoolRoutingView(pool),
        config_getter=lambda: config,
    )

    result = await probe.check()

    assert result.result == ReadinessResult.OK_STANDBY
    assert result.is_ready is expected


@pytest.mark.asyncio
async def test_management_readiness_applies_hot_reloaded_fallback_policy():
    """Changing the runtime fallback flag must immediately update readiness."""
    config = CoordinatorConfig()
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
    pool = _InstancePool([_instance(1, PDRole.ROLE_D, "vllm", [DispatchPlan.DECODE_COLOCATION.value])])
    probe = ReadinessProbe(
        _daemon(),
        pool,
        enable_master_standby=False,
        routing_view=PoolRoutingView(pool),
        config_getter=lambda: config,
    )

    assert (await probe.check()).is_ready is False

    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = True

    assert (await probe.check()).is_ready is True


@pytest.mark.asyncio
async def test_readiness_and_inference_reject_blocked_pd_pair_when_fallback_disabled():
    """An open circuit on the only Decode makes both gates unavailable when fallback is off."""
    config = CoordinatorConfig()
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
    prefill = _instance(1, PDRole.ROLE_P, capabilities=[DispatchPlan.PREFILL_HANDOFF_DECODE.value])
    decode = _instance(2, PDRole.ROLE_D, capabilities=[DispatchPlan.PREFILL_HANDOFF_DECODE.value])
    pool = _InstancePool([prefill, decode])
    probe = ReadinessProbe(
        _daemon(),
        pool,
        enable_master_standby=False,
        routing_view=PoolRoutingView(pool, lambda: _Breaker({decode.id})),
        config_getter=lambda: config,
    )
    server = object.__new__(InferenceServer)
    server.coordinator_config = config
    server._scheduler_connection = MagicMock()
    server._scheduler_connection.get_client.return_value = _SchedulerView([prefill, decode], blocked={decode.id})

    assert (await probe.check()).is_ready is False
    assert await server._is_available() is False


@pytest.mark.asyncio
async def test_readiness_and_inference_accept_compatible_pd_pair():
    """A compatible unblocked P/D pair is ready and available with fallback disabled."""
    config = CoordinatorConfig()
    config.scheduler_config.enable_pd_separation_fallback_to_hybrid = False
    prefill = _instance(1, PDRole.ROLE_P, capabilities=[DispatchPlan.PREFILL_HANDOFF_DECODE.value])
    decode = _instance(2, PDRole.ROLE_D, capabilities=[DispatchPlan.PREFILL_HANDOFF_DECODE.value])
    pool = _InstancePool([prefill, decode])
    probe = ReadinessProbe(
        _daemon(),
        pool,
        enable_master_standby=False,
        routing_view=PoolRoutingView(pool),
        config_getter=lambda: config,
    )
    server = object.__new__(InferenceServer)
    server.coordinator_config = config
    server._scheduler_connection = MagicMock()
    server._scheduler_connection.get_client.return_value = _SchedulerView([prefill, decode])

    assert (await probe.check()).is_ready is True
    assert await server._is_available() is True
