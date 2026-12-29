# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 license for more details.

import asyncio
import os
import time
from multiprocessing import shared_memory
from unittest.mock import AsyncMock, MagicMock

import pytest

from motor.common.resources.endpoint import (
    Endpoint,
    EndpointStatus,
    Workload,
)
from motor.common.resources.http_msg_spec import EventType
from motor.common.resources.instance import Instance, InsStatus, PDRole, ParallelConfig
from motor.config.coordinator import CoordinatorConfig, SchedulerType
from motor.coordinator.domain.instance_manager import InstanceManager
from motor.coordinator.scheduler.policy.load_balance import LoadBalancePolicy
from motor.coordinator.scheduler.runtime import kv_usage
from motor.coordinator.scheduler.runtime.scheduler_client import _SchedulerInstanceCache
from motor.coordinator.scheduler.runtime.scheduler_metrics import (
    DEFAULT_SCHED_METRICS_SHM_MAX_ENTRIES,
    SchedulerMetricsShmReader,
    SchedulerMetricsShmWriter,
    sched_metrics_shm_total_size,
)
from motor.coordinator.scheduler.runtime.scheduler_server import (
    _SchedulerFrontendTransport,
    _SchedulerRequestDispatcher,
    _instance_from_dict,
    AsyncSchedulerServer,
)
from motor.coordinator.scheduler.runtime.zmq_protocol import (
    SchedulerRequest,
    SchedulerRequestType,
    SchedulerResponseType,
)
from motor.coordinator.scheduler.scheduler import Scheduler


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------


class _DummyWorkloadWriter:
    """Minimal workload-writer stub reused across dispatcher tests."""

    def __init__(
        self,
        sequence: int = 0,
        instance_version: int = 1,
        role_sequences: dict[PDRole, int] | None = None,
    ):
        self.sequence = sequence
        self.instance_version = instance_version
        self._role_sequences = role_sequences
        self.writes: list[tuple[int, int]] = []
        self.snapshots: int = 0
        self.heartbeats: int = 0
        self.shm_name = "test_shm"
        self.epoch = 987
        self.blocked: list[tuple[int, bool]] = []

    def role_sequence(self, role: PDRole) -> int | None:
        if self._role_sequences is None:
            return None
        return self._role_sequences.get(role)

    async def write_single_entry(self, instance_id: int, endpoint_id: int) -> None:
        self.write_single_entry_sync(instance_id, endpoint_id)

    def write_single_entry_sync(self, instance_id: int, endpoint_id: int) -> None:
        self.sequence += 2
        self.writes.append((instance_id, endpoint_id))

    def write_single_entry_from_workload(self, instance_id, endpoint_id, role, workload) -> None:
        self.write_single_entry_sync(instance_id, endpoint_id)

    def write_snapshot(self) -> None:
        self.snapshots += 1

    def write_heartbeat(self) -> None:
        self.heartbeats += 1

    def set_blocked(self, instance_id: int, blocked: bool) -> int:
        self.blocked.append((instance_id, blocked))
        return 0

    def release(self) -> None:
        pass


def _make_instance(
    instance_id: int,
    endpoint_ids: tuple[int, ...],
    role: PDRole = PDRole.ROLE_P,
    engine_type: str | None = None,
) -> Instance:
    inst = Instance(
        job_name=f"{role.value}-{instance_id}",
        model_name="test_model",
        id=instance_id,
        role=role,
        engine_type=engine_type,
        status=InsStatus.ACTIVE,
        parallel_config=ParallelConfig(dp_size=len(endpoint_ids)),
    )
    inst.add_endpoints(
        f"pod-{instance_id}",
        {
            idx: Endpoint(
                id=ep_id,
                ip=f"10.0.0.{instance_id}",
                business_port=f"80{idx}",
                status=EndpointStatus.NORMAL,
                workload=Workload(),
            )
            for idx, ep_id in enumerate(endpoint_ids)
        },
    )
    return inst


def _make_dispatcher(
    scheduler_type: SchedulerType = SchedulerType.LOAD_BALANCE,
    workload_writer=None,
    on_refresh_done=None,
) -> tuple[_SchedulerRequestDispatcher, InstanceManager, Scheduler, CoordinatorConfig]:
    config = CoordinatorConfig()
    config.scheduler_config.scheduler_type = scheduler_type
    config.scheduler_config.endpoint_instance_score_weight = 0.0
    instance_manager = InstanceManager(config)
    scheduler = Scheduler(instance_provider=instance_manager, config=config)
    dispatcher = _SchedulerRequestDispatcher(
        instance_manager,
        scheduler,
        config,
        workload_writer=workload_writer,
        on_instance_refresh_done=on_refresh_done,
    )
    return dispatcher, instance_manager, scheduler, config


class TestInstanceFromDict:
    def test_invalid_data_returns_none(self):
        """model_validate fails on missing required fields → _instance_from_dict returns None."""
        result = _instance_from_dict({"completely": "wrong", "data": 42})
        assert result is None

    def test_valid_dict_returns_instance(self):
        inst = _make_instance(5, (50,))
        data = inst.model_dump(mode="json")
        result = _instance_from_dict(data)
        assert result is not None
        assert result.id == 5


class TestControlPlaneProtocol:
    def test_hot_path_rpcs_removed_from_protocol(self):
        """P3 gate: ALLOCATE / UPDATE / REFRESH must not exist on the control-plane enum."""
        names = {member.name for member in SchedulerRequestType}
        assert "ALLOCATE_ONLY" not in names
        assert "UPDATE_WORKLOAD" not in names
        assert "REFRESH_INSTANCES" not in names
        assert "GET_AVAILABLE_INSTANCES" in names
        assert "GET_INSTANCE_STATUS" in names
        assert "CIRCUIT_BREAKER_REPORT" in names


class TestDispatchUnknownType:
    @pytest.mark.asyncio
    async def test_returns_error_for_unknown_request_type(self):
        dispatcher, *_ = _make_dispatcher()
        request = SchedulerRequest(
            request_type="totally_unknown_type",
            request_id="req-unknown",
            data={},
        )
        response = await dispatcher.dispatch(request)
        assert response.response_type == SchedulerResponseType.ERROR
        assert "Unknown request type" in (response.error or "")


class TestHandleGetAvailableInstances:
    @pytest.mark.asyncio
    async def test_returns_instances_without_shm_name(self):
        """Without workload_writer, response should not contain workload_shm_name."""
        dispatcher, instance_manager, *_ = _make_dispatcher()
        inst = _make_instance(1, (10,))
        await instance_manager.refresh_instances(EventType.ADD, [inst])

        request = SchedulerRequest(
            request_type=SchedulerRequestType.GET_AVAILABLE_INSTANCES,
            request_id="req-g1",
            data={},
        )
        response = await dispatcher.dispatch(request)
        assert response.response_type == SchedulerResponseType.SUCCESS
        assert "instances" in response.data
        assert "workload_shm_name" not in response.data

    @pytest.mark.asyncio
    async def test_returns_shm_name_when_writer_present(self):
        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(1, (10,))
        await instance_manager.refresh_instances(EventType.ADD, [inst])

        request = SchedulerRequest(
            request_type=SchedulerRequestType.GET_AVAILABLE_INSTANCES,
            request_id="req-g2",
            data={},
        )
        response = await dispatcher.dispatch(request)
        assert response.response_type == SchedulerResponseType.SUCCESS
        assert response.data["workload_shm_name"] == writer.shm_name
        assert response.data["workload_shm_epoch"] == writer.epoch


class TestHandleInstanceQueries:
    @pytest.mark.asyncio
    async def test_returns_authoritative_all_pool_health(self):
        dispatcher, instance_manager, *_ = _make_dispatcher()
        instance = _make_instance(1, (10,))
        await instance_manager.refresh_instances(EventType.ADD, [instance])

        request = SchedulerRequest(
            request_type=SchedulerRequestType.GET_INSTANCE_STATUS,
            request_id="req-status",
            data={},
        )
        response = await dispatcher.dispatch(request)

        assert response.response_type == SchedulerResponseType.SUCCESS
        assert response.data["count"] == 1
        assert response.data["instances"][0]["id"] == 1
        assert response.data["instances"][0]["pool"] == "available"
        assert response.data["instances"][0]["healthy"] is True

    @pytest.mark.asyncio
    async def test_role_filter_limits_returned_instances(self):
        dispatcher, instance_manager, *_ = _make_dispatcher()
        inst_p = _make_instance(1, (10,), PDRole.ROLE_P)
        inst_d = _make_instance(2, (20,), PDRole.ROLE_D)
        await instance_manager.refresh_instances(EventType.ADD, [inst_p, inst_d])

        request = SchedulerRequest(
            request_type=SchedulerRequestType.GET_AVAILABLE_INSTANCES,
            request_id="req-g3",
            data={"role": PDRole.ROLE_P.value},
        )
        response = await dispatcher.dispatch(request)
        assert response.response_type == SchedulerResponseType.SUCCESS
        ids = [inst["id"] for inst in response.data["instances"]]
        assert 1 in ids
        assert 2 not in ids

    @pytest.mark.asyncio
    async def test_get_payload_keeps_dispatch_capabilities(self):
        """GET model_dump must keep caps so Worker can select TRIGGER."""
        dispatcher, instance_manager, *_ = _make_dispatcher()
        inst = _make_instance(8, (80,), role=PDRole.ROLE_D, engine_type="vllm")
        inst.dispatch_capabilities = ["concurrent_engine_sync"]
        await instance_manager.refresh_instances(EventType.ADD, [inst])

        request = SchedulerRequest(
            request_type=SchedulerRequestType.GET_AVAILABLE_INSTANCES,
            request_id="req-g-caps",
            data={},
        )
        response = await dispatcher.dispatch(request)
        assert response.response_type == SchedulerResponseType.SUCCESS
        restored = _instance_from_dict(response.data["instances"][0])
        assert restored is not None
        assert restored.dispatch_capabilities == ["concurrent_engine_sync"]


class TestApplyRefresh:
    @pytest.mark.asyncio
    async def test_no_change_skips_snapshot_and_callback(self):
        callback_called = [False]

        async def sync_cb(event_type, instances):
            callback_called[0] = True

        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(
            workload_writer=writer,
            on_refresh_done=sync_cb,
        )
        instance_manager.refresh_instances = AsyncMock(return_value=(False, []))
        changed = await dispatcher.apply_refresh(EventType.ADD, [])
        assert changed is False
        assert writer.snapshots == 0
        assert callback_called[0] is False

    @pytest.mark.asyncio
    async def test_changed_writes_snapshot_and_publishes(self):
        published = []

        async def on_done(event_type, instances):
            published.append((event_type, instances))

        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(
            workload_writer=writer,
            on_refresh_done=on_done,
        )
        inst = _make_instance(1, (10,))
        changed = await dispatcher.apply_refresh(EventType.ADD, [inst])
        assert changed is True
        assert writer.snapshots == 1
        assert published and published[0][0] == EventType.ADD

    @pytest.mark.asyncio
    async def test_add_delta_applies_to_worker_cache(self):
        """apply_refresh ADD -> PUB delta payload -> Worker cache.apply_add (no REFRESH RPC)."""
        published = []

        async def on_done(event_type, instances):
            published.append((event_type, instances))

        dispatcher, instance_manager, *_ = _make_dispatcher(on_refresh_done=on_done)
        inst = _make_instance(7, (70,))
        changed = await dispatcher.apply_refresh(EventType.ADD, [inst])
        assert changed is True
        assert published and published[0][0] == EventType.ADD

        server = AsyncSchedulerServer(CoordinatorConfig(), instance_manager=instance_manager)
        delta = server._build_instance_delta(EventType.ADD, published[0][1])
        assert delta is not None
        assert delta["event"] == "add"
        rebuilt = [x for x in (_instance_from_dict(d) for d in delta["instances"]) if x is not None]
        cache = _SchedulerInstanceCache()
        assert await cache.apply_add(rebuilt) is True
        assert [i.id for i in cache.get_instances(PDRole.ROLE_P)] == [7]

    @pytest.mark.asyncio
    async def test_del_clears_blocked_flag(self):
        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(4, (40,))
        await instance_manager.refresh_instances(EventType.ADD, [inst])
        changed = await dispatcher.apply_refresh(EventType.DEL, [inst])
        assert changed is True
        assert (4, False) in writer.blocked

    @pytest.mark.asyncio
    async def test_del_publishes_circuit_closed(self):
        """DEL must PUB "closed", not only clear SHM.

        Workers key _cb_blocked_instances by instance id, and the instance-change channel they
        could otherwise rely on prunes by absence (SchedulerClient._on_instance_change_notify), so
        an id that is already back in the pool after reuse survives that prune and stays blocked
        forever. An explicit "closed" is identity-based and immune to that.
        """
        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(4, (40,))
        await instance_manager.refresh_instances(EventType.ADD, [inst])

        published: list[tuple[int, str]] = []

        async def _record(instance_id: int, state: str) -> None:
            published.append((instance_id, state))

        dispatcher._publish_circuit_breaker = _record
        changed = await dispatcher.apply_refresh(EventType.DEL, [inst])
        await asyncio.sleep(0)  # let the create_task'd publish run

        assert changed is True
        assert published == [(4, "closed")]

    @pytest.mark.asyncio
    async def test_set_only_clears_circuit_for_removed_instances(self):
        """SET must not clear_all; removed IDs get DEL-style CB cleanup, survivors keep open state."""
        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst_keep = _make_instance(1, (10,))
        inst_drop = _make_instance(2, (20,))
        await instance_manager.refresh_instances(EventType.ADD, [inst_keep, inst_drop])
        for _ in range(3):
            dispatcher._cb_manager.process_failure(1)
            dispatcher._cb_manager.process_failure(2)
        assert dispatcher._cb_manager.is_open(1)
        assert dispatcher._cb_manager.is_open(2)

        published: list[tuple[int, str]] = []

        async def _record(instance_id: int, state: str) -> None:
            published.append((instance_id, state))

        dispatcher._publish_circuit_breaker = _record
        changed = await dispatcher.apply_refresh(EventType.SET, [inst_keep])
        await asyncio.sleep(0)

        assert changed is True
        assert dispatcher._cb_manager.is_open(1)
        assert not dispatcher._cb_manager.is_open(2)
        assert published == [(2, "closed")]
        assert (2, False) in writer.blocked
        assert (1, False) not in writer.blocked

    @pytest.mark.asyncio
    async def test_set_noop_does_not_clear_circuit(self):
        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(3, (30,))
        await instance_manager.refresh_instances(EventType.ADD, [inst])
        for _ in range(3):
            dispatcher._cb_manager.process_failure(3)
        assert dispatcher._cb_manager.is_open(3)

        published: list[tuple[int, str]] = []

        async def _record(instance_id: int, state: str) -> None:
            published.append((instance_id, state))

        dispatcher._publish_circuit_breaker = _record
        changed = await dispatcher.apply_refresh(EventType.SET, [inst])
        await asyncio.sleep(0)

        assert changed is False
        assert dispatcher._cb_manager.is_open(3)
        assert published == []

    @pytest.mark.asyncio
    async def test_set_structural_refresh_keeps_circuit_open(self):
        """Same-id SET refresh (remove+add in IM) must not clear CB — only ids absent from payload."""
        writer = _DummyWorkloadWriter()
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(5, (50,))
        inst.endpoints = {}
        await instance_manager.refresh_instances(EventType.ADD, [inst])
        for _ in range(3):
            dispatcher._cb_manager.process_failure(5)
        assert dispatcher._cb_manager.is_open(5)

        updated = _make_instance(5, (50,))
        published: list[tuple[int, str]] = []

        async def _record(instance_id: int, state: str) -> None:
            published.append((instance_id, state))

        dispatcher._publish_circuit_breaker = _record
        changed = await dispatcher.apply_refresh(EventType.SET, [updated])
        await asyncio.sleep(0)

        assert changed is True
        assert dispatcher._cb_manager.is_open(5)
        assert published == []

    @pytest.mark.asyncio
    async def test_del_closed_publish_deferred_when_shm_fails(self):
        """A failed SHM unblock must defer the PUB, never drop it: _pending_blocked re-PUBs from
        the heartbeat drain once the SHM write lands. Dropping it would re-open the permanent-block
        window this fix closes.
        """
        writer = _DummyWorkloadWriter()
        writer.set_blocked = MagicMock(side_effect=RuntimeError("shm down"))
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(4, (40,))
        await instance_manager.refresh_instances(EventType.ADD, [inst])

        published: list[tuple[int, str]] = []

        async def _record(instance_id: int, state: str) -> None:
            published.append((instance_id, state))

        dispatcher._publish_circuit_breaker = _record
        await dispatcher.apply_refresh(EventType.DEL, [inst])
        await asyncio.sleep(0)

        assert published == []
        assert dispatcher._pending_blocked[4] is False
        assert dispatcher._pending_blocked_pub[4] == "closed"

    @pytest.mark.asyncio
    async def test_dirty_snapshot_is_retried_even_when_next_refresh_is_a_noop(self):
        """A write_snapshot failure leaves _snapshot_dirty set; a later apply_refresh whose own IM
        delta is a no-op (idempotent retry) must still force write_snapshot while dirty, so IM/SHM
        cannot stay diverged forever just because no further real change ever arrives (P0 fix).
        """
        writer = _DummyWorkloadWriter()
        writer.write_snapshot = MagicMock(side_effect=RuntimeError("shm write failed"))
        dispatcher, instance_manager, *_ = _make_dispatcher(workload_writer=writer)
        inst = _make_instance(1, (10,))

        with pytest.raises(RuntimeError):
            await dispatcher.apply_refresh(EventType.ADD, [inst])
        assert dispatcher._snapshot_dirty is True

        writer.write_snapshot = MagicMock()  # recovers
        instance_manager.refresh_instances = AsyncMock(return_value=(False, []))  # idempotent no-op
        changed = await dispatcher.apply_refresh(EventType.ADD, [inst])

        assert changed is False
        writer.write_snapshot.assert_called_once()
        assert dispatcher._snapshot_dirty is False

    @pytest.mark.asyncio
    async def test_retry_dirty_snapshot_converges_from_heartbeat_loop(self):
        """The heartbeat-driven retry (no new instance-list event at all) must also clear dirty."""
        writer = _DummyWorkloadWriter()
        dispatcher, *_ = _make_dispatcher(workload_writer=writer)
        dispatcher._snapshot_dirty = True

        dispatcher._retry_dirty_snapshot()

        assert writer.snapshots == 1
        assert dispatcher._snapshot_dirty is False


class TestSchedulerFrontendTransport:
    @pytest.mark.asyncio
    async def test_recv_returns_none_when_no_socket(self):
        transport = _SchedulerFrontendTransport(MagicMock())
        client_id, frames = await transport.recv()
        assert client_id is None
        assert frames == []

    @pytest.mark.asyncio
    async def test_recv_valid_message(self):
        mock_socket = AsyncMock()
        mock_socket.recv_multipart = AsyncMock(return_value=[b"client-id", b"", b"payload-frame"])
        transport = _SchedulerFrontendTransport(MagicMock())
        transport._socket = mock_socket

        client_id, frames = await transport.recv()
        assert client_id == b"client-id"
        assert frames == [b"payload-frame"]

    @pytest.mark.asyncio
    async def test_recv_too_few_parts_returns_none(self):
        """Message with fewer than 3 parts is considered malformed."""
        mock_socket = AsyncMock()
        mock_socket.recv_multipart = AsyncMock(return_value=[b"client-id", b""])
        transport = _SchedulerFrontendTransport(MagicMock())
        transport._socket = mock_socket

        client_id, frames = await transport.recv()
        assert client_id is None
        assert frames == []

    @pytest.mark.asyncio
    async def test_send_noop_when_no_socket(self):
        transport = _SchedulerFrontendTransport(MagicMock())
        # Should not raise even when socket is None
        await transport.send(b"client", [b"response"])

    @pytest.mark.asyncio
    async def test_send_calls_socket_send_multipart(self):
        mock_socket = AsyncMock()
        transport = _SchedulerFrontendTransport(MagicMock())
        transport._socket = mock_socket

        await transport.send(b"client-id", [b"response-frame"])
        mock_socket.send_multipart.assert_called_once()
        sent_frames = mock_socket.send_multipart.call_args[0][0]
        assert b"client-id" in sent_frames

    @pytest.mark.asyncio
    async def test_bind_sets_router_mandatory(self):
        """ROUTER_MANDATORY makes sends to disconnected peers fail loudly instead of silently dropping."""
        import zmq

        mock_socket = MagicMock()
        mock_context = MagicMock()
        mock_context.socket.return_value = mock_socket

        transport = _SchedulerFrontendTransport(mock_context)
        await transport.bind("ipc:///tmp/test_scheduler_mandatory")

        mock_socket.setsockopt.assert_any_call(zmq.ROUTER_MANDATORY, 1)

    @pytest.mark.asyncio
    async def test_send_swallows_peer_gone_zmq_error(self):
        """A ZMQError (peer left the ROUTER table) is logged, not raised: the loop keeps serving."""
        import zmq

        mock_socket = AsyncMock()
        mock_socket.send_multipart = AsyncMock(side_effect=zmq.ZMQError(zmq.EHOSTUNREACH, "Host unreachable"))
        transport = _SchedulerFrontendTransport(MagicMock())
        transport._socket = mock_socket

        await transport.send(b"gone-client", [b"response-frame"])
        mock_socket.send_multipart.assert_called_once()

    @pytest.mark.asyncio
    async def test_bind_creates_router_socket_and_binds(self):
        import zmq

        mock_socket = MagicMock()
        mock_context = MagicMock()
        mock_context.socket.return_value = mock_socket

        transport = _SchedulerFrontendTransport(mock_context)
        await transport.bind("ipc:///tmp/test_scheduler")

        mock_context.socket.assert_called_once_with(zmq.ROUTER)
        mock_socket.bind.assert_called_once_with("ipc:///tmp/test_scheduler")
        assert transport._socket is mock_socket

    @pytest.mark.asyncio
    async def test_disconnect_closes_socket_and_sets_none(self):
        mock_socket = MagicMock()
        transport = _SchedulerFrontendTransport(MagicMock())
        transport._socket = mock_socket

        await transport.disconnect()
        mock_socket.close.assert_called_once()
        assert transport._socket is None

    @pytest.mark.asyncio
    async def test_disconnect_handles_close_exception(self):
        """close() error should be swallowed; socket still set to None."""
        mock_socket = MagicMock()
        mock_socket.close.side_effect = Exception("zmq close error")
        transport = _SchedulerFrontendTransport(MagicMock())
        transport._socket = mock_socket

        await transport.disconnect()
        assert transport._socket is None


def _make_server() -> AsyncSchedulerServer:
    """Create an AsyncSchedulerServer without calling start() (no real ZMQ)."""
    config = CoordinatorConfig()
    return AsyncSchedulerServer(config)


class TestAsyncSchedulerServerStop:
    @pytest.mark.asyncio
    async def test_stop_releases_all_resources(self):
        server = _make_server()

        # Save references BEFORE stop() nullifies them
        mock_writer = MagicMock()
        mock_pub = MagicMock()
        mock_disconnect = AsyncMock()
        mock_transport = AsyncMock()
        mock_transport.disconnect = mock_disconnect
        mock_context = MagicMock()

        server._workload_writer = mock_writer
        server._pub_socket = mock_pub
        server._transport = mock_transport
        server.context = mock_context

        await server.stop()

        mock_writer.release.assert_called_once()
        mock_pub.close.assert_called_once()
        mock_disconnect.assert_called_once()
        mock_context.term.assert_called_once()
        assert server._workload_writer is None
        assert server._pub_socket is None

    @pytest.mark.asyncio
    async def test_stop_with_empty_state_does_not_raise(self):
        """stop() with all attributes None must complete without error."""
        server = _make_server()
        await server.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_active_tasks(self):
        server = _make_server()

        async def long_running():
            await asyncio.sleep(100)

        task = asyncio.create_task(long_running())
        server._active_tasks.add(task)
        task.add_done_callback(server._active_tasks.discard)

        await server.stop()

        assert task.cancelled() or task.done()
        assert len(server._active_tasks) == 0

    @pytest.mark.asyncio
    async def test_stop_handles_heartbeat_task_cancellation(self):
        server = _make_server()

        async def heartbeat_stub():
            await asyncio.sleep(100)

        server._heartbeat_task = asyncio.create_task(heartbeat_stub())
        await server.stop()
        assert server._heartbeat_task is None

    @pytest.mark.asyncio
    async def test_stop_swallows_writer_release_error(self):
        server = _make_server()
        mock_writer = MagicMock()
        mock_writer.release.side_effect = Exception("release error")
        server._workload_writer = mock_writer
        server._transport = AsyncMock()

        # Must not raise
        await server.stop()


class TestAsyncSchedulerServerPublishInstanceChanged:
    @pytest.mark.asyncio
    async def test_noop_when_no_pub_socket(self):
        server = _make_server()
        server._pub_socket = None
        # Should complete silently
        await server._publish_instance_changed()

    @pytest.mark.asyncio
    async def test_sends_topic_and_version(self):
        from motor.coordinator.scheduler.runtime.zmq_protocol import (
            INSTANCE_CHANGE_TOPIC,
        )

        server = _make_server()
        mock_pub = AsyncMock()
        server._pub_socket = mock_pub
        server._workload_writer = _DummyWorkloadWriter(instance_version=42)

        await server._publish_instance_changed()

        mock_pub.send_multipart.assert_called_once()
        call_args = mock_pub.send_multipart.call_args[0][0]
        assert call_args[0] == INSTANCE_CHANGE_TOPIC
        assert call_args[1] == b"42"

    @pytest.mark.asyncio
    async def test_send_exception_is_swallowed(self):
        server = _make_server()
        mock_pub = AsyncMock()
        mock_pub.send_multipart.side_effect = Exception("zmq send error")
        server._pub_socket = mock_pub
        server._workload_writer = _DummyWorkloadWriter()

        # Must not raise
        await server._publish_instance_changed()

    @pytest.mark.asyncio
    async def test_add_event_appends_delta_frame(self):
        from motor.coordinator.scheduler.runtime.zmq_protocol import INSTANCE_CHANGE_TOPIC
        import msgspec

        server = _make_server()
        mock_pub = AsyncMock()
        server._pub_socket = mock_pub
        server._workload_writer = _DummyWorkloadWriter(instance_version=9)
        inst = _make_instance(7, (70,), role=PDRole.ROLE_P)

        await server._publish_instance_changed(EventType.ADD, [inst])

        frames = mock_pub.send_multipart.call_args[0][0]
        assert len(frames) == 3  # topic, version, delta
        assert frames[0] == INSTANCE_CHANGE_TOPIC
        assert frames[1] == b"9"
        delta = msgspec.msgpack.decode(frames[2])
        assert delta["event"] == "add"
        assert [i["id"] for i in delta["instances"]] == [7]

    @pytest.mark.asyncio
    async def test_set_event_sends_version_only(self):
        server = _make_server()
        mock_pub = AsyncMock()
        server._pub_socket = mock_pub
        server._workload_writer = _DummyWorkloadWriter(instance_version=9)
        inst = _make_instance(7, (70,), role=PDRole.ROLE_P)

        # SET is not delta-patched by workers; publish version only so they full-pull.
        await server._publish_instance_changed(EventType.SET, [inst])

        frames = mock_pub.send_multipart.call_args[0][0]
        assert len(frames) == 2


class TestSnapshotSchedMetricsKvUsagePenalty:
    """_snapshot_sched_metrics 发布的 D 实例 fresh_load 应与真实调度分一致（叠加 KV usage 惩罚）。"""

    @staticmethod
    def _make_server_with_instances(p_inst, d_inst) -> AsyncSchedulerServer:
        config = CoordinatorConfig()
        config.scheduler_config.endpoint_instance_score_weight = 0.0
        instance_manager = MagicMock()
        instance_manager.get_available_instances.side_effect = lambda role: {
            PDRole.ROLE_P: {p_inst.id: p_inst},
            PDRole.ROLE_D: {d_inst.id: d_inst},
            PDRole.ROLE_U: {},
        }[role]
        return AsyncSchedulerServer(config, instance_manager=instance_manager)

    @pytest.mark.asyncio
    async def test_d_role_fresh_load_includes_kv_usage_penalty(self):
        d_inst = _make_instance(2, (1,), role=PDRole.ROLE_D)
        d_ep = d_inst.get_all_endpoints()[0]
        # gathered_workload 应等于 endpoint workload 之和；Mgmt 侧两者均为 0，
        # 这里同时设置以模拟真实（worker 侧已从 SHM 同步）状态。
        d_ep.workload.active_tokens = 20.0
        d_inst.gathered_workload.active_tokens = 20.0
        p_inst = _make_instance(1, (1,), role=PDRole.ROLE_P)
        server = self._make_server_with_instances(p_inst, d_inst)

        p_ep = p_inst.get_all_endpoints()[0]
        usage = 0.5
        kv_usage.update_kv_usage_cache({(2, 1): usage})
        try:
            snapshot = server._snapshot_sched_metrics()
        finally:
            kv_usage.clear_kv_usage_cache()

        plain_d = LoadBalancePolicy.calculate_endpoint_score(
            d_inst, d_ep, role=PDRole.ROLE_D, instance_score_weight=0.0
        )
        expected_d = plain_d + usage * (d_inst.gathered_workload.calculate_workload_score() / 1)
        assert snapshot[(2, 1)][1] == pytest.approx(expected_d)
        assert snapshot[(2, 1)][1] != pytest.approx(plain_d)
        # P 实例不叠加惩罚。
        plain_p = LoadBalancePolicy.calculate_endpoint_score(
            p_inst, p_ep, role=PDRole.ROLE_P, instance_score_weight=0.0
        )
        assert snapshot[(1, 1)][1] == pytest.approx(plain_p)

    @pytest.mark.asyncio
    async def test_d_role_fresh_load_falls_back_to_plain_score_without_usage(self):
        """无 KV usage 数据时回退为裸分，不影响指标发布。"""
        d_inst = _make_instance(2, (1,), role=PDRole.ROLE_D)
        d_ep = d_inst.get_all_endpoints()[0]
        d_ep.workload.active_tokens = 20.0
        d_inst.gathered_workload.active_tokens = 20.0
        p_inst = _make_instance(1, (1,), role=PDRole.ROLE_P)
        server = self._make_server_with_instances(p_inst, d_inst)

        snapshot = server._snapshot_sched_metrics()

        plain_d = LoadBalancePolicy.calculate_endpoint_score(
            d_inst, d_ep, role=PDRole.ROLE_D, instance_score_weight=0.0
        )
        assert snapshot[(2, 1)][1] == pytest.approx(plain_d)


class TestSnapshotSchedMetricsUsesShmTokens:
    """_snapshot_sched_metrics 必须从 workload SHM 读取实时 active_tokens，而非 stale 的 endpoint.workload。

    Mgmt 侧 endpoint.workload 不会被 Infer Worker 的 CAS 更新，若直接读取则 a_tokens/fresh_load
    永远为 0。回归拦截：SHM 有 token 时，指标必须反映 SHM 值。
    """

    @staticmethod
    def _make_server(p_inst, d_inst, *, score_weight: float = 0.0) -> AsyncSchedulerServer:
        config = CoordinatorConfig()
        config.scheduler_config.endpoint_instance_score_weight = score_weight
        instance_manager = MagicMock()
        instance_manager.get_available_instances.side_effect = lambda role: {
            PDRole.ROLE_P: {p_inst.id: p_inst},
            PDRole.ROLE_D: {d_inst.id: d_inst},
            PDRole.ROLE_U: {},
        }[role]
        return AsyncSchedulerServer(config, instance_manager=instance_manager)

    @pytest.mark.asyncio
    async def test_a_tokens_and_fresh_load_reflect_shm_active_tokens(self):
        """SHM 中的 active_tokens 必须出现在 a_tokens 指标里，fresh_load 也基于它计算。"""
        d_inst = _make_instance(2, (1,), role=PDRole.ROLE_D)
        p_inst = _make_instance(1, (1,), role=PDRole.ROLE_P)
        # endpoint.workload 保持 0（模拟 Mgmt 侧从未被更新）。
        server = self._make_server(p_inst, d_inst, score_weight=0.0)

        # 模拟 workload SHM 中 Infer Worker CAS 更新后的实时 token。
        shm_workload = {(1, 1): (100.0, 2, 7), (2, 1): (250.0, 0, 12)}
        server._workload_writer = MagicMock()
        server._workload_writer.read_endpoint_workload.return_value = shm_workload

        snapshot = server._snapshot_sched_metrics()

        # a_tokens 必须来自 SHM，而非 endpoint.workload（0）。
        assert snapshot[(1, 1)][2] == pytest.approx(100.0)
        assert snapshot[(2, 1)][2] == pytest.approx(250.0)
        # score_weight=0 时 fresh_load == endpoint_score == a_tokens。
        assert snapshot[(1, 1)][1] == pytest.approx(100.0)
        assert snapshot[(2, 1)][1] == pytest.approx(250.0)
        # cnt / total_cnt 必须来自 SHM（在途 / 累计）。
        assert snapshot[(1, 1)][3] == 2
        assert snapshot[(1, 1)][4] == 7
        assert snapshot[(2, 1)][3] == 0
        assert snapshot[(2, 1)][4] == 12

    @pytest.mark.asyncio
    async def test_fresh_load_includes_instance_score_weight_from_shm(self):
        """instance_score_weight > 0 时，fresh_load 必须叠加实例级 SHM token 均值。"""
        # D 实例有 2 个 endpoint，模拟 DP=2。
        d_inst = _make_instance(2, (1, 2), role=PDRole.ROLE_D)
        p_inst = _make_instance(1, (1,), role=PDRole.ROLE_P)
        server = self._make_server(p_inst, d_inst, score_weight=1.0)

        # SHM: D 实例两个 endpoint 分别 100/300，P 实例 50。
        shm_workload = {(1, 1): (50.0, 0, 0), (2, 1): (100.0, 1, 3), (2, 2): (300.0, 0, 0)}
        server._workload_writer = MagicMock()
        server._workload_writer.read_endpoint_workload.return_value = shm_workload

        snapshot = server._snapshot_sched_metrics()

        # D 实例: instance_token_sum = 400, endpoint_count = 2
        # fresh_load(2,1) = 100 + 1.0 * (400 / 2) = 300
        # fresh_load(2,2) = 300 + 1.0 * (400 / 2) = 500
        assert snapshot[(2, 1)][2] == pytest.approx(100.0)
        assert snapshot[(2, 2)][2] == pytest.approx(300.0)
        assert snapshot[(2, 1)][1] == pytest.approx(300.0)
        assert snapshot[(2, 2)][1] == pytest.approx(500.0)
        # P 实例: instance_token_sum = 50, endpoint_count = 1
        # fresh_load(1,1) = 50 + 1.0 * (50 / 1) = 100
        assert snapshot[(1, 1)][1] == pytest.approx(100.0)

    @pytest.mark.asyncio
    async def test_falls_back_to_endpoint_workload_when_shm_missing(self):
        """endpoint 不在 SHM 中时，回退到 endpoint.workload（覆盖刚注册尚未写 SHM 的边界）。"""
        d_inst = _make_instance(2, (1,), role=PDRole.ROLE_D)
        p_inst = _make_instance(1, (1,), role=PDRole.ROLE_P)
        # 手动设置 endpoint workload，模拟 SHM 尚未写入但 IM 已有值的场景。
        d_ep = d_inst.get_all_endpoints()[0]
        d_ep.workload.active_tokens = 42.0
        server = self._make_server(p_inst, d_inst, score_weight=0.0)

        # SHM 只有 P 实例，没有 D 实例。
        shm_workload = {(1, 1): (10.0, 0, 0)}
        server._workload_writer = MagicMock()
        server._workload_writer.read_endpoint_workload.return_value = shm_workload

        snapshot = server._snapshot_sched_metrics()

        # P 实例来自 SHM。
        assert snapshot[(1, 1)][2] == pytest.approx(10.0)
        # D 实例不在 SHM，回退到 endpoint.workload。
        assert snapshot[(2, 1)][2] == pytest.approx(42.0)


class TestSnapshotSchedMetricsToShmSeam:
    """接缝测试：_snapshot_sched_metrics 产出必须能被 SchedulerMetricsShmWriter 消费并回读。"""

    @pytest.mark.asyncio
    async def test_snapshot_round_trips_through_sched_metrics_shm(self):
        d_inst = _make_instance(2, (1,), role=PDRole.ROLE_D)
        d_inst.gathered_workload.active_tokens = 20.0
        p_inst = _make_instance(1, (1,), role=PDRole.ROLE_P)
        config = CoordinatorConfig()
        config.scheduler_config.endpoint_instance_score_weight = 0.0
        instance_manager = MagicMock()
        instance_manager.get_available_instances.side_effect = lambda role: {
            PDRole.ROLE_P: {p_inst.id: p_inst},
            PDRole.ROLE_D: {d_inst.id: d_inst},
            PDRole.ROLE_U: {},
        }[role]
        server = AsyncSchedulerServer(config, instance_manager=instance_manager)

        # macOS POSIX shm 名上限 31 字符，测试名保持短前缀 + 短随机后缀。
        name = f"tsm_{os.getpid()}_{time.monotonic_ns() % 1_000_000}"
        shm = shared_memory.SharedMemory(
            name=name, create=True, size=sched_metrics_shm_total_size(DEFAULT_SCHED_METRICS_SHM_MAX_ENTRIES)
        )
        try:
            writer = SchedulerMetricsShmWriter(shm, max_entries=DEFAULT_SCHED_METRICS_SHM_MAX_ENTRIES)
            snapshot = server._snapshot_sched_metrics()
            # 全部条目都是 5 元组（role, fresh_load, active_tokens, cnt, total_cnt）。
            assert snapshot
            for values in snapshot.values():
                assert len(values) == 5

            writer.write_snapshot(snapshot)

            reader = SchedulerMetricsShmReader(writer.shm_name)
            reader.attach()
            try:
                got = reader.read_snapshot()
                assert got == snapshot
            finally:
                reader.detach()
        finally:
            writer.release()
            shm.close()
            shm.unlink()
