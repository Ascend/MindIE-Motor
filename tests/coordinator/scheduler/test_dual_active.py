# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
import os
import socket
from collections.abc import Callable
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest
import zmq.asyncio
from motor.common.resources.instance import PDRole
from motor.config.coordinator import DualActiveConfig
from motor.coordinator.scheduler.runtime import zmq_protocol
from motor.coordinator.scheduler.runtime.dual_scheduler_server import DualAsyncSchedulerServer
from motor.coordinator.scheduler.runtime.dual_active import (
    PEER_WORKLOAD_TOPIC,
    DualActiveWorkloadSync,
    RemoteWorkloadRegistry,
    WorkloadChangeWindow,
    workload_delta,
)
from motor.coordinator.scheduler.runtime.dual_workload_protocol import workload_notification_address
from motor.coordinator.scheduler.runtime.scheduler_server import AsyncSchedulerServer, _SchedulerRequestDispatcher
from motor.coordinator.scheduler.runtime.workload_shm.layout import DEFAULT_WORKLOAD_SHM_MAX_ENTRIES, FLAG_VALID
from motor.coordinator.scheduler.runtime.workload_shm.native import NativeWorkloadShmError
from motor.coordinator.scheduler.runtime.workload_shm.writer import WorkloadSharedMemoryOwner
from tests.coordinator.scheduler.dual_fixtures import (
    _config,
    _entry,
    _peer_snapshot,
    _peer_view,
    _prefill,
    _worker_frames,
)

PEERS = {"10.0.0.2"}


def _sync(provider: Callable = list, *, ip: str = "10.0.0.1", **settings: object) -> DualActiveWorkloadSync:
    config = DualActiveConfig(enable_dual_active=True, cluster_id="service-a", pod_uid="pod-a", pod_ip=ip, **settings)
    sync = DualActiveWorkloadSync(config, provider, AsyncMock(), f"dual_{config.peer_port}")
    sync._publisher = AsyncMock()
    return sync


def _sent(sync: DualActiveWorkloadSync) -> list[dict]:
    return [msgspec.msgpack.decode(call.args[0][1]) for call in sync._publisher.send_multipart.await_args_list]


def _delta(sequence: int, tokens: float) -> dict:
    return {**_peer_snapshot(sequence, tokens=tokens), "protocol_version": 2, "kind": "delta"}


def _server(uid: str = "pod-a") -> DualAsyncSchedulerServer:
    config = _config(True, False)
    dual = config.dual_active_config
    dual.cluster_id, dual.pod_ip, dual.pod_uid = "service-a", "10.0.0.1", uid
    server = DualAsyncSchedulerServer(config)
    server.instance_manager = Mock()
    server.instance_manager.get_available_instances.side_effect = (
        lambda role: {1: _prefill()} if role in (None, PDRole.ROLE_P) else {}
    )
    server._pub_socket = AsyncMock()
    return server


def test_remote_registry_accepts_only_new_complete_books():
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.1")

    assert registry.apply_snapshot(_peer_snapshot(1), PEERS) is True
    assert registry.apply_snapshot(_peer_snapshot(1, tokens=99.0), PEERS) is False
    assert registry.current_view()["entries"][0]["active_tokens"] == 12.0

    assert registry.apply_snapshot(_peer_snapshot(1, incarnation="run-b", tokens=3.0), PEERS) is True
    assert registry.apply_snapshot(_peer_snapshot(2, incarnation="run-a", tokens=99.0), PEERS) is False
    assert registry.current_view()["entries"][0]["active_tokens"] == 3.0


def test_remote_view_sums_peers_without_mutating_their_books():
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.1")
    other = dict(_peer_snapshot(1, tokens=4), sender_id="pod-c", sender_ip="10.0.0.3")
    assert registry.apply_snapshot(_peer_snapshot(1), PEERS)
    assert registry.apply_snapshot(other, PEERS | {"10.0.0.3"})
    assert registry.current_view()["entries"] == [_entry(1, 16)]
    assert registry.retain_peers(PEERS)
    assert registry.current_view()["entries"] == [_entry(1, 12)]


@pytest.mark.parametrize("incremental", [True, False])
async def test_worker_views_resolve_conflicting_peers_against_current_topology(monkeypatch, incremental):
    server = _server()
    server.config.dual_active_config.enable_incremental_sync = incremental
    monkeypatch.setattr(DualActiveWorkloadSync, "start", AsyncMock())
    get_view = await server._start_workload_sync("test")
    sync = server._dual_workload_sync
    other = _entry(1, 4, "192.0.2.11|8000||0")
    peer = dict(_peer_snapshot(1), sender_id="pod-c", sender_ip="10.0.0.3", entries=[other, _entry(2, 5)])
    assert sync._registry.apply_snapshot(_peer_snapshot(1), PEERS)
    assert sync._registry.apply_snapshot(peer, PEERS | {"10.0.0.3"})

    async def check(expected, changes):
        await sync._emit_view()
        full = get_view()
        message = msgspec.msgpack.decode(server._pub_socket.send_multipart.call_args.args[0][1])
        assert full["entries"] == expected
        assert message == ({**full, "kind": "delta", "entries": changes} if incremental and changes else full)
        return full["revision"]

    first = await check([_entry(1, 12), _entry(2, 5)], None)
    # Peers are unchanged. Only local endpoint identities change between periodic refreshes.
    server.instance_manager.get_available_instances.side_effect = None
    server.instance_manager.get_available_instances.return_value = {}
    assert await check([_entry(2, 5)], [_entry(1, 0)]) == first + 1
    server.instance_manager.get_available_instances.return_value = {1: _prefill(ip="192.0.2.11")}
    assert await check([other, _entry(2, 5)], [other]) == first + 2
    assert await check([other, _entry(2, 5)], None) == first + 2


def test_remote_registry_rejects_invalid_local_and_sender_ips():
    with pytest.raises(ValueError):
        RemoteWorkloadRegistry("service-a", "pod-a", "invalid")
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.1")
    with pytest.raises(ValueError):
        registry.apply_snapshot({**_peer_snapshot(1), "sender_ip": "invalid"}, PEERS)


def test_remote_registry_rejects_wrong_cluster_and_clears_removed_peer():
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.1")
    snapshot = {**_peer_snapshot(1), "cluster_id": "service-b"}
    with pytest.raises(ValueError, match="cluster_id mismatch"):
        registry.apply_snapshot(snapshot, PEERS)

    assert registry.apply_snapshot(_peer_snapshot(1), PEERS) is True
    assert registry.retain_peers(set()) is True
    assert registry.current_view()["entries"] == []


async def test_peer_expiry_uses_two_full_sync_intervals(monkeypatch):
    sync = _sync(full_sync_interval_ms=250)
    publish = sync._on_view_changed
    publish.side_effect = [OSError("send failed"), None]
    expire = Mock(return_value=True)
    monkeypatch.setattr(sync._registry, "expire_stale_peers", expire)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, None, asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await sync._peer_timeout_loop()
    expire.assert_called_with(0.5)
    assert publish.await_count == 2


def test_remote_registry_expires_peer_that_stops_publishing(monkeypatch):
    now = 100.0
    monkeypatch.setattr("motor.coordinator.scheduler.runtime.dual_active.time.monotonic", lambda: now)
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.3")
    assert registry.current_view()["reverse_preference"] is None
    assert registry.apply_snapshot(_peer_snapshot(1), PEERS)
    assert registry.current_view()["reverse_preference"] is True
    now += 1
    assert not registry.expire_stale_peers(1)
    now += 0.01
    assert registry.expire_stale_peers(1)
    assert registry.current_view()["entries"] == []
    assert registry.current_view()["reverse_preference"] is None

    # Only a fresh full snapshot restores staggering, even if the peer is idle.
    assert not registry.apply_snapshot(_peer_snapshot(1), PEERS)
    assert not registry.apply_snapshot(_delta(2, 21.0), PEERS)
    assert registry.apply_snapshot(_peer_snapshot(3, tokens=0), PEERS)
    assert registry.current_view()["reverse_preference"] is True


async def test_peer_discovery_connects_only_to_normalized_remote_addresses(monkeypatch):
    sync = _sync(ip="[2001:db8::1]", peer_port=1030)
    sync._subscriber = Mock()
    hosts = ["2001:db8::1", "10.0.0.2", "2001:0db8::2", "2001:db8::2"]
    records = [(None, None, None, "", (host, 1030)) for host in hosts]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=records))

    await sync._refresh_peer_endpoints()

    assert sorted(call.args[0] for call in sync._subscriber.connect.call_args_list) == [
        "tcp://10.0.0.2:1030",
        "tcp://[2001:db8::2]:1030",
    ]


@pytest.mark.parametrize("host,family", [("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)])
async def test_dual_sync_exchanges_workload_over_ip_network(monkeypatch, host, family):
    """Verify bidirectional sync on IPv4 and IPv6 after a transient discovery failure."""
    if family == socket.AF_INET6 and not socket.has_ipv6:
        pytest.skip("IPv6 unavailable on this host")
    with socket.socket(family) as port_socket:
        port_socket.bind((host, 0))
        port = port_socket.getsockname()[1]
    context = zmq.asyncio.Context()
    publisher = context.socket(zmq.PUB)
    subscriber = context.socket(zmq.SUB)
    for peer_socket in (publisher, subscriber):
        peer_socket.setsockopt(zmq.IPV6, 1)
    subscriber.subscribe(b"coordinator_workload")
    address = f"tcp://[{host}]" if family == socket.AF_INET6 else f"tcp://{host}"
    publisher.bind(f"{address}:*")
    peer_address = publisher.getsockopt(zmq.LAST_ENDPOINT).decode()
    sync = _sync(ip=host, peer_port=port, peer_discovery_interval_seconds=0.05)
    first_attempt = True

    async def discover():
        nonlocal first_attempt
        if first_attempt:
            first_attempt = False
            raise socket.gaierror("temporary DNS failure")
        if peer_address not in sync._peer_endpoints:
            sync._subscriber.connect(peer_address)
            sync._peer_endpoints = {peer_address: host}

    monkeypatch.setattr(sync, "_refresh_peer_endpoints", discover)
    payload = {**_peer_snapshot(1), "sender_ip": host}
    try:
        await sync.start()
        subscriber.connect(f"{address}:{port}")
        received = False
        async with asyncio.timeout(3):
            while not received or not sync.current_view["entries"]:
                await publisher.send_multipart([b"coordinator_workload", msgspec.msgpack.encode(payload)])
                await sync._publish_snapshot(full=True)
                if await subscriber.poll(20):
                    frames = await subscriber.recv_multipart()
                    assert msgspec.msgpack.decode(frames[1])["sender_id"] == "pod-a"
                    received = True
                await asyncio.sleep(0.01)
        assert sync.current_view["entries"] == payload["entries"]
    finally:
        await sync.stop()
        publisher.close(0)
        subscriber.close(0)
        context.term()


def test_change_window_deadline_is_anchored_to_first_notification():
    window = WorkloadChangeWindow(DualActiveConfig())
    assert window.deadline(0.0) is None
    assert window.notify(0.0)
    for index in range(1, 8):
        assert not window.notify(index / 1000)
    assert window.deadline(0.010) == pytest.approx(0.010)

    window.reset()
    assert window.notify(0.100)
    assert window.deadline(0.100) == pytest.approx(0.110)
    for index in range(8):
        window.notify(0.112 + index / 1000)
    assert window.deadline(0.130) == pytest.approx(0.140)


def test_sync_uses_configured_change_threshold_and_both_deadlines():
    window = _sync(sync_window_ms=5, sync_change_threshold=2, quiet_window_ms=17)._window
    assert window.notify(0.0)
    assert not window.notify(0.004)
    assert window.deadline(0.005) == pytest.approx(0.005)

    window.reset()
    assert window.notify(1.0)
    assert not window.notify(1.005)
    assert window.deadline(1.005) == pytest.approx(1.017)
    assert not window.notify(1.016)
    assert window.deadline(1.016) == pytest.approx(1.017)


def test_delta_can_clear_a_reservation_and_requires_full_after_gap():
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.1")
    assert registry.apply_snapshot(_delta(1, 5.0), PEERS) is False
    assert registry.apply_snapshot(_peer_snapshot(1), PEERS) is True
    assert registry.apply_snapshot(_delta(2, 0.0), PEERS) is True
    assert registry.current_view()["entries"] == []
    assert registry.apply_snapshot(_delta(4, 9.0), PEERS) is False
    assert registry.apply_snapshot(_delta(3, 7.0), PEERS) is False
    assert registry.apply_snapshot(_peer_snapshot(5, tokens=9.0), PEERS) is True
    assert registry.apply_snapshot(_delta(6, 12.0), PEERS) is True
    assert registry.current_view()["entries"][0]["active_tokens"] == 12.0


def test_delta_omits_unchanged_endpoints_and_transmits_zero():
    original = _peer_snapshot(1)["entries"][0]
    stable = {**original, "endpoint_id": 2}
    new = {**original, "endpoint_id": 3}
    previous = {(1, 0): original, (1, 2): stable}
    current = {(1, 2): stable.copy(), (1, 3): new}
    assert workload_delta(previous, previous.copy()) == []
    assert workload_delta(previous, current) == [new, {**original, "active_tokens": 0.0}]


async def test_full_sync_only_skips_notifications_and_deltas():
    sync = _sync(lambda: _peer_snapshot(1)["entries"], enable_incremental_sync=False)
    await sync._publish_snapshot(full=False)
    await sync._publish_snapshot(full=True)
    sync._publisher.send_multipart.assert_awaited_once()
    assert _sent(sync)[0]["kind"] == "full"

    # A peer still sending deltas must not affect the view between full snapshots.
    sync._peer_endpoints = {"tcp://10.0.0.2:1030": "10.0.0.2"}
    frames = [
        [PEER_WORKLOAD_TOPIC, msgspec.msgpack.encode(payload)]
        for payload in (_peer_snapshot(1), _delta(2, 99), _peer_snapshot(3, tokens=7))
    ]
    sync._subscriber = AsyncMock()
    sync._subscriber.recv_multipart.side_effect = [*frames, asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await sync._receive_loop()
    views = sync._on_view_changed.await_args_list
    assert [call.args[0]["entries"][0]["active_tokens"] for call in views] == [12, 7]


async def test_sparse_snapshot_limit_and_zero_delta():
    rows = [_entry(i, 0) for i in range(4097)]
    sync = _sync(lambda: rows)
    rows[-1]["active_tokens"] = 12
    await sync._publish_snapshot(full=True)
    rows[-1]["active_tokens"] = 0
    await sync._publish_snapshot(full=False)
    full, delta = _sent(sync)
    assert full["kind"] == "full" and full["entries"] == [{**rows[-1], "active_tokens": 12}]
    assert delta["kind"] == "delta" and delta["entries"] == [rows[-1]]


async def test_periodic_full_repeats_view_for_worker_that_missed_clear():
    sync = _sync(full_sync_interval_ms=10)
    views = asyncio.Queue()
    sync._on_view_changed = views.put
    sync._registry.apply_snapshot(_peer_snapshot(1), PEERS)
    initial = sync.current_view
    assert initial["entries"] == _peer_snapshot(1)["entries"]
    sync._registry.retain_peers(set())
    await sync._emit_view()
    task = asyncio.create_task(sync._publish_loop())
    try:
        first = views.get_nowait()
        assert await asyncio.wait_for(views.get(), timeout=1) == first
        assert first["entries"] == []
        assert first["revision"] > initial["revision"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_dual_metrics_score_combined_tokens_only_for_matching_endpoint():
    server = _server()
    server._workload_writer = Mock()
    server._workload_writer.read_endpoint_workload.return_value = {(1, 0): (5.0, 1, 10)}
    server._endpoint_instance_score_weight = 0.5
    server._remote_workload_view = _peer_view(7)
    assert server._snapshot_sched_metrics()[1, 0][1:] == (18.0, 5.0, 1, 10, 7.0)
    server._remote_workload_view["entries"][0]["endpoint_identity"] = "old"
    assert server._snapshot_sched_metrics()[1, 0][1:] == (7.5, 5.0, 1, 10, 0.0)
    for preference in (None, False, True):
        server._remote_workload_view = dict(_peer_view(0), reverse_preference=preference)
        assert server._snapshot_sched_metrics().peer_sync_up is (preference is not None)


@pytest.mark.parametrize("dual,standby", [(False, False), (False, True), (True, True), (True, False)])
async def test_instance_fetch_only_returns_peer_in_dual_mode(dual, standby, monkeypatch):
    config = _config(dual, standby)
    server = AsyncSchedulerServer(config)
    sync = Mock(start=AsyncMock(), current_view={"view_id": "mgmt", "revision": 0, "entries": []})
    factory = Mock(return_value=sync)
    monkeypatch.setattr("motor.coordinator.scheduler.runtime.dual_scheduler_server.DualActiveWorkloadSync", factory)
    provider = await server._start_workload_sync("test")
    dispatcher = _SchedulerRequestDispatcher(
        server.instance_manager, server.scheduler, config, remote_workload_provider=provider
    )
    request = zmq_protocol.SchedulerRequest(
        request_type=zmq_protocol.SchedulerRequestType.GET_AVAILABLE_INSTANCES, request_id="get", data={}
    )
    response = await dispatcher.dispatch(request)
    if dual and not standby:
        sync.start.assert_awaited_once()
        assert response.data["remote_workload"] == sync.current_view
    else:
        factory.assert_not_called()
        assert "remote_workload" not in response.data


def test_pods_reusing_pid_get_distinct_local_notification_addresses():
    a = _server("pod-a")._workload_shm_name()
    b = _server("pod-b")._workload_shm_name()
    assert workload_notification_address(a) != workload_notification_address(b)
    assert len(workload_notification_address(a).encode()) < 108
    assert AsyncSchedulerServer(_config(False, False))._workload_shm_name() == f"mindie_workload_{os.getpid()}"


@pytest.mark.parametrize("failure", ["missing", "header", "load", "short"])
async def test_shm_failure_keeps_sequence_and_requires_full_recovery(failure):
    server = _server()
    entries = [{**_entry(1, 7), "flags": FLAG_VALID}]
    native = Mock()
    native.read_header.return_value = {"entry_count": 1}
    native.load_entries.return_value = entries
    writer = WorkloadSharedMemoryOwner(server.instance_manager, native=native)
    server._workload_writer = writer
    sync = _sync(server._build_local_workload_snapshot)
    await sync._publish_snapshot(full=True)
    if failure == "missing":
        writer._native = None
    elif failure == "header":
        native.read_header.side_effect = OSError("unavailable")
    elif failure == "load":
        native.load_entries.side_effect = NativeWorkloadShmError("unavailable")
    else:
        native.load_entries.return_value = []
    await sync._publish_snapshot(full=False)
    await sync._publish_snapshot(full=True)
    assert sync._sequence == 1 and sync._last_published[(1, 0)]["active_tokens"] == 7
    sync._publisher.send_multipart.assert_awaited_once()

    writer._native = native
    native.read_header.side_effect = native.load_entries.side_effect = None
    native.load_entries.return_value = entries
    await sync._publish_snapshot(full=False)
    native.read_header.return_value = {"entry_count": 0}
    await sync._publish_snapshot(full=False)
    sent = _sent(sync)
    assert [(m["sequence"], m["kind"]) for m in sent] == [(1, "full"), (2, "full"), (3, "delta")]
    assert sent[0]["entries"] == sent[1]["entries"] and sent[2]["entries"] == [_entry(1, 0)]


@pytest.mark.parametrize("incremental", [True, False])
async def test_worker_publication_matches_sync_mode(incremental: bool) -> None:
    server = _server()
    server.config.dual_active_config.enable_incremental_sync = incremental
    for view, expected in _worker_frames():
        await server._on_remote_workload_view(view)
        assert server._get_remote_workload_view() == view
        topic, message = server._pub_socket.send_multipart.call_args.args[0]
        assert topic == zmq_protocol.REMOTE_WORKLOAD_TOPIC
        assert msgspec.msgpack.decode(message) == (expected if incremental else view)


def test_peer_accepts_local_capacity_and_rejects_overflow():
    registry = RemoteWorkloadRegistry("service-a", "pod-a", "10.0.0.1")
    cap = DEFAULT_WORKLOAD_SHM_MAX_ENTRIES
    payload = {**_peer_snapshot(1), "entries": [_entry(i, 1) for i in range(cap)]}
    assert registry.apply_snapshot(payload, PEERS)
    assert len(registry.current_view()["entries"]) == cap
    extra = {**payload, "sequence": 2, "entries": [*payload["entries"], _entry(cap, 5)]}
    with pytest.raises(ValueError, match="entry limit"):
        registry.apply_snapshot(extra, PEERS)
