# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for AsyncSchedulerClient and _SchedulerInstanceCache."""

import asyncio
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from motor.common.resources.http_msg_spec import EventType
from motor.common.resources.instance import Instance, InsStatus, PDRole, ParallelConfig
from motor.common.resources.endpoint import Endpoint, Workload, EndpointStatus, WorkloadAction
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.domain import InstanceReadiness
from motor.coordinator.domain.instance_manager import InstanceManager
from motor.coordinator.domain.scheduling import DecodeAllocationContention, UpdateWorkloadParams
from motor.coordinator.domain.scheduling_constraint import SchedulingConstraint
from motor.coordinator.domain.agent_hint import PriorityControl, PriorityHint
from motor.coordinator.models.request import RequestInfo
from motor.coordinator.scheduler.runtime.zmq_protocol import (
    CANDIDATE_POLICY_LOAD_BALANCE,
    CANDIDATE_POLICY_ROUND_ROBIN,
    SchedulerRequestType,
    SchedulerResponse,
    SchedulerResponseType,
)
from motor.coordinator.scheduler.runtime.scheduler_client import (
    AsyncSchedulerClient,
    SchedulerClientConfig,
    _SchedulerInstanceCache,
    _collect_active_endpoints_from_cache,
    _is_manage_request,
)
from motor.coordinator.scheduler.runtime.session_affinity import SessionAffinityTable
from motor.coordinator.scheduler.runtime.workload_shm.layout import FLAG_BLOCKED
from motor.coordinator.scheduler.runtime.workload_shm.native import (
    STATUS_BLOCKED,
    STATUS_OK,
    STATUS_SLOT_INVALID,
    NativeWorkloadShmUnavailable,
    load_native_library,
)
from motor.coordinator.scheduler.runtime.workload_shm.reader import WorkloadSharedMemoryReader
from motor.coordinator.scheduler.runtime.workload_shm.writer import WorkloadSharedMemoryOwner


# ========================================================================
# Helper factories  (real pydantic objects, aligned with conftest.py)
# ========================================================================


def _endpoint_workload(ep: Endpoint) -> Workload:
    """Return endpoint workload without triggering pydantic FieldInfo pylint false positives."""
    return getattr(ep, "workload")


def _make_endpoint(
    endpoint_id: int = 1,
    ip: str = "127.0.0.1",
    business_port: str = "8080",
    status: EndpointStatus = EndpointStatus.NORMAL,
    active_tokens: float = 0.0,
) -> Endpoint:
    """Create a real Endpoint (used by _SchedulerInstanceCache tests)."""
    return Endpoint(
        id=endpoint_id,
        ip=ip,
        business_port=business_port,
        status=status,
        workload=Workload(active_tokens=active_tokens),
    )


def _make_instance(
    instance_id: int = 1,
    role: str = "prefill",
    endpoints: dict | None = None,
    engine_type: str | None = None,
    dispatch_capabilities: list[str] | None = None,
) -> Instance:
    """Create a real Instance (used by _SchedulerInstanceCache tests)."""
    if endpoints is None:
        ep = _make_endpoint(endpoint_id=1)
        endpoints = {"pod1": {1: ep}}
    return Instance(
        job_name="test-job",
        model_name="test-model",
        engine_type=engine_type,
        dispatch_capabilities=dispatch_capabilities or [],
        id=instance_id,
        role=role,
        endpoints=endpoints,
    )


def _build_instance_dict(instance_id: int = 1, role: str = "prefill") -> dict:
    """Serialize a minimal Instance to dict (for ZMQ response payloads)."""
    ep = Endpoint(id=1, ip="127.0.0.1", business_port="8080", status="normal")
    inst = Instance(
        job_name="test-job",
        model_name="test-model",
        id=instance_id,
        role=role,
        endpoints={"pod1": {1: ep}},
    )
    return inst.model_dump(mode="json")


def _build_mock_scheduler_response(
    response_type: str = SchedulerResponseType.SUCCESS,
    data: dict | None = None,
    error: str | None = None,
) -> Mock:
    """Build a Mock SchedulerResponse with given fields."""
    resp = Mock(spec=SchedulerResponse)
    resp.response_type = response_type
    resp.data = data or {}
    resp.error = error
    return resp


# ========================================================================
# Module-level function test
# ========================================================================


class TestCollectActiveEndpoints:
    """Tests for _collect_active_endpoints_from_cache."""

    def test_collect_active_endpoints_returns_normal_endpoints(self):
        """_collect_active_endpoints_from_cache extracts normal endpoints."""
        cache = _SchedulerInstanceCache()

        ep1 = _make_endpoint(endpoint_id=1, ip="10.0.0.1", business_port="8001")
        ep2 = _make_endpoint(endpoint_id=2, ip="10.0.0.2", business_port="8002")
        inst = _make_instance(
            instance_id=1,
            role="prefill",
            endpoints={"pod1": {1: ep1, 2: ep2}},
        )

        async def _init():
            await cache.replace_all(PDRole.ROLE_P, [inst])

        asyncio.run(_init())

        result = _collect_active_endpoints_from_cache(cache)
        assert ("10.0.0.1", "8001") in result
        assert ("10.0.0.2", "8002") in result

    def test_collect_active_endpoints_skips_non_normal(self):
        """_collect_active_endpoints_from_cache skips non-normal status endpoints."""
        cache = _SchedulerInstanceCache()

        ep_normal = _make_endpoint(endpoint_id=1, ip="10.0.0.1", business_port="8001")
        ep_initial = _make_endpoint(
            endpoint_id=2,
            ip="10.0.0.2",
            business_port="8002",
            status=EndpointStatus.INITIAL,
        )
        inst = _make_instance(
            instance_id=1,
            role="prefill",
            endpoints={"pod1": {1: ep_normal, 2: ep_initial}},
        )

        async def _init():
            await cache.replace_all(PDRole.ROLE_P, [inst])

        asyncio.run(_init())

        result = _collect_active_endpoints_from_cache(cache)
        assert ("10.0.0.1", "8001") in result
        assert ("10.0.0.2", "8002") not in result

    def test_collect_active_endpoints_skips_empty_instances(self):
        """_collect_active_endpoints_from_cache handles empty or None endpoints."""
        cache = _SchedulerInstanceCache()
        # Use _make_instance helper which creates valid Instance objects
        inst_empty = _make_instance(instance_id=99, role="prefill")

        async def _init():
            await cache.replace_all(PDRole.ROLE_P, [inst_empty])

        asyncio.run(_init())

        # Override endpoints to empty for testing
        inst_empty.endpoints = {}
        result = _collect_active_endpoints_from_cache(cache)
        assert result == []


# ========================================================================
# Tests for _SchedulerInstanceCache
# ========================================================================


class TestSchedulerInstanceCache:
    """Tests for _SchedulerInstanceCache (real Instance/Endpoint objects)."""

    # pylint: disable=attribute-defined-outside-init
    @pytest.fixture(autouse=True)
    def setup(self):
        self.cache = _SchedulerInstanceCache()

    # -- test_replace_all_and_get_instances ---------------------------------

    @pytest.mark.asyncio
    async def test_replace_all_and_get_instances(self):
        """replace_all stores instances per role; get_instances returns correct lists."""
        inst_p1 = _make_instance(instance_id=1, role="prefill")
        inst_p2 = _make_instance(instance_id=2, role="prefill")
        inst_d1 = _make_instance(instance_id=3, role="decode")

        await self.cache.replace_all(PDRole.ROLE_P, [inst_p1, inst_p2])
        await self.cache.replace_all(PDRole.ROLE_D, [inst_d1])

        p_list = self.cache.get_instances(PDRole.ROLE_P)
        assert len(p_list) == 2
        assert p_list[0].id == 1
        assert p_list[1].id == 2

        d_list = self.cache.get_instances(PDRole.ROLE_D)
        assert len(d_list) == 1
        assert d_list[0].id == 3

        u_list = self.cache.get_instances(PDRole.ROLE_U)
        assert u_list == []

    # -- test_patch_workload_from_shm ---------------------------------------

    @pytest.mark.asyncio
    async def test_patch_workload_from_shm(self):
        """patch_workload_from_shm updates the endpoint workload and gathers it."""
        ep = _make_endpoint(endpoint_id=1, active_tokens=0.0)
        inst = _make_instance(instance_id=1, role="prefill", endpoints={"pod1": {1: ep}})

        await self.cache.replace_all(PDRole.ROLE_P, [inst])

        self.cache.patch_workload_from_shm(
            instance_id=1,
            endpoint_id=1,
            role=PDRole.ROLE_P,
            active_tokens=5.0,
        )

        workload = _endpoint_workload(ep)
        assert workload.active_tokens == 5.0
        assert inst.gathered_workload.active_tokens == 5.0

    def test_patch_workload_from_shm_unknown_instance_noop(self):
        """patch_workload_from_shm on unknown instance is a no-op (no raise)."""
        self.cache.patch_workload_from_shm(
            instance_id=999,
            endpoint_id=1,
            role=PDRole.ROLE_P,
            active_tokens=5.0,
        )

    @pytest.mark.asyncio
    async def test_patch_workload_from_shm_unknown_endpoint_noop(self):
        """patch_workload_from_shm on unknown endpoint does not modify workload."""
        ep = _make_endpoint(endpoint_id=1, active_tokens=0.0)
        inst = _make_instance(instance_id=1, role="prefill", endpoints={"pod1": {1: ep}})

        await self.cache.replace_all(PDRole.ROLE_P, [inst])

        self.cache.patch_workload_from_shm(
            instance_id=1,
            endpoint_id=999,
            role=PDRole.ROLE_P,
            active_tokens=10.0,
        )

        workload = _endpoint_workload(ep)
        assert workload.active_tokens == 0.0

    @pytest.mark.asyncio
    async def test_patch_workload_from_shm_wrong_role_noop(self):
        """patch_workload_from_shm for the wrong role does not affect instance."""
        ep = _make_endpoint(endpoint_id=1)
        inst = _make_instance(instance_id=1, role="prefill", endpoints={"pod1": {1: ep}})

        await self.cache.replace_all(PDRole.ROLE_P, [inst])

        self.cache.patch_workload_from_shm(
            instance_id=1,
            endpoint_id=1,
            role=PDRole.ROLE_D,
            active_tokens=5.0,
        )

        workload = _endpoint_workload(ep)
        assert workload.active_tokens == 0.0


# ========================================================================
# Tests for AsyncSchedulerClient
# ========================================================================


class TestAsyncSchedulerClient:
    """Tests for AsyncSchedulerClient with mocked transport and cache."""

    # pylint: disable=attribute-defined-outside-init
    @pytest.fixture(autouse=True)
    def setup(self):
        # Patch _SchedulerTransport to avoid any ZMQ dependency
        patcher_transport = patch(
            "motor.coordinator.scheduler.runtime.scheduler_client._SchedulerTransport",
        )
        self.mock_transport = AsyncMock()
        self.mock_transport.connected = False
        self.mock_transport_cls = patcher_transport.start()
        self.mock_transport_cls.return_value = self.mock_transport

        # Patch _SchedulerInstanceCache for controlled instance/endpoint data
        patcher_cache = patch(
            "motor.coordinator.scheduler.runtime.scheduler_client._SchedulerInstanceCache",
        )
        self.mock_cache = Mock()
        self.mock_cache.is_recovery_paused.return_value = False
        self.mock_cache.replace_all = AsyncMock()
        self.mock_cache.get_instances.return_value = []
        self.mock_cache_cls = patcher_cache.start()
        self.mock_cache_cls.return_value = self.mock_cache

        self.config = SchedulerClientConfig(
            scheduler_address="ipc:///tmp/test_sock",
            timeout=5.0,
        )
        self.client = AsyncSchedulerClient(self.config)
        self.client._push_subscriber = None  # disable push subscriber

        # Default: transport.send_request returns a success with empty instances
        self._setup_default_send_request()

        yield

        patcher_transport.stop()
        patcher_cache.stop()

    def test_arbitration_context_uses_role_scheduler_type(self):
        self.client._prefill_scheduler_type = "kv_cache_affinity"
        self.client._decode_scheduler_type = "load_balance"
        assert self.client._arbitration_context(PDRole.ROLE_P).is_load_balance_scheduler is False
        assert self.client._arbitration_context(PDRole.ROLE_D).is_load_balance_scheduler is True

    # -- helpers ------------------------------------------------------------

    def _setup_default_send_request(self):
        """Configure transport.send_request to return empty-success by default."""
        resp = _build_mock_scheduler_response(
            SchedulerResponseType.SUCCESS,
            {"instances": []},
        )
        self.mock_transport.send_request = AsyncMock(return_value=resp)

    def _mock_send_request(self, response_type, data=None, error=None):
        """Replace transport.send_request with a specific mock return."""
        resp = _build_mock_scheduler_response(response_type, data, error)
        self.mock_transport.send_request = AsyncMock(return_value=resp)

    # -- test_connect_success -----------------------------------------------

    @pytest.mark.asyncio
    async def test_claim_sample_sends_per_decode_admission_request(self):
        self.mock_transport.connected = True
        self._mock_send_request(SchedulerResponseType.SUCCESS, {"confirmed": True})

        claimed = await self.client.claim_sample(7, 123.0, 30.0)

        assert claimed is True
        request = self.mock_transport.send_request.await_args.args[0]
        assert request.request_type == SchedulerRequestType.CONFIRM_SAMPLE
        assert request.data == {
            "p_instance_id": None,
            "d_instance_id": 7,
            "now": 123.0,
            "interval_seconds": 30.0,
        }

    @pytest.mark.asyncio
    async def test_connect_success(self):
        """connect returns True and connected is True on transport success."""

        async def _connect_and_set():
            self.mock_transport.connected = True
            return True

        self.mock_transport.connect = _connect_and_set
        # connect() calls _init_cache which calls get_available_instances -> send_request
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": []},
        )
        result = await self.client.connect()
        assert result is True
        assert self.client.connected is True

    # -- test_connect_failure -----------------------------------------------

    @pytest.mark.asyncio
    async def test_connect_failure(self):
        """connect returns False and connected stays False on transport failure."""
        self.mock_transport.connect = AsyncMock(return_value=False)
        result = await self.client.connect()
        assert result is False
        assert self.client.connected is False
        self.mock_transport.connect.assert_awaited_once()

    # -- test_disconnect ----------------------------------------------------

    @pytest.mark.asyncio
    async def test_disconnect(self):
        """disconnect sets connected to False."""

        async def _connect_and_set():
            self.mock_transport.connected = True
            return True

        self.mock_transport.connect = _connect_and_set
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": []},
        )
        await self.client.connect()
        assert self.client.connected is True

        async def _set_transport_disconnected():
            self.mock_transport.connected = False

        self.mock_transport.disconnect = AsyncMock(side_effect=_set_transport_disconnected)
        await self.client.disconnect()
        assert self.client.connected is False

    # -- test_select_endpoint_candidates_fallback --------------------------------

    @pytest.mark.asyncio
    async def test_select_endpoint_candidates_returns_empty_on_transport_failure(self):
        """When cache miss and transport fails, candidate selection returns empty."""
        self.mock_cache.get_instances.return_value = []
        self.mock_transport.send_request = AsyncMock(return_value=None)  # transport fails

        mock_req_info = Mock(spec=RequestInfo)
        mock_req_info.req_id = "req-fallback"
        mock_req_info.req_len = 50

        result = await self.client._select_endpoint_candidates(
            mock_req_info,
            PDRole.ROLE_P,
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_select_endpoint_candidates_filters_required_engine_type(self):
        """Decode candidate selection must not mix native engine protocols."""
        vllm = _make_instance(
            instance_id=1,
            role="decode",
            endpoints={"pod1": {1: _make_endpoint(endpoint_id=1)}},
            engine_type="vllm",
        )
        sglang = _make_instance(
            instance_id=2,
            role="decode",
            endpoints={"pod2": {2: _make_endpoint(endpoint_id=2)}},
            engine_type="sglang",
        )
        self.mock_cache.get_instances.return_value = [vllm, sglang]
        req_info = Mock(spec=RequestInfo)
        req_info.req_id = "req-engine-filter"
        req_info.req_len = 10

        candidates, _ = await self.client._select_endpoint_candidates_with_policy(
            req_info,
            PDRole.ROLE_D,
            required_engine_type=" SGLang ",
        )

        assert [(instance.id, endpoint.id) for instance, endpoint, _ in candidates] == [(2, 2)]

    @pytest.mark.asyncio
    async def test_select_endpoint_candidates_filters_required_dispatch_capability(self):
        """Decode co-location must preserve LB while excluding unsupported instances."""
        self.client._scheduler_type = "load_balance"
        unsupported = _make_instance(
            instance_id=1,
            role="decode",
            endpoints={"pod1": {1: _make_endpoint(endpoint_id=1, active_tokens=0)}},
            engine_type="vllm",
        )
        eligible_busy = _make_instance(
            instance_id=2,
            role="decode",
            endpoints={"pod2": {2: _make_endpoint(endpoint_id=2, active_tokens=5)}},
            engine_type="vllm",
            dispatch_capabilities=["decode_colocation"],
        )
        eligible_idle = _make_instance(
            instance_id=3,
            role="decode",
            endpoints={"pod3": {3: _make_endpoint(endpoint_id=3, active_tokens=1)}},
            engine_type="vllm",
            dispatch_capabilities=["decode_colocation"],
        )
        self.mock_cache.get_instances.return_value = [unsupported, eligible_busy, eligible_idle]
        req_info = Mock(spec=RequestInfo)
        req_info.req_id = "req-capability-filter"
        req_info.req_len = 10

        candidates, _ = await self.client._select_endpoint_candidates_with_policy(
            req_info,
            PDRole.ROLE_D,
            required_engine_type="vllm",
            required_dispatch_capability="decode_colocation",
        )

        assert [(instance.id, endpoint.id) for instance, endpoint, _ in candidates] == [(3, 3)]

    @pytest.mark.asyncio
    async def test_dynamic_bucket_falls_back_to_load_balance_when_length_is_unavailable(self, caplog):
        self.client._scheduler_type = "dynamic_bucket"
        instance = _make_instance(
            instance_id=1,
            role="decode",
            endpoints={"pod1": {1: _make_endpoint(endpoint_id=1, active_tokens=3)}},
        )
        self.mock_cache.get_instances.return_value = [instance]
        req_info = Mock(spec=RequestInfo)
        req_info.req_id = "req-no-length"

        with (
            patch(
                "motor.coordinator.scheduler.runtime.builtin_endpoint_policy.get_request_token_length",
                return_value=None,
            ),
            caplog.at_level("WARNING"),
        ):
            candidates, policy = await self.client._select_endpoint_candidates_with_policy(
                req_info,
                PDRole.ROLE_D,
            )

        assert [(candidate.id, endpoint.id) for candidate, endpoint, _ in candidates] == [(1, 1)]
        assert policy == CANDIDATE_POLICY_LOAD_BALANCE
        assert "dynamic_bucket unavailable req_id=req-no-length, falling back to load_balance" in caplog.text

    # -- test_get_available_instances ---------------------------------------

    @pytest.mark.asyncio
    async def test_get_available_instances(self):
        """get_available_instances returns dict of deserialized instances and updates cache."""
        inst_dict = _build_instance_dict(instance_id=1, role="prefill")
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": [inst_dict], "remote_workload": {}},
        )

        result = await self.client.get_available_instances(PDRole.ROLE_P)

        assert 1 in result
        assert isinstance(result[1], Instance)
        assert result[1].id == 1
        assert result[1].role == "prefill"
        self.mock_cache.replace_all.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_available_instances_empty(self):
        """get_available_instances returns {} and clears the requested role."""
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": []},
        )

        result = await self.client.get_available_instances(PDRole.ROLE_P)
        assert result == {}
        self.mock_cache.replace_all.assert_awaited_once_with(PDRole.ROLE_P, [])

    @pytest.mark.asyncio
    async def test_get_available_instances_empty_all_roles_clears_topology_cache(self):
        """An empty full refresh removes every stale topology role."""
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": []},
        )

        result = await self.client.get_available_instances(None)

        assert result == {}
        assert self.mock_cache.replace_all.await_args_list == [
            call(PDRole.ROLE_E, []),
            call(PDRole.ROLE_P, []),
            call(PDRole.ROLE_D, []),
            call(PDRole.ROLE_U, []),
        ]

    @pytest.mark.asyncio
    async def test_get_available_instances_transport_failure(self):
        """get_available_instances returns {} when transport fails."""
        self.mock_transport.send_request = AsyncMock(return_value=None)

        result = await self.client.get_available_instances(PDRole.ROLE_P)
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_available_instances_error_response(self):
        """get_available_instances returns {} when scheduler returns error."""
        self._mock_send_request(
            SchedulerResponseType.ERROR,
            error="No available instances",
        )

        result = await self.client.get_available_instances(PDRole.ROLE_P)
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_instance_status_returns_authoritative_payload(self):
        payload = {"count": 1, "instances": [{"id": 1, "healthy": False}]}
        self._mock_send_request(SchedulerResponseType.SUCCESS, payload)

        result = await self.client.get_instance_status()

        assert result == payload
        request = self.mock_transport.send_request.await_args.args[0]
        assert request.request_type == SchedulerRequestType.GET_INSTANCE_STATUS
        assert request.data == {}

    @pytest.mark.asyncio
    async def test_get_instance_status_returns_none_on_transport_failure(self):
        self.mock_transport.send_request = AsyncMock(return_value=None)

        assert await self.client.get_instance_status() is None

    @pytest.mark.asyncio
    async def test_get_available_instance_roles_uses_cache_without_transport(self):
        """Topology role reads stay local and do not issue GET_AVAILABLE_INSTANCES."""
        mock_p = Mock(spec=Instance)
        mock_d = Mock(spec=Instance)

        def _get_instances_side_effect(role):
            mapping = {PDRole.ROLE_P: [mock_p], PDRole.ROLE_D: [mock_d]}
            return mapping.get(role, [])

        self.mock_cache.get_instances.side_effect = _get_instances_side_effect

        result = await self.client.get_available_instance_roles()

        assert result == {PDRole.ROLE_P, PDRole.ROLE_D}
        self.mock_transport.send_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_local_instances_uses_cache_without_transport(self):
        """A warm cache is the local instance view; do not issue GET_AVAILABLE_INSTANCES."""
        mock_p = _make_instance(1, "prefill")

        def _get_instances_side_effect(role):
            return [mock_p] if role == PDRole.ROLE_P else []

        self.mock_cache.get_instances.side_effect = _get_instances_side_effect

        result = await self.client.get_local_instances(PDRole.ROLE_P)

        assert result[1] is mock_p
        self.mock_transport.send_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_local_instances_warms_up_when_cache_empty(self):
        """An empty local view may warm-up once via GET_AVAILABLE_INSTANCES."""
        inst_dict = _build_instance_dict(instance_id=7, role="prefill")
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": [inst_dict]},
        )
        cached: dict[PDRole, list] = {
            PDRole.ROLE_E: [],
            PDRole.ROLE_P: [],
            PDRole.ROLE_D: [],
            PDRole.ROLE_U: [],
        }

        async def _replace_all(role, instances):
            cached[role] = list(instances)

        self.mock_cache.replace_all = AsyncMock(side_effect=_replace_all)
        self.mock_cache.get_instances.side_effect = lambda role: cached.get(role, [])

        result = await self.client.get_local_instances(PDRole.ROLE_P)

        self.mock_transport.send_request.assert_awaited_once()
        assert 7 in result
        assert result[7].id == 7

    # -- test_has_required_instances ----------------------------------------

    @pytest.mark.asyncio
    async def test_has_required_instances_met(self):
        """has_required_instances returns REQUIRED_MET when P and D present."""
        mock_p = _make_instance(1, PDRole.ROLE_P)
        mock_d = _make_instance(2, PDRole.ROLE_D)

        def _get_instances_side_effect(role):
            mapping = {PDRole.ROLE_P: [mock_p], PDRole.ROLE_D: [mock_d]}
            return mapping.get(role, [])

        self.mock_cache.get_instances.side_effect = _get_instances_side_effect

        result = await self.client.has_required_instances()
        assert result == InstanceReadiness.REQUIRED_MET
        assert result.is_ready() is True

    @pytest.mark.asyncio
    async def test_has_required_instances_only_prefill(self):
        """has_required_instances returns ONLY_PREFILL when only P present."""
        mock_p = _make_instance(1, PDRole.ROLE_P)

        def _get_instances_side_effect(role):
            mapping = {PDRole.ROLE_P: [mock_p], PDRole.ROLE_D: []}
            return mapping.get(role, [])

        self.mock_cache.get_instances.side_effect = _get_instances_side_effect

        result = await self.client.has_required_instances()
        assert result == InstanceReadiness.ONLY_PREFILL
        assert result.is_ready() is False
        self.mock_transport.send_request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_has_required_instances_union_wins_over_partial_roles(self):
        decode = _make_instance(1, PDRole.ROLE_D)
        union = _make_instance(2, PDRole.ROLE_U)

        def _get_instances_side_effect(role):
            mapping = {PDRole.ROLE_D: [decode], PDRole.ROLE_U: [union]}
            return mapping.get(role, [])

        self.mock_cache.get_instances.side_effect = _get_instances_side_effect

        result = await self.client.has_required_instances()

        assert result == InstanceReadiness.REQUIRED_MET
        assert result.is_run() is True

    @pytest.mark.asyncio
    async def test_has_required_instances_none(self):
        """has_required_instances returns NONE when no instances."""
        self.mock_cache.get_instances.return_value = []

        result = await self.client.has_required_instances()
        assert result == InstanceReadiness.NONE
        assert result.is_ready() is False

    # -- test_get_all_instances ---------------------------------------------

    @pytest.mark.asyncio
    async def test_get_all_instances(self):
        """get_all_instances returns empty tuple (interface compat in async mode)."""
        decouple, encode = await self.client.get_all_instances()
        assert decouple == {}
        assert encode == {}

    # -- test_on_instance_change_notify ------------------------------------

    @pytest.mark.asyncio
    async def test_on_instance_change_notify(self):
        """_on_instance_change_notify calls get_available_instances and updates version."""
        self.client._last_instance_version = None

        inst_dict = _build_instance_dict(instance_id=1, role="prefill")
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": [inst_dict]},
        )

        await self.client._on_instance_change_notify(version=5)

        assert self.client._last_instance_version == 5
        self.mock_transport.send_request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_instance_change_notify_dedup(self):
        """_on_instance_change_notify skips refresh when version unchanged."""
        self.client._last_instance_version = 3
        self.mock_transport.send_request.reset_mock()
        self.mock_transport.send_request = AsyncMock(return_value=None)

        await self.client._on_instance_change_notify(version=3)

        self.mock_transport.send_request.assert_not_called()

    @pytest.mark.skip(reason="Endpoint status resolution in model_validate needs investigation")
    @pytest.mark.asyncio
    async def test_on_instance_change_notify_calls_refresh_callback(self):
        """_on_instance_change_notify invokes on_instance_refreshed when set."""
        self.client._last_instance_version = None
        on_refreshed = AsyncMock()
        self.client._on_instance_refreshed = on_refreshed

        inst_dict = _build_instance_dict(instance_id=1, role="prefill")
        self._mock_send_request(
            SchedulerResponseType.SUCCESS,
            {"instances": [inst_dict]},
        )

        await self.client._on_instance_change_notify(version=1)

        on_refreshed.assert_awaited_once()

    # -- test_select_endpoint_candidates_by_load_balance --------------------

    def test_select_endpoint_candidates_by_load_balance(self):
        """Load balance returns lowest-workload endpoint."""
        client = self.client
        client._scheduler_type = "load_balance"

        ep1 = _make_endpoint(endpoint_id=1, active_tokens=10.0)
        ep2 = _make_endpoint(endpoint_id=2, active_tokens=5.0)
        inst1 = _make_instance(instance_id=1, role="prefill", endpoints={"pod1": {1: ep1}})
        inst2 = _make_instance(instance_id=2, role="prefill", endpoints={"pod2": {2: ep2}})

        result, policy = client._select_endpoint_candidates_from_list_with_policy(
            [inst1, inst2],
            PDRole.ROLE_P,
            Mock(req_id="req-prefill"),
            top_k=1,
        )
        assert policy == CANDIDATE_POLICY_LOAD_BALANCE
        assert len(result) == 1
        selected_instance, selected_endpoint, _score = result[0]
        assert selected_instance.id == 2
        assert selected_endpoint.id == 2

    def test_select_endpoint_candidates_by_load_balance_d_role_applies_kv_usage_penalty(self):
        """For ROLE_D, the KV usage penalty can outweigh a lower endpoint workload score."""
        client = self.client
        client._scheduler_type = "load_balance"

        # inst1: lowest endpoint workload (5.0) but highest KV usage (0.95) plus heavy instance
        # pressure (gathered 20.0); inst2: higher endpoint workload (10.0), near-empty KV cache.
        # The penalty term kv_usage * instance_score / endpoint_count flips the pick to inst2.
        ep1 = _make_endpoint(endpoint_id=1, active_tokens=5.0)
        ep2 = _make_endpoint(endpoint_id=2, active_tokens=10.0)
        inst1 = _make_instance(instance_id=1, role="decode", endpoints={"pod1": {1: ep1}})
        inst2 = _make_instance(instance_id=2, role="decode", endpoints={"pod2": {2: ep2}})
        inst1.gathered_workload.active_tokens = 20.0

        with patch(
            "motor.coordinator.scheduler.runtime.builtin_endpoint_policy.get_endpoint_kv_cache_usage",
            side_effect=lambda instance, endpoint: {(1, 1): 0.95, (2, 2): 0.4}.get((instance.id, endpoint.id)),
        ):
            result, policy = client._select_endpoint_candidates_from_list_with_policy(
                [inst1, inst2],
                PDRole.ROLE_D,
                Mock(req_id="req-decode"),
                top_k=1,
            )
        assert policy == CANDIDATE_POLICY_LOAD_BALANCE
        assert len(result) == 1
        selected_instance, selected_endpoint, _score = result[0]
        assert selected_instance.id == 2
        assert selected_endpoint.id == 2

    def test_select_endpoint_candidates_by_load_balance_logs_all_candidates(self, monkeypatch, caplog):
        """快路径 load_balance：开启开关后打印每个候选端点，并带上 req_id 关联。"""
        client = self.client
        client._scheduler_type = "load_balance"

        ep1 = _make_endpoint(endpoint_id=1, active_tokens=10.0)
        ep2 = _make_endpoint(endpoint_id=2, active_tokens=5.0)
        inst1 = _make_instance(instance_id=1, role="prefill", endpoints={"pod1": {1: ep1}})
        inst2 = _make_instance(instance_id=2, role="prefill", endpoints={"pod2": {2: ep2}})

        monkeypatch.setenv("KV_AFFINITY_LOG_ALL_CANDIDATES", "1")
        with caplog.at_level("INFO", logger="motor.coordinator.scheduler.allocate_arbitration"):
            client._select_endpoint_candidates_from_list_with_policy(
                [inst1, inst2], PDRole.ROLE_P, Mock(req_id="req-fast"), top_k=1
            )
        messages = [rec.getMessage() for rec in caplog.records if "load_balance all_candidates" in rec.getMessage()]
        assert len(messages) == 2
        assert any("req_id=req-fast" in m and "point=1-1" in m for m in messages)
        assert any("point=2-2" in m for m in messages)

    @pytest.mark.asyncio
    async def test_get_available_instances_registers_kv_usage_reader(self):
        """After a refresh carrying kv_usage_shm_name, the module-level reader is registered.

        The scheduling hot path reads usage via get_endpoint_kv_cache_usage (module cache fed
        on demand from shared memory), so the client must register the reader it attached --
        otherwise the KV usage penalty would silently see no data.
        """
        from multiprocessing import shared_memory

        from motor.coordinator.scheduler.runtime import kv_usage

        # macOS POSIX shm 名上限 31 字符，测试名保持短前缀 + 短随机后缀。
        name = f"tku_{time.monotonic_ns() % 1_000_000_000}"
        shm = shared_memory.SharedMemory(name=name, create=True, size=kv_usage.kv_usage_shm_total_size(16))
        writer = kv_usage.KvUsageShmWriter(shm, max_entries=16)
        try:
            writer.write_snapshot({(1, 1): 0.42})
            data = {"instances": [], "kv_usage_shm_name": writer.shm_name}
            self._mock_send_request(SchedulerResponseType.SUCCESS, data)

            result = await self.client.get_available_instances(PDRole.ROLE_P)

            assert result == {}
            assert self.client._kv_usage_reader is not None
            # 公开访问器与实际 attach 的 shm 名一致。
            assert self.client.kv_usage_shm_name == writer.shm_name
            assert (
                kv_usage.get_endpoint_kv_cache_usage(
                    _make_instance(instance_id=1, role="decode"),
                    _make_endpoint(endpoint_id=1),
                )
                == 0.42
            )
        finally:
            kv_usage.set_kv_usage_reader(None)
            kv_usage.clear_kv_usage_cache()
            if self.client._kv_usage_reader:
                self.client._kv_usage_reader.detach()
            writer.release()
            shm.close()
            shm.unlink()

    @pytest.mark.asyncio
    async def test_get_available_instances_records_sched_metrics_shm_name(self):
        """After a refresh carrying sched_metrics_shm_name, the public accessor exposes it."""
        name = f"tsc_{time.monotonic_ns() % 1_000_000_000}"
        data = {"instances": [], "sched_metrics_shm_name": name}
        self._mock_send_request(SchedulerResponseType.SUCCESS, data)

        await self.client.get_available_instances(PDRole.ROLE_P)

        assert self.client.sched_metrics_shm_name == name

    # -- test_transport_timeout ---------------------------------------------

    @pytest.mark.asyncio
    async def test_transport_timeout_in_get_available_instances(self):
        """When transport returns None (timeout), get_available_instances returns {}."""
        self.mock_transport.send_request = AsyncMock(return_value=None)

        result = await self.client.get_available_instances(PDRole.ROLE_P)
        assert result == {}

    # -- test_client_not_connected_operations --------------------------------

    @pytest.mark.asyncio
    async def test_client_not_connected_get_available_instances(self):
        """When not connected, get_available_instances still handles gracefully."""
        self.mock_transport.connected = False
        self.mock_transport.send_request = AsyncMock(return_value=None)

        result = await self.client.get_available_instances(PDRole.ROLE_P)
        assert result == {}

    @pytest.mark.asyncio
    async def test_update_workload_rejects_allocation_without_cas(self):
        """Release-only gate must fire before cas_sub_floor0, even with a stub native handle."""
        native = Mock()
        reader = Mock()
        reader.native = native
        reader.entry_meta.return_value = {"generation": 0, "active_tokens": 5.0}
        self.client._workload_reader = reader
        ok = await self.client.update_workload(
            UpdateWorkloadParams(
                instance_id=1,
                endpoint_id=10,
                role=PDRole.ROLE_P,
                req_id="req-alloc",
                workload_action=WorkloadAction.ALLOCATION,
                workload_change=Workload(active_tokens=4.0),
            )
        )
        assert ok is False
        native.cas_sub_floor0.assert_not_called()


def _cas_shm_name(tag: str) -> str:
    return f"mw{os.getpid()}{tag}"[:24]


def _make_cas_instance(instance_id: int, endpoint_id: int) -> Instance:
    inst = Instance(
        job_name=f"p-{instance_id}",
        model_name="test_model",
        id=instance_id,
        role=PDRole.ROLE_P,
        status=InsStatus.ACTIVE,
        parallel_config=ParallelConfig(dp_size=1),
    )
    inst.add_endpoints(
        f"pod-{instance_id}",
        {
            0: Endpoint(
                id=endpoint_id,
                ip=f"10.0.0.{instance_id}",
                business_port="8080",
                status=EndpointStatus.NORMAL,
                workload=Workload(),
            )
        },
    )
    return inst


def _seed_shm_tokens(writer: WorkloadSharedMemoryOwner, instance_id: int, endpoint_id: int, tokens: float) -> None:
    """CAS-seed SHM after snapshot. ADD clears IM, so fixture tokens never reach a new pair."""
    header = writer.native.read_header()
    for slot in range(int(header.get("entry_count", 0) or 0)):
        entry = writer.native.load_entry(slot)
        if int(entry["instance_id"]) == instance_id and int(entry["endpoint_id"]) == endpoint_id:
            status, actual = writer.native.cas_add(instance_id, endpoint_id, entry["slot_tag"], 0.0, tokens, slot=slot)
            assert status == STATUS_OK
            assert actual == tokens
            return
    raise AssertionError(f"missing slot for ({instance_id}, {endpoint_id})")


@pytest.fixture
def native_lib():
    try:
        return load_native_library()
    except NativeWorkloadShmUnavailable as e:
        pytest.skip(f"native workload-shm library not built: {e}")
        return None


async def _client_with_shm(im: InstanceManager, name: str) -> tuple[AsyncSchedulerClient, WorkloadSharedMemoryOwner]:
    writer = WorkloadSharedMemoryOwner(im, max_entries=8, shm_name=name)
    writer.write_snapshot()
    client = AsyncSchedulerClient(
        SchedulerClientConfig(scheduler_type="load_balance", endpoint_instance_score_weight=0.0)
    )
    cache = _SchedulerInstanceCache()
    instances = list(im.get_available_instances(PDRole.ROLE_P).values())
    await cache.replace_all(PDRole.ROLE_P, instances)
    client._cache = cache
    reader = WorkloadSharedMemoryReader(name)
    reader.attach()
    client._workload_reader = reader
    return client, writer


class TestDpStatsSnapshot:
    """Per-worker periodic dp_stats dump. Does not need native SHM."""

    def test_snapshot_skips_invalid_slots_and_missing_reader(self):
        from motor.coordinator.scheduler.runtime.workload_shm.layout import FLAG_VALID

        client = AsyncSchedulerClient(SchedulerClientConfig())
        assert client._snapshot_dp_stats() == []

        native = Mock()
        native.read_header.return_value = {"entry_count": 3}
        native.load_entries.return_value = [
            {"instance_id": 2, "endpoint_id": 1, "flags": FLAG_VALID, "active_tokens": 4.0},
            {"instance_id": 1, "endpoint_id": 10, "flags": 0, "active_tokens": 99.0},
            {"instance_id": 1, "endpoint_id": 0, "flags": FLAG_VALID, "active_tokens": 1.5},
        ]
        client._workload_reader = Mock(native=native)
        assert client._snapshot_dp_stats() == [(2, 1, 4.0), (1, 0, 1.5)]

    def test_snapshot_read_failure_returns_empty(self):
        client = AsyncSchedulerClient(SchedulerClientConfig())
        native = Mock()
        native.read_header.side_effect = RuntimeError("shm gone")
        client._workload_reader = Mock(native=native)
        assert client._snapshot_dp_stats() == []

    @pytest.mark.asyncio
    async def test_loop_emits_after_each_window(self):
        client = AsyncSchedulerClient(SchedulerClientConfig(dp_stats_window=60, log_dp_stats=True))
        client._snapshot_dp_stats = Mock(return_value=[(1, 10, 5.0), (1, 11, 0.0)])
        client._dp_stats.record(1, 10)
        client._dp_stats.record(1, 10)
        sleeps: list[float] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError

        with (
            patch("motor.coordinator.scheduler.runtime.scheduler_client.asyncio.sleep", fake_sleep),
            patch("motor.coordinator.scheduler.runtime.dp_stats.logger.info") as mock_log,
        ):
            with pytest.raises(asyncio.CancelledError):
                await client._dp_stats_loop()

        assert sleeps[0] == 60
        assert mock_log.call_count == 1
        first = mock_log.call_args_list[0].args
        assert first[0] == "dp_stats instance=%s dp_rank=%s requests=%d active_tokens=%s worker=%s"
        assert (first[1], first[2], first[3], first[4]) == ("1", "10", 2, 5.0)

    @pytest.mark.asyncio
    async def test_connect_starts_task_only_when_enabled(self):
        disabled = AsyncSchedulerClient(SchedulerClientConfig(log_dp_stats=False))
        disabled._transport = AsyncMock()
        disabled._transport.connected = True
        disabled._transport.connect = AsyncMock(return_value=True)
        disabled._push_subscriber = None
        disabled._init_cache = AsyncMock()
        assert await disabled.connect() is True
        assert disabled._dp_stats_task is None

        enabled = AsyncSchedulerClient(SchedulerClientConfig(log_dp_stats=True, dp_stats_window=60))
        enabled._transport = AsyncMock()
        enabled._transport.connected = True
        enabled._transport.connect = AsyncMock(return_value=True)
        enabled._push_subscriber = None
        enabled._init_cache = AsyncMock()
        enabled._transport.disconnect = AsyncMock()
        try:
            assert await enabled.connect() is True
            assert enabled._dp_stats_task is not None
            assert not enabled._dp_stats_task.done()
        finally:
            await enabled.disconnect()
            assert enabled._dp_stats_task is None

        zero_window = AsyncSchedulerClient(SchedulerClientConfig(log_dp_stats=True, dp_stats_window=0))
        zero_window._transport = AsyncMock()
        zero_window._transport.connected = True
        zero_window._transport.connect = AsyncMock(return_value=True)
        zero_window._push_subscriber = None
        zero_window._init_cache = AsyncMock()
        assert await zero_window.connect() is True
        assert zero_window._dp_stats_task is None


class TestSelectAndAllocateCas:
    """Local scoring + schema-4 CAS. Does not mock send_request."""

    def test_dp_stats_window_follows_config(self):
        client = AsyncSchedulerClient(
            SchedulerClientConfig(
                scheduler_type=CANDIDATE_POLICY_LOAD_BALANCE,
                dp_stats_window=12,
            )
        )
        assert client._dp_stats._window_sec == 12
        assert client._log_dp_stats is False

    @pytest.mark.asyncio
    async def test_strict_probe_endpoint_does_not_fall_back(self, native_lib):
        del native_lib
        im = InstanceManager(CoordinatorConfig())
        instance = _make_cas_instance(1, 10)
        instance.endpoints["pod-1"][11] = _make_endpoint(endpoint_id=11)
        await im.refresh_instances(EventType.ADD, [instance])
        client, writer = await _client_with_shm(im, _cas_shm_name("strict"))
        client.get_available_instances = AsyncMock(return_value={1: instance})
        try:
            constraint = SchedulingConstraint(
                pinned_instances={PDRole.ROLE_P.value: 1},
                pinned_endpoints={PDRole.ROLE_P.value: 11},
                reason="precision_probe",
            )
            req = RequestInfo(
                req_id="strict",
                req_data={},
                req_len=4,
                api="completions",
                token_ids=[1],
                scheduling_constraint=constraint,
            )
            result = await client.select_and_allocate(PDRole.ROLE_P, req, target_instance_id=1)
            assert result is not None and result[1].id == 11
            missing = constraint.model_copy(update={"pinned_endpoints": {PDRole.ROLE_P.value: 99}})
            req.scheduling_constraint = missing
            assert await client.select_and_allocate(PDRole.ROLE_P, req, target_instance_id=1) is None
        finally:
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_select_and_allocate_cas_commits_lowest_load(self, native_lib):
        """Read SHM, score with LoadBalance, CAS-add, return (Instance, Endpoint, Workload)."""
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("al")
        client, writer = await _client_with_shm(im, name)
        _seed_shm_tokens(writer, 1, 10, 1.0)
        _seed_shm_tokens(writer, 2, 20, 50.0)
        try:
            req = RequestInfo(req_id="req-cas", req_data={}, req_len=8, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            instance, endpoint, committed = result
            assert instance.id == 1
            assert endpoint.id == 10
            assert committed.active_tokens == pytest.approx(4.0)
            meta = client._workload_reader.entry_meta(1, 10)
            assert meta is not None
            assert meta["active_tokens"] == pytest.approx(5.0)
            assert client._dp_stats._counter[("1", "10")] == 1
        finally:
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_select_and_allocate_fast_path_refreshes_once(self, native_lib):
        """First CAS attempt must not redo the refresh candidate selection already did."""
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
        name = _cas_shm_name("frf")
        client, writer = await _client_with_shm(im, name)
        _seed_shm_tokens(writer, 1, 10, 1.0)
        orig_refresh = client._refresh_cache_from_workload_reader
        calls = {"n": 0}

        async def counting_refresh(*args, **kwargs):
            calls["n"] += 1
            return await orig_refresh(*args, **kwargs)

        client._refresh_cache_from_workload_reader = counting_refresh
        try:
            req = RequestInfo(req_id="req-frf", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            assert calls["n"] == 1
        finally:
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_select_and_allocate_changed_reloads_and_rescores(self, native_lib):
        """Stale expected (CHANGED) must re-score on the fresh vector, not blindly add on the old winner."""
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("ch")
        client, writer = await _client_with_shm(im, name)
        _seed_shm_tokens(writer, 1, 10, 1.0)
        _seed_shm_tokens(writer, 2, 20, 8.0)
        native = client._workload_reader.native
        orig = native.cas_add
        calls = {"n": 0}

        def wrapped(iid, eid, gen, expected, delta, slot=None):
            calls["n"] += 1
            if calls["n"] == 1:
                orig(iid, eid, gen, expected, 80.0, slot=slot)
            return orig(iid, eid, gen, expected, delta, slot=slot)

        native.cas_add = wrapped
        try:
            req = RequestInfo(req_id="req-changed", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            instance, endpoint, _committed = result
            assert instance.id == 2
            assert endpoint.id == 20
            assert calls["n"] >= 2
        finally:
            native.cas_add = orig
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_select_and_allocate_blocked_excludes_pair_and_switches_candidate(self, native_lib):
        """CAS BLOCKED on the proposed pair must exclude it from the LB re-scan and pick the other
        healthy pair, instead of re-selecting it until the retry budget is exhausted.
        """
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("blk")
        client, writer = await _client_with_shm(im, name)
        _seed_shm_tokens(writer, 1, 10, 1.0)  # globally lowest -> proposed
        _seed_shm_tokens(writer, 2, 20, 8.0)
        native = client._workload_reader.native
        orig = native.cas_add
        calls = {"n": 0}

        def wrapped(iid, eid, gen, expected, delta, slot=None):
            calls["n"] += 1
            if (iid, eid) == (1, 10):
                return (STATUS_BLOCKED, expected)
            return orig(iid, eid, gen, expected, delta, slot=slot)

        native.cas_add = wrapped
        try:
            req = RequestInfo(req_id="req-blocked", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            instance, endpoint, _committed = result
            assert (instance.id, endpoint.id) == (2, 20)
            # Must switch on the second attempt, not exhaust retries re-selecting the excluded pair.
            assert calls["n"] == 2
        finally:
            native.cas_add = orig
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cas_status", [STATUS_BLOCKED, STATUS_SLOT_INVALID])
    async def test_pinned_target_blocked_drops_pin_and_falls_back(self, native_lib, cas_status):
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("pinblk")
        client, writer = await _client_with_shm(im, name)
        client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
        _seed_shm_tokens(writer, 1, 10, 50.0)
        _seed_shm_tokens(writer, 2, 20, 1.0)
        client._session_affinity = SessionAffinityTable()
        client._session_affinity.record("s-pinned", 1, PDRole.ROLE_P.value, endpoint_id=10)
        native = client._workload_reader.native
        orig = native.cas_add
        calls = []

        def wrapped(iid, eid, gen, expected, delta, slot=None):
            calls.append((iid, eid))
            if (iid, eid) == (1, 10):
                return (cas_status, expected)
            return orig(iid, eid, gen, expected, delta, slot=slot)

        native.cas_add = wrapped
        try:
            req = RequestInfo(
                req_id="req-pinned-blocked",
                req_data={},
                req_len=4,
                api="completions",
                token_ids=[1, 2, 3, 4],
            )
            req.agent_hint_info.session_id = "s-pinned"

            result = await client.select_and_allocate(PDRole.ROLE_P, req)

            assert result is not None
            assert (result[0].id, result[1].id) == (2, 20)
            assert calls == [(1, 10), (2, 20)]
            pin = client._session_affinity.get("s-pinned", PDRole.ROLE_P.value)
            assert (pin.instance_id, pin.endpoint_id) == (2, 20)
        finally:
            native.cas_add = orig
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_pinned_target_blocked_metadata_drops_pin_and_falls_back(self, native_lib):
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("pinmeta")
        client, writer = await _client_with_shm(im, name)
        client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
        _seed_shm_tokens(writer, 1, 10, 50.0)
        _seed_shm_tokens(writer, 2, 20, 1.0)
        client._session_affinity = SessionAffinityTable()
        client._session_affinity.record("s-meta", 1, PDRole.ROLE_P.value, endpoint_id=10)
        original_entry_meta = client._workload_reader.entry_meta

        def blocked_entry_meta(instance_id, endpoint_id):
            meta = original_entry_meta(instance_id, endpoint_id)
            if (instance_id, endpoint_id) == (1, 10) and meta is not None:
                return {**meta, "flags": int(meta.get("flags", 0)) | FLAG_BLOCKED}
            return meta

        client._workload_reader.entry_meta = blocked_entry_meta
        try:
            req = RequestInfo(
                req_id="req-pinned-meta-blocked",
                req_data={},
                req_len=4,
                api="completions",
                token_ids=[1, 2, 3, 4],
            )
            req.agent_hint_info.session_id = "s-meta"

            result = await client.select_and_allocate(PDRole.ROLE_P, req)

            assert result is not None
            assert (result[0].id, result[1].id) == (2, 20)
            pin = client._session_affinity.get("s-meta", PDRole.ROLE_P.value)
            assert (pin.instance_id, pin.endpoint_id) == (2, 20)
        finally:
            client._workload_reader.entry_meta = original_entry_meta
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_pinned_target_changed_retries_same_pair_without_dropping_pin(self, native_lib):
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("pinchg")
        client, writer = await _client_with_shm(im, name)
        client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
        _seed_shm_tokens(writer, 1, 10, 50.0)
        _seed_shm_tokens(writer, 2, 20, 1.0)
        client._session_affinity = SessionAffinityTable()
        client._session_affinity.record("s-changed", 1, PDRole.ROLE_P.value, endpoint_id=10)
        native = client._workload_reader.native
        orig = native.cas_add
        calls = []

        def wrapped(iid, eid, gen, expected, delta, slot=None):
            calls.append((iid, eid))
            if (iid, eid) == (1, 10) and len(calls) == 1:
                orig(iid, eid, gen, expected, 100.0, slot=slot)
            return orig(iid, eid, gen, expected, delta, slot=slot)

        native.cas_add = wrapped
        try:
            req = RequestInfo(
                req_id="req-pinned-changed",
                req_data={},
                req_len=4,
                api="completions",
                token_ids=[1, 2, 3, 4],
            )
            req.agent_hint_info.session_id = "s-changed"

            result = await client.select_and_allocate(PDRole.ROLE_P, req)

            assert result is not None
            assert (result[0].id, result[1].id) == (1, 10)
            assert calls == [(1, 10), (1, 10)]
            pin = client._session_affinity.get("s-changed", PDRole.ROLE_P.value)
            assert (pin.instance_id, pin.endpoint_id) == (1, 10)
        finally:
            native.cas_add = orig
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_pinned_target_fallback_preserves_concurrent_repin(self, native_lib):
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("pinrace")
        client, writer = await _client_with_shm(im, name)
        client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
        _seed_shm_tokens(writer, 1, 10, 1.0)
        _seed_shm_tokens(writer, 2, 20, 50.0)
        client._session_affinity = SessionAffinityTable()
        client._session_affinity.record("s-race", 1, PDRole.ROLE_P.value, endpoint_id=10)
        native = client._workload_reader.native
        orig = native.cas_add
        calls = []

        def wrapped(iid, eid, gen, expected, delta, slot=None):
            calls.append((iid, eid))
            if (iid, eid) == (1, 10) and len(calls) == 1:
                client._session_affinity.record("s-race", 2, PDRole.ROLE_P.value, endpoint_id=20)
                return (STATUS_BLOCKED, expected)
            return orig(iid, eid, gen, expected, delta, slot=slot)

        native.cas_add = wrapped
        try:
            req = RequestInfo(
                req_id="req-pinned-race",
                req_data={},
                req_len=4,
                api="completions",
                token_ids=[1, 2, 3, 4],
            )
            req.agent_hint_info.session_id = "s-race"

            result = await client.select_and_allocate(PDRole.ROLE_P, req)

            assert result is not None
            assert (result[0].id, result[1].id) == (2, 20)
            assert calls == [(1, 10), (2, 20)]
            pin = client._session_affinity.get("s-race", PDRole.ROLE_P.value)
            assert (pin.instance_id, pin.endpoint_id) == (2, 20)
        finally:
            native.cas_add = orig
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_select_and_allocate_load_balance_concurrent_burst_spreads(self, native_lib):
        """Two equal-load endpoints must not both receive a concurrent allocate.

        Fast-path used to CAS the same proposal with a live SHM expected, so the second
        add succeeded on the winner. Decision-time expected + global re-pick sends the
        CHANGED retry to the other endpoint.
        """
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(
            EventType.ADD,
            [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
        )
        name = _cas_shm_name("spr")
        client, writer = await _client_with_shm(im, name)
        try:
            reqs = [
                RequestInfo(
                    req_id=f"req-spread-{index}",
                    req_data={},
                    req_len=4,
                    api="completions",
                    token_ids=[1, 2, 3, 4],
                )
                for index in range(2)
            ]
            results = await asyncio.gather(*(client.select_and_allocate(PDRole.ROLE_P, req) for req in reqs))
            assert all(result is not None for result in results)
            pairs = {(instance.id, endpoint.id) for instance, endpoint, _committed in results}
            assert pairs == {(1, 10), (2, 20)}
        finally:
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_select_and_allocate_without_shm_returns_none(self):
        """Missing native attach fails closed (A7): no silent Python ledger."""
        client = AsyncSchedulerClient(SchedulerClientConfig(scheduler_type="load_balance"))
        req = RequestInfo(req_id="req-none", req_data={}, req_len=4, api="completions", token_ids=[1])
        assert await client.select_and_allocate(PDRole.ROLE_P, req) is None

    @pytest.mark.asyncio
    async def test_update_workload_cas_sub_floor0(self, native_lib):
        """Release path CAS-sub on the same slot allocate just filled."""
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
        name = _cas_shm_name("rl")
        client, writer = await _client_with_shm(im, name)
        _seed_shm_tokens(writer, 1, 10, 1.0)
        try:
            req = RequestInfo(req_id="req-rel", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            instance, endpoint, committed = result
            ok = await client.update_workload(
                UpdateWorkloadParams(
                    instance_id=instance.id,
                    endpoint_id=endpoint.id,
                    role=PDRole.ROLE_P,
                    req_id="req-rel",
                    workload_action=WorkloadAction.RELEASE_TOKENS,
                    workload_change=committed.model_copy(update={"active_tokens": -committed.active_tokens}),
                )
            )
            assert ok is True
            meta = client._workload_reader.entry_meta(instance.id, endpoint.id)
            assert meta is not None
            assert meta["active_tokens"] == pytest.approx(1.0)
        finally:
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_update_workload_cas_success_survives_cache_patch_failure(self, native_lib):
        """A cache-patch error after cas_sub_floor0 commits must not fail the release (would
        cause the caller to retry and subtract the same delta twice).
        """
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
        name = _cas_shm_name("rlp")
        client, writer = await _client_with_shm(im, name)
        _seed_shm_tokens(writer, 1, 10, 1.0)
        try:
            req = RequestInfo(req_id="req-relp", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            instance, endpoint, committed = result
            native = client._workload_reader.native
            orig_cas_sub = native.cas_sub_floor0
            calls = {"n": 0}

            def counting_cas_sub(*args, **kwargs):
                calls["n"] += 1
                return orig_cas_sub(*args, **kwargs)

            native.cas_sub_floor0 = counting_cas_sub
            client._cache.patch_workload_from_shm = Mock(side_effect=RuntimeError("cache patch boom"))
            try:
                ok = await client.update_workload(
                    UpdateWorkloadParams(
                        instance_id=instance.id,
                        endpoint_id=endpoint.id,
                        role=PDRole.ROLE_P,
                        req_id="req-relp",
                        workload_action=WorkloadAction.RELEASE_TOKENS,
                        workload_change=committed.model_copy(update={"active_tokens": -committed.active_tokens}),
                    )
                )
                assert ok is True
                assert calls["n"] == 1
                meta = client._workload_reader.entry_meta(instance.id, endpoint.id)
                assert meta is not None
                assert meta["active_tokens"] == pytest.approx(1.0)
            finally:
                native.cas_sub_floor0 = orig_cas_sub
        finally:
            client._workload_reader.detach()
            writer.release()

    @pytest.mark.asyncio
    async def test_update_workload_rejects_non_release_action(self, native_lib):
        """update_workload is release-only; ALLOCATION must not subtract."""
        del native_lib
        config = CoordinatorConfig()
        im = InstanceManager(config)
        await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
        name = _cas_shm_name("aloc")
        client, writer = await _client_with_shm(im, name)
        try:
            req = RequestInfo(req_id="req-aloc", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
            result = await client.select_and_allocate(PDRole.ROLE_P, req)
            assert result is not None
            instance, endpoint, committed = result
            before = client._workload_reader.entry_meta(instance.id, endpoint.id)["active_tokens"]
            ok = await client.update_workload(
                UpdateWorkloadParams(
                    instance_id=instance.id,
                    endpoint_id=endpoint.id,
                    role=PDRole.ROLE_P,
                    req_id="req-aloc",
                    workload_action=WorkloadAction.ALLOCATION,
                    workload_change=Workload(active_tokens=committed.active_tokens),
                )
            )
            assert ok is False
            meta = client._workload_reader.entry_meta(instance.id, endpoint.id)
            assert meta is not None
            assert meta["active_tokens"] == pytest.approx(before)
        finally:
            client._workload_reader.detach()
            writer.release()


# ========================================================================
# Phase 3: soft-priority load gate (Agent Hint `priority`)
# ========================================================================


class TestPriorityLoadGate:
    """Tests for AsyncSchedulerClient._apply_priority_load_gate."""

    # pylint: disable=attribute-defined-outside-init
    @pytest.fixture(autouse=True)
    def setup(self):
        patcher_transport = patch(
            "motor.coordinator.scheduler.runtime.scheduler_client._SchedulerTransport",
        )
        self.mock_transport_cls = patcher_transport.start()
        patcher_cache = patch(
            "motor.coordinator.scheduler.runtime.scheduler_client._SchedulerInstanceCache",
        )
        self.mock_cache_cls = patcher_cache.start()
        yield
        patcher_transport.stop()
        patcher_cache.stop()

    def _make_client(self, threshold: int, admission_level: int = 3) -> AsyncSchedulerClient:
        return AsyncSchedulerClient(
            SchedulerClientConfig(
                priority_load_threshold=threshold,
                priority_admission_level=admission_level,
            )
        )

    @staticmethod
    def _make_req_info(priority: int | None) -> RequestInfo:
        req_info = RequestInfo(req_id="req-1", req_data={}, api="/v1/chat/completions", req_len=10)
        if priority is not None:
            req_info.agent_hint_info.priority_control = PriorityControl(priority=priority)
        return req_info

    @staticmethod
    def _instance(instance_id: int, active_tokens: float) -> Instance:
        endpoint = _make_endpoint(endpoint_id=1, active_tokens=active_tokens)
        return Instance(
            job_name="job",
            model_name="m",
            id=instance_id,
            role="union",
            endpoints={"pod1": {1: endpoint}},
        )

    def test_gate_disabled_returns_instances_unchanged(self):
        client = self._make_client(threshold=0)
        instances = [self._instance(1, 10**9)]
        assert client._apply_priority_load_gate(instances, self._make_req_info(None), PDRole.ROLE_U) is instances

    def test_gate_filters_overloaded_instances_for_normal_requests(self):
        client = self._make_client(threshold=1000)
        light = self._instance(1, 100)
        heavy = self._instance(2, 5000)
        kept = client._apply_priority_load_gate([light, heavy], self._make_req_info(None), PDRole.ROLE_U)
        assert [inst.id for inst in kept] == [1]

    def test_gate_bypassed_for_high_priority_requests(self):
        client = self._make_client(threshold=1000, admission_level=3)
        heavy = self._instance(2, 5000)
        assert client._apply_priority_load_gate([heavy], self._make_req_info(3), PDRole.ROLE_U) == [heavy]
        # boundary: exactly the admission level also bypasses
        assert client._apply_priority_load_gate([heavy], self._make_req_info(3), PDRole.ROLE_U) == [heavy]

    def test_gate_keeps_instance_with_any_under_threshold_endpoint(self):
        """DP instances with mixed endpoints stay eligible when one endpoint is light."""
        client = self._make_client(threshold=1000)
        endpoint_light = _make_endpoint(endpoint_id=1, active_tokens=10)
        endpoint_heavy = _make_endpoint(endpoint_id=2, active_tokens=5000)
        mixed = Instance(
            job_name="job",
            model_name="m",
            id=3,
            role="union",
            endpoints={"pod1": {1: endpoint_light, 2: endpoint_heavy}},
        )
        kept = client._apply_priority_load_gate([mixed], self._make_req_info(None), PDRole.ROLE_U)
        assert [inst.id for inst in kept] == [3]

    def test_gate_never_empties_pool(self):
        """When every instance is overloaded the unfiltered pool is returned (availability first)."""
        client = self._make_client(threshold=1000)
        heavy1 = self._instance(1, 5000)
        heavy2 = self._instance(2, 9000)
        kept = client._apply_priority_load_gate([heavy1, heavy2], self._make_req_info(None), PDRole.ROLE_U)
        assert [inst.id for inst in kept] == [1, 2]

    def test_gate_without_priority_hint_treated_as_normal(self):
        client = self._make_client(threshold=1000)
        light = self._instance(1, 10)
        heavy = self._instance(2, 5000)
        kept = client._apply_priority_load_gate([light, heavy], self._make_req_info(None), PDRole.ROLE_U)
        assert [inst.id for inst in kept] == [1]


class TestPriorityLoadGateStrictBypass:
    """WP-E2: trusted strict_priority bypasses the soft-load gate entirely."""

    # pylint: disable=attribute-defined-outside-init
    @pytest.fixture(autouse=True)
    def setup(self):
        patcher_transport = patch(
            "motor.coordinator.scheduler.runtime.scheduler_client._SchedulerTransport",
        )
        self.mock_transport_cls = patcher_transport.start()
        patcher_cache = patch(
            "motor.coordinator.scheduler.runtime.scheduler_client._SchedulerInstanceCache",
        )
        self.mock_cache_cls = patcher_cache.start()
        yield
        patcher_transport.stop()
        patcher_cache.stop()

    def _make_req_info(self, strict_level):
        req_info = RequestInfo(req_id="req-strict", req_data={}, api="/v1/chat/completions", req_len=10)
        if strict_level is not None:
            req_info.agent_hint_info.strict_priority = PriorityHint(level=strict_level, reason="critical_path")
            req_info.agent_hint_info.strict_priority_trusted = True
        return req_info

    @staticmethod
    def _instance(instance_id: int, active_tokens: float) -> Instance:
        endpoint = _make_endpoint(endpoint_id=1, active_tokens=active_tokens)
        return Instance(
            job_name="job",
            model_name="m",
            id=instance_id,
            role="union",
            endpoints={"pod1": {1: endpoint}},
        )

    def test_strict_bypasses_gate(self):
        """A trusted strict request keeps overloaded instances (gate bypass)."""
        client = AsyncSchedulerClient(SchedulerClientConfig(priority_load_threshold=1, priority_admission_level=3))
        light = self._instance(1, 0)
        heavy = self._instance(2, 10**9)
        kept = client._apply_priority_load_gate([light, heavy], self._make_req_info(3), PDRole.ROLE_U)
        assert kept == [light, heavy]

    def test_untrusted_strict_does_not_bypass(self):
        """strict stripped at entry (None) -> normal gating filters the overloaded one."""
        client = AsyncSchedulerClient(SchedulerClientConfig(priority_load_threshold=1, priority_admission_level=3))
        light = self._instance(1, 0)
        heavy = self._instance(2, 10**9)
        kept = client._apply_priority_load_gate([light, heavy], self._make_req_info(None), PDRole.ROLE_U)
        assert kept == [light]


# ========================================================================
# Phase 2 review 194976698: default affinity path eligible set must apply the
# same engine/dispatch filter as the pinned path and the balanced placement.
# ========================================================================


class TestAffinityEligibleInstanceIds:
    """AsyncSchedulerClient._affinity_eligible_instance_ids."""

    @staticmethod
    def _client() -> AsyncSchedulerClient:
        return AsyncSchedulerClient(SchedulerClientConfig())

    def test_applies_engine_and_dispatch_filters(self):
        client = self._client()
        compatible = _make_instance(
            instance_id=1,
            role="union",
            engine_type="vllm",
            dispatch_capabilities=["decode_colocation"],
        )
        wrong_engine = _make_instance(instance_id=2, role="union", engine_type="sglang")
        missing_capability = _make_instance(instance_id=3, role="union", engine_type="vllm")
        pool = {1: compatible, 2: wrong_engine, 3: missing_capability}

        # An old-engine pin must not stay eligible (it would 503 on the pinned path).
        assert client._affinity_eligible_instance_ids(pool, "vllm", "decode_colocation") == {1}

    def test_excludes_circuit_broken_instances(self):
        client = self._client()
        first = _make_instance(instance_id=1, role="union", engine_type="vllm")
        second = _make_instance(instance_id=2, role="union", engine_type="vllm")
        client._cb_blocked_instances = {1}

        assert client._affinity_eligible_instance_ids({1: first, 2: second}, "vllm", None) == {2}

    def test_no_filters_keeps_whole_pool(self):
        client = self._client()
        pool = {
            1: _make_instance(instance_id=1, role="union", engine_type="vllm"),
            2: _make_instance(instance_id=2, role="union", engine_type="sglang"),
        }
        assert client._affinity_eligible_instance_ids(pool, None, None) == {1, 2}

    def test_rebalance_can_bypass_the_soft_load_gate_for_own_pins(self):
        client = self._client()
        client._affinity_load_gate_ratio = 0.5
        client._instance_active_tokens = lambda: {1: 1000.0, 2: 100.0}
        pool = {
            1: _make_instance(instance_id=1, role="union"),
            2: _make_instance(instance_id=2, role="union"),
        }

        assert client._affinity_eligible_instance_ids(pool, None, None) == {2}
        assert client._affinity_eligible_instance_ids(pool, None, None, apply_load_gate=False) == {1, 2}


class TestIsManageRequest:
    """KVC management requests must keep their hard pin during rebalancing."""

    @pytest.mark.parametrize("control_type", ["pause", "stop", "compact", "resume"])
    def test_session_control_manage_types(self, control_type):
        request = SimpleNamespace(
            agent_hint_info=SimpleNamespace(
                context_management=None,
                session_control=SimpleNamespace(type=control_type),
            )
        )
        assert _is_manage_request(request) is True

    def test_context_management_manage_request(self):
        request = SimpleNamespace(
            agent_hint_info=SimpleNamespace(
                context_management=SimpleNamespace(manage_request=True),
                session_control=None,
            )
        )
        assert _is_manage_request(request) is True

    @pytest.mark.parametrize("control_type", [None, "start"])
    def test_plain_and_start_requests_are_not_manage(self, control_type):
        request = SimpleNamespace(
            agent_hint_info=SimpleNamespace(
                context_management=SimpleNamespace(manage_request=False),
                session_control=SimpleNamespace(type=control_type) if control_type else None,
            )
        )
        assert _is_manage_request(request) is False


@pytest.mark.asyncio
async def test_rebalance_own_lookup_bypasses_gate_but_new_placement_does_not():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = object()
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._refresh_cache_from_workload_reader = AsyncMock()
    client._workload_reader = SimpleNamespace(native=object())
    client.get_available_instances = AsyncMock(
        return_value={
            1: _make_instance(instance_id=1, role="union"),
            2: _make_instance(instance_id=2, role="union"),
        }
    )
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))

    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(
            return_value=SimpleNamespace(
                outcome="fresh",
                instance_id=None,
                endpoint_id=None,
                expected_own=None,
            )
        ),
        place=Mock(
            return_value=SimpleNamespace(
                instance_id=None,
                endpoint_id=None,
                mode="fallback",
                policy_name="test",
            )
        ),
    )
    client._affinity_runtime = runtime

    req_info = RequestInfo(req_id="req-rebalance-gate", req_data={}, api="/v1/chat/completions", req_len=10)
    req_info.agent_hint_info.session_id = "s-1"

    result = await client.select_and_allocate(PDRole.ROLE_U, req_info)

    assert result is None
    resolve_args = runtime.resolve.call_args.args
    resolve_kwargs = runtime.resolve.call_args.kwargs
    place_args = runtime.place.call_args.args
    assert resolve_args[4] == {1, 2}
    assert resolve_args[5] == {1: 1000.0, 2: 100.0}
    assert resolve_kwargs["gated_eligible_instance_ids"] == {2}
    assert resolve_kwargs["parent_eligible_instance_ids"] == {2}
    assert resolve_kwargs["request_active_tokens"] > 0.0
    assert resolve_kwargs["migration_allowed"] is True
    assert place_args[5] == {2}
    assert client._instance_active_tokens.call_count == 1


@pytest.mark.asyncio
async def test_rebalance_target_failure_retries_without_rebalance():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = object()
    client._affinity_load_gate_ratio = 0.0
    client._instance_active_tokens = lambda: {1: 1000.0, 2: 100.0}
    client._refresh_cache_from_workload_reader = AsyncMock()
    client._workload_reader = SimpleNamespace(native=object())

    own_instance = _make_instance(instance_id=1, role="union", endpoints={})
    target_instance = _make_instance(instance_id=2, role="union")
    pool = {1: own_instance, 2: target_instance}
    own_only = {1: own_instance}
    client.get_available_instances = AsyncMock(side_effect=[pool, own_only, own_only, own_only])
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))

    expected_own = SimpleNamespace(instance_id=1, endpoint_id=7, epoch=None)

    def resolve(*args, **kwargs):
        if kwargs["migration_allowed"]:
            return SimpleNamespace(
                instance_id=2,
                endpoint_id=None,
                outcome="migrate",
                expected_own=expected_own,
            )
        return SimpleNamespace(
            instance_id=1,
            endpoint_id=7,
            outcome="hit",
            expected_own=expected_own,
        )

    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(side_effect=resolve),
        place=Mock(),
        drop_session_if_instance=Mock(return_value=True),
    )
    client._affinity_runtime = runtime

    req_info = RequestInfo(req_id="req-rebalance-fallback", req_data={}, api="/v1/chat/completions", req_len=10)
    req_info.agent_hint_info.session_id = "s-1"

    result = await client.select_and_allocate(PDRole.ROLE_U, req_info)

    assert result is None
    assert runtime.resolve.call_count == 2
    assert runtime.resolve.call_args_list[0].kwargs["migration_allowed"] is True
    assert runtime.resolve.call_args_list[1].kwargs["migration_allowed"] is False
    client._select_endpoint_candidates_with_policy.assert_awaited_once()


@pytest.mark.asyncio
async def test_builtin_rebalance_bypasses_gate_but_new_placement_stays_gated():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = object()
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._refresh_cache_from_workload_reader = AsyncMock()
    client._workload_reader = SimpleNamespace(native=object())
    client.get_available_instances = AsyncMock(
        return_value={
            1: _make_instance(instance_id=1, role="union"),
            2: _make_instance(instance_id=2, role="union"),
        }
    )
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))

    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: False,
        resolve=Mock(
            return_value=SimpleNamespace(
                outcome="fresh",
                instance_id=None,
                endpoint_id=None,
                expected_own=None,
            )
        ),
        place=Mock(
            return_value=SimpleNamespace(
                instance_id=None,
                endpoint_id=None,
                mode="fallback",
                policy_name="test",
            )
        ),
    )
    client._affinity_runtime = runtime

    req_info = RequestInfo(req_id="req-gate-fallback", req_data={}, api="/v1/chat/completions", req_len=10)
    req_info.agent_hint_info.session_id = "s-1"

    assert await client.select_and_allocate(PDRole.ROLE_U, req_info) is None
    assert runtime.resolve.call_args.args[4] == {1, 2}
    assert runtime.resolve.call_args.kwargs["gated_eligible_instance_ids"] == {2}
    assert runtime.resolve.call_args.kwargs["request_active_tokens"] > 0.0
    assert runtime.place.call_args.args[5] == {2}
    assert client._instance_active_tokens.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheduler_type",
    [CANDIDATE_POLICY_ROUND_ROBIN, CANDIDATE_POLICY_LOAD_BALANCE, "dynamic_bucket"],
)
async def test_external_affinity_workload_is_independent_of_builtin_policy(native_lib, scheduler_type):
    """The same tokenized demand is passed to the plugin and committed to SHM."""
    del native_lib
    config = CoordinatorConfig()
    im = InstanceManager(config)
    await im.refresh_instances(
        EventType.ADD,
        [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
    )
    client, writer = await _client_with_shm(im, _cas_shm_name(f"aff-{scheduler_type[:2]}"))
    client._prefill_scheduler_type = scheduler_type
    client._decode_scheduler_type = scheduler_type
    client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
    client._session_affinity = SessionAffinityTable()
    client._session_affinity.record("s-aff-workload", 1, PDRole.ROLE_P.value, endpoint_id=10)
    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(
            return_value=SimpleNamespace(
                instance_id=1,
                endpoint_id=10,
                outcome="hit",
                expected_own=None,
            )
        ),
        place=Mock(),
        record_after_allocation=Mock(),
        drop_session_if_instance=Mock(return_value=False),
    )
    client._affinity_runtime = runtime
    req = RequestInfo(
        req_id=f"req-aff-workload-{scheduler_type}",
        req_data={"messages": [{"role": "user", "content": "hello"}]},
        req_len=10,
        api="v1/chat/completions",
    )
    req.agent_hint_info.session_id = "s-aff-workload"

    def tokenize(request, **_kwargs):
        request.token_ids = [1] * 37
        return 37

    try:
        with patch(
            "motor.coordinator.domain.request_workload.get_request_token_length",
            side_effect=tokenize,
        ):
            result = await client.select_and_allocate(PDRole.ROLE_P, req)

        assert result is not None
        assert (result[0].id, result[1].id) == (1, 10)
        assert result[2].active_tokens == 37.0
        assert runtime.resolve.call_args.kwargs["request_active_tokens"] == 37.0
        meta = client._workload_reader.entry_meta(1, 10)
        assert meta is not None
        assert meta["active_tokens"] == pytest.approx(37.0)
    finally:
        client._workload_reader.detach()
        writer.release()


@pytest.mark.asyncio
async def test_external_affinity_fresh_placement_uses_same_workload(native_lib):
    """Fresh placement must not fall back to round_robin's zero demand after selection."""
    del native_lib
    config = CoordinatorConfig()
    im = InstanceManager(config)
    await im.refresh_instances(
        EventType.ADD,
        [_make_cas_instance(1, 10), _make_cas_instance(2, 20)],
    )
    client, writer = await _client_with_shm(im, _cas_shm_name("aff-fresh"))
    client._prefill_scheduler_type = CANDIDATE_POLICY_ROUND_ROBIN
    client._decode_scheduler_type = CANDIDATE_POLICY_ROUND_ROBIN
    client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
    client._session_affinity = SessionAffinityTable()
    placement_pin = object()
    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(
            return_value=SimpleNamespace(
                instance_id=None,
                endpoint_id=None,
                outcome="fresh",
                expected_own=None,
            )
        ),
        place=Mock(
            return_value=SimpleNamespace(
                instance_id=2,
                endpoint_id=20,
                mode="balanced",
                policy_name="test",
                pin=placement_pin,
            )
        ),
        record_after_allocation=Mock(),
    )
    client._affinity_runtime = runtime
    req = RequestInfo(
        req_id="req-aff-fresh",
        req_data={"messages": [{"role": "user", "content": "hello"}]},
        req_len=10,
        api="v1/chat/completions",
    )
    req.agent_hint_info.session_id = "s-aff-fresh"

    def tokenize(request, **_kwargs):
        request.token_ids = [1] * 29
        return 29

    try:
        with patch(
            "motor.coordinator.domain.request_workload.get_request_token_length",
            side_effect=tokenize,
        ):
            result = await client.select_and_allocate(PDRole.ROLE_P, req)

        assert result is not None
        assert (result[0].id, result[1].id) == (2, 20)
        assert result[2].active_tokens == 29.0
        assert runtime.resolve.call_args.kwargs["request_active_tokens"] == 29.0
        assert runtime.record_after_allocation.call_args.kwargs["expected_pin"] is placement_pin
        meta = client._workload_reader.entry_meta(2, 20)
        assert meta is not None
        assert meta["active_tokens"] == pytest.approx(29.0)
    finally:
        client._workload_reader.detach()
        writer.release()


@pytest.mark.asyncio
async def test_external_affinity_tokenizer_fallback_matches_plugin_and_commit(native_lib):
    """When tokenization is unavailable, both sides use the same non-zero fallback."""
    del native_lib
    config = CoordinatorConfig()
    im = InstanceManager(config)
    await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
    client, writer = await _client_with_shm(im, _cas_shm_name("aff-fallback"))
    client._prefill_scheduler_type = CANDIDATE_POLICY_ROUND_ROBIN
    client._decode_scheduler_type = CANDIDATE_POLICY_ROUND_ROBIN
    client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
    client._session_affinity = SessionAffinityTable()
    client._session_affinity.record("s-aff-fallback", 1, PDRole.ROLE_P.value, endpoint_id=10)
    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(
            return_value=SimpleNamespace(
                instance_id=1,
                endpoint_id=10,
                outcome="hit",
                expected_own=None,
            )
        ),
        place=Mock(),
        record_after_allocation=Mock(),
        drop_session_if_instance=Mock(return_value=False),
    )
    client._affinity_runtime = runtime
    req = RequestInfo(
        req_id="req-aff-fallback",
        req_data={},
        req_len=80,
        api="v1/chat/completions",
    )
    req.agent_hint_info.session_id = "s-aff-fallback"

    try:
        with patch(
            "motor.coordinator.domain.request_workload.get_request_token_length",
            return_value=None,
        ):
            result = await client.select_and_allocate(PDRole.ROLE_P, req)

        assert result is not None
        plugin_cost = runtime.resolve.call_args.kwargs["request_active_tokens"]
        assert plugin_cost > 0.0
        assert result[2].active_tokens == plugin_cost
        meta = client._workload_reader.entry_meta(1, 10)
        assert meta is not None
        assert meta["active_tokens"] == pytest.approx(plugin_cost)
    finally:
        client._workload_reader.detach()
        writer.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_ids", "expected_cost"),
    [
        ([1] * 42, 42.0),
        (None, 80 / 4.0 * 0.0345 + 120.0745),
    ],
)
async def test_external_affinity_render_enabled_skips_local_tokenizer(
    native_lib,
    token_ids,
    expected_cost,
):
    """Render-owned token IDs are reused; missing IDs fall back without loading a local tokenizer."""
    del native_lib
    config = CoordinatorConfig()
    im = InstanceManager(config)
    await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
    tag = "affr-cached" if token_ids is not None else "affr-missing"
    client, writer = await _client_with_shm(im, _cas_shm_name(tag))
    client._render_enabled = True
    client._prefill_scheduler_type = CANDIDATE_POLICY_ROUND_ROBIN
    client._decode_scheduler_type = CANDIDATE_POLICY_ROUND_ROBIN
    client.get_available_instances = AsyncMock(return_value=im.get_available_instances(PDRole.ROLE_P))
    client._session_affinity = SessionAffinityTable()
    client._session_affinity.record("s-aff-render", 1, PDRole.ROLE_P.value, endpoint_id=10)
    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(
            return_value=SimpleNamespace(
                instance_id=1,
                endpoint_id=10,
                outcome="hit",
                expected_own=None,
            )
        ),
        place=Mock(),
        record_after_allocation=Mock(),
    )
    client._affinity_runtime = runtime
    req = RequestInfo(
        req_id=f"req-aff-render-{tag}",
        req_data={"prompt": "hello"},
        req_len=80,
        token_ids=token_ids,
        api="v1/completions",
    )
    req.agent_hint_info.session_id = "s-aff-render"

    try:
        with patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager") as tokenizer_cls:
            result = await client.select_and_allocate(PDRole.ROLE_P, req)

        assert result is not None
        plugin_cost = runtime.resolve.call_args.kwargs["request_active_tokens"]
        assert plugin_cost == pytest.approx(expected_cost)
        assert result[2].active_tokens == pytest.approx(expected_cost)
        assert req.token_ids == token_ids
        tokenizer_cls.assert_not_called()
        meta = client._workload_reader.entry_meta(1, 10)
        assert meta is not None
        assert meta["active_tokens"] == pytest.approx(expected_cost)
    finally:
        client._workload_reader.detach()
        writer.release()


def test_local_tokenizer_factory_respects_render_enabled():
    render_client = AsyncSchedulerClient(SchedulerClientConfig(render_enabled=True))
    local_client = AsyncSchedulerClient(SchedulerClientConfig(render_enabled=False))

    assert render_client._local_tokenizer_factory() is None
    assert callable(local_client._local_tokenizer_factory())


def test_prepare_local_request_token_ids_skips_tokenizer_when_render_enabled():
    client = AsyncSchedulerClient(SchedulerClientConfig(render_enabled=True))
    request = RequestInfo(
        req_id="req-render-enabled",
        req_data={"prompt": "hello"},
        req_len=80,
        api="v1/completions",
    )

    with patch("motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager") as tokenizer_cls:
        client._prepare_local_request_token_ids(request)

    tokenizer_cls.assert_not_called()
    assert request.token_ids is None


def test_prepare_local_request_token_ids_injects_local_tokenizer_when_render_disabled():
    client = AsyncSchedulerClient(SchedulerClientConfig(render_enabled=False))
    request = RequestInfo(
        req_id="req-render-disabled",
        req_data={"prompt": "hello"},
        req_len=80,
        api="v1/completions",
    )
    tokenizer = Mock()
    tokenizer.encode.return_value = [1, 2, 3, 4]

    with patch(
        "motor.coordinator.scheduler.policy.kv_cache_affinity.TokenizerManager",
        return_value=tokenizer,
    ) as tokenizer_cls:
        client._prepare_local_request_token_ids(request)

    tokenizer_cls.assert_called_once_with()
    tokenizer.encode.assert_called_once_with("hello")
    assert request.token_ids == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_manage_request_keeps_hard_pin_bypass_without_allowing_migration():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = object()
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._refresh_cache_from_workload_reader = AsyncMock()
    client._workload_reader = SimpleNamespace(native=object())
    client.get_available_instances = AsyncMock(
        return_value={
            1: _make_instance(instance_id=1, role="union"),
            2: _make_instance(instance_id=2, role="union"),
        }
    )
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))

    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(
            return_value=SimpleNamespace(
                outcome="fresh",
                instance_id=None,
                endpoint_id=None,
                expected_own=None,
            )
        ),
        place=Mock(
            return_value=SimpleNamespace(
                instance_id=None,
                endpoint_id=None,
                mode="fallback",
                policy_name="test",
            )
        ),
    )
    client._affinity_runtime = runtime

    req_info = RequestInfo(req_id="req-manage", req_data={}, api="/v1/chat/completions", req_len=10)
    req_info.agent_hint_info.session_id = "s-1"
    req_info.agent_hint_info.session_control = SimpleNamespace(type="pause")

    assert await client.select_and_allocate(PDRole.ROLE_U, req_info) is None
    assert runtime.resolve.call_args.args[4] == {1, 2}
    assert runtime.resolve.call_args.kwargs["gated_eligible_instance_ids"] == {1, 2}
    assert runtime.resolve.call_args.kwargs["parent_eligible_instance_ids"] == {2}
    assert runtime.resolve.call_args.kwargs["migration_allowed"] is False
    assert runtime.place.call_args.args[5] == {2}


@pytest.mark.asyncio
async def test_manage_request_keeps_pin_on_load_gated_instance():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = SessionAffinityTable()
    client._session_affinity.record("s-manage", 1, PDRole.ROLE_P.value, endpoint_id=7)
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._refresh_cache_from_workload_reader = AsyncMock()
    instance_one = _make_instance(
        instance_id=1,
        role="prefill",
        endpoints={"pod": {7: _make_endpoint(endpoint_id=7)}},
    )
    instance_two = _make_instance(
        instance_id=2,
        role="prefill",
        endpoints={"pod": {1: _make_endpoint(endpoint_id=1)}},
    )
    client.get_available_instances = AsyncMock(return_value={1: instance_one, 2: instance_two})
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))
    native = Mock()
    native.cas_add.side_effect = lambda *args, **kwargs: (STATUS_OK, args[3] + args[4])
    client._workload_reader = Mock(native=native)
    client._workload_reader.entry_meta.return_value = {"slot_tag": 1, "slot": 0, "flags": 2}
    await client._cache.replace_all(PDRole.ROLE_P, [instance_one, instance_two])
    request = RequestInfo(
        req_id="req-manage-pin",
        req_data={"model": "model"},
        req_len=10,
        api="v1/chat/completions",
        token_ids=list(range(10)),
    )
    request.agent_hint_info.session_id = "s-manage"
    request.agent_hint_info.session_control = SimpleNamespace(type="pause")
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (1, 7)
        assert client._session_affinity.peek("s-manage", PDRole.ROLE_P.value).instance_id == 1
        assert native.cas_add.call_args.args[:2] == (1, 7)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_unavailable_policy_reuses_gate_snapshot_for_place():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = object()
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._refresh_cache_from_workload_reader = AsyncMock()
    client._workload_reader = SimpleNamespace(native=object())
    client.get_available_instances = AsyncMock(
        return_value={
            1: _make_instance(instance_id=1, role="union"),
            2: _make_instance(instance_id=2, role="union"),
        }
    )
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))

    def place(*args, **_kwargs):
        assert args[6]() == {1: 1000.0, 2: 100.0}
        return SimpleNamespace(
            instance_id=None,
            endpoint_id=None,
            mode="balanced",
            policy_name="test",
        )

    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: False,
        resolve=Mock(
            return_value=SimpleNamespace(
                outcome="fresh",
                instance_id=None,
                endpoint_id=None,
                expected_own=None,
            )
        ),
        place=Mock(side_effect=place),
    )
    client._affinity_runtime = runtime

    req_info = RequestInfo(req_id="req-gate-place", req_data={}, api="/v1/chat/completions", req_len=10)
    req_info.agent_hint_info.session_id = "s-1"

    assert await client.select_and_allocate(PDRole.ROLE_U, req_info) is None
    assert client._instance_active_tokens.call_count == 1


@pytest.mark.asyncio
async def test_concurrent_repin_to_other_instance_re_resolves_affinity():
    client = AsyncSchedulerClient(SchedulerClientConfig())
    client._session_affinity = object()
    client._affinity_load_gate_ratio = 0.0
    client._instance_active_tokens = lambda: {1: 10.0, 2: 20.0}
    client._refresh_cache_from_workload_reader = AsyncMock()
    client._workload_reader = SimpleNamespace(native=object())

    own_instance = _make_instance(instance_id=1, role="union", endpoints={})
    target_instance = _make_instance(instance_id=2, role="union")
    pool = {1: own_instance, 2: target_instance}
    own_only = {1: own_instance}
    other_pool = {2: target_instance}
    client.get_available_instances = AsyncMock(side_effect=[pool, own_only, pool, own_only, other_pool])
    client._select_endpoint_candidates_with_policy = AsyncMock(return_value=([], "load_balance"))
    expected_own = SimpleNamespace(instance_id=1, endpoint_id=7, epoch=None)

    decisions = [
        SimpleNamespace(
            instance_id=2,
            endpoint_id=None,
            outcome="migrate",
            expected_own=expected_own,
        ),
        SimpleNamespace(
            instance_id=1,
            endpoint_id=7,
            outcome="hit",
            expected_own=expected_own,
        ),
        SimpleNamespace(
            instance_id=None,
            endpoint_id=None,
            outcome="fresh",
            expected_own=None,
        ),
    ]
    runtime = SimpleNamespace(
        rebalance_enabled_for=lambda role: True,
        external_policy_available=lambda: True,
        resolve=Mock(side_effect=decisions),
        place=Mock(
            return_value=SimpleNamespace(
                instance_id=None,
                endpoint_id=None,
                mode="fallback",
                policy_name="test",
            )
        ),
        drop_session_if_instance=Mock(return_value=False),
    )
    client._affinity_runtime = runtime

    req_info = RequestInfo(req_id="req-repin-race", req_data={}, api="/v1/chat/completions", req_len=10)
    req_info.agent_hint_info.session_id = "s-1"

    assert await client.select_and_allocate(PDRole.ROLE_U, req_info) is None
    assert runtime.resolve.call_count == 3
    assert runtime.drop_session_if_instance.call_count == 1
    client._select_endpoint_candidates_with_policy.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", ["readd", "address", "segment"])
async def test_delayed_release_cannot_debit_replacement(native_lib, replace):
    """A refreshed reader must never lend the new generation to an old request."""
    im = InstanceManager(CoordinatorConfig())
    inst = _make_cas_instance(1, 10)
    await im.refresh_instances(EventType.ADD, [inst])
    client, writer = await _client_with_shm(im, _cas_shm_name("ticket"))
    try:
        req = RequestInfo(req_id="old", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
        _, _, committed = await client.select_and_allocate(PDRole.ROLE_P, req)
        assert committed.active_tokens > 0
        if replace == "readd":
            await im.refresh_instances(EventType.DEL, [inst])
            writer.write_snapshot()
            await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
        elif replace == "address":
            replacement = _make_cas_instance(1, 10)
            replacement.get_all_endpoints(True)[0].ip = "10.0.0.2"
            await im.refresh_instances(EventType.SET, [replacement])
        else:
            name = writer.shm_name
            writer.release()
            im = InstanceManager(CoordinatorConfig())
            await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
            writer = WorkloadSharedMemoryOwner(im, max_entries=8, shm_name=name)
            client._transport.send_request = AsyncMock(
                return_value=_build_mock_scheduler_response(
                    data={"workload_shm_name": name, "workload_shm_epoch": writer.epoch}
                )
            )
            await client.get_available_instances()
            assert client._workload_reader.native.epoch == writer.epoch != committed.ticket.shm_epoch
        writer.write_snapshot()
        _seed_shm_tokens(writer, 1, 10, 100.0)
        client._workload_reader.read_and_patch_cache(client._cache)
        before = writer.native.load_entry(0)
        assert await client.update_workload(
            UpdateWorkloadParams(1, 10, PDRole.ROLE_P, "old", WorkloadAction.RELEASE_TOKENS, committed)
        )
        assert writer.native.load_entry(0) == before
    finally:
        client._workload_reader.detach()
        writer.release()


@pytest.mark.asyncio
async def test_cache_failure_after_commit_keeps_original_release_ticket(native_lib, monkeypatch):
    del native_lib
    im = InstanceManager(CoordinatorConfig())
    await im.refresh_instances(EventType.ADD, [_make_cas_instance(1, 10)])
    client, writer = await _client_with_shm(im, _cas_shm_name("ack"))
    try:
        native = client._workload_reader.native
        allocate = native.cas_add

        def commit_then_break_cache(*args, **kwargs):
            result = allocate(*args, **kwargs)
            monkeypatch.setattr(client._cache, "patch_workload_from_shm", Mock(side_effect=RuntimeError("cache")))
            return result

        monkeypatch.setattr(native, "cas_add", commit_then_break_cache)
        req = RequestInfo(req_id="ack", req_data={}, req_len=1, api="completions", token_ids=[1])
        _, _, committed = await client.select_and_allocate(PDRole.ROLE_P, req)
        assert writer.native.load_entry(0)["request_count"] == 1
        assert await client.update_workload(
            UpdateWorkloadParams(1, 10, PDRole.ROLE_P, "ack", WorkloadAction.RELEASE_TOKENS, committed)
        )
        row = writer.native.load_entry(0)
        assert (row["active_tokens"], row["request_count"], row["total_requests"]) == (0.0, 0, 1)
    finally:
        client._workload_reader.detach()
        writer.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("constraint", ["engine", "capability"])
async def test_constrained_decode_distinguishes_contention_from_no_match(native_lib, monkeypatch, constraint):
    from motor.coordinator.scheduler.runtime import scheduler_client
    from motor.coordinator.scheduler.runtime.workload_shm.native import STATUS_CHANGED

    del native_lib
    im = InstanceManager(CoordinatorConfig())
    instance = _make_cas_instance(1, 10)
    instance.role = PDRole.ROLE_D
    instance.engine_type = "vllm"
    instance.dispatch_capabilities = ["decode_colocation"]
    if constraint == "engine":
        key, match, missing = "required_engine_type", "vllm", "sglang"
    else:
        key, match, missing = "required_dispatch_capability", "decode_colocation", "unknown"
    await im.refresh_instances(EventType.ADD, [instance])
    client, writer = await _client_with_shm(im, _cas_shm_name("busy"))
    try:
        await client._cache.replace_all(PDRole.ROLE_D, [instance])
        req = RequestInfo(req_id="busy", req_data={}, req_len=4, api="completions", token_ids=[1, 2, 3, 4])
        commit = Mock(return_value=(STATUS_CHANGED, 0.0))
        monkeypatch.setattr(client._workload_reader.native, "cas_add", commit)
        monkeypatch.setattr(scheduler_client, "_MAX_CAS_ALLOCATE_ATTEMPTS", 2)
        with pytest.raises(DecodeAllocationContention):
            await client.select_and_allocate(PDRole.ROLE_D, req, **{key: match})
        assert commit.call_count == 2
        assert writer.native.load_entry(0)["request_count"] == 0
        assert await client.select_and_allocate(PDRole.ROLE_D, req, **{key: missing}) is None
        assert commit.call_count == 2
    finally:
        client._workload_reader.detach()
        writer.release()
