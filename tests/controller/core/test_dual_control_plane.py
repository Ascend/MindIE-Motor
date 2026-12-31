# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from motor.common.resources import EventType, InsEventMsg
from motor.common.resources.instance import Instance, ReadOnlyInstance
from motor.config.controller import ControllerConfig
from motor.controller.api_client import coordinator_api_client as client
from motor.controller.api_client.coordinator_api_client import CoordinatorApiClient as Api
from motor.controller.api_client.dual_metrics import merge_pod_metrics
from motor.controller.core.event_pusher import EventPusher
from motor.controller.core.observer import ObserverEvent
from motor.controller.fault_tolerance.k8s.k8s_client import K8sClient
from motor.coordinator.domain.instance_manager import InstanceManager


@pytest.fixture
def dual(monkeypatch):
    http = MagicMock()
    monkeypatch.setattr(client, "SafeHTTPSClient", http)
    monkeypatch.setattr(Api, "coordinator_config", SimpleNamespace(dual_active_enabled=True))
    monkeypatch.setattr(Api, "uses_probe_discovery", lambda: False)
    monkeypatch.setattr(client, "_list_coordinator_pod_ips", lambda: ["b", "a"])
    monkeypatch.setattr(client, "_SYNCED_REVISIONS", {})
    monkeypatch.setattr(client, "_POD_REVISIONS", {"a": ("1", 0), "b": ("2", 0)})
    monkeypatch.setattr(client, "_instance_refresh_hosts", lambda: list(client._POD_REVISIONS) or [None])
    monkeypatch.setattr(Api, "_generate_client_args", lambda host: {"address": host})
    monkeypatch.setattr(Api, "_roster_recovery_until", None, raising=False)
    peer = http.return_value.__enter__.return_value
    peer.get.return_value = {"instances": []}
    return SimpleNamespace(http=http, post=peer.post, get=peer.get)


def test_failed_peer_retries_only_latest_snapshot(dual):
    event = InsEventMsg(event=EventType.SET, instances=[])
    assert Api.send_instance_refresh(event)
    assert not Api.unsynced_targets()
    dual.post.side_effect = [None, TimeoutError(), TimeoutError(), None]
    assert not Api.send_instance_refresh(InsEventMsg(event=EventType.DEL, instances=[]))
    for success in (False, True):
        assert Api.unsynced_targets() == ["b"]
        assert Api.send_instance_refresh(event, targets=Api.unsynced_targets()) == success
    assert not Api.unsynced_targets()
    assert [c.kwargs["address"] for c in dual.http.call_args_list] == ["a", "b", "a", "b", "b", "b"]


def test_restart_replacement_and_discovery_loss(dual):
    event = InsEventMsg(event=EventType.SET, instances=[])
    assert Api.send_instance_refresh(event)
    revisions = client._POD_REVISIONS
    revisions["b"] = ("2", 1)
    assert Api.unsynced_targets() == ["b"]
    assert Api.send_instance_refresh(event, targets=["b"])
    revisions["b"] = ("3", 0)
    assert Api.unsynced_targets() == ["b"]
    revisions.clear()
    assert not Api.send_instance_refresh(event)
    revisions["a"] = ("1", 0)
    assert Api.unsynced_targets() == ["a"]


def _consume_once(pusher: EventPusher) -> None:
    pusher.stop_event = MagicMock()
    pusher.stop_event.is_set.side_effect = [False, True]
    pusher._event_consumer()


def test_repair_empty_known_roster_only_once(dual):
    with patch("threading.Thread"):
        pusher = EventPusher(ControllerConfig())
    pusher._queue_peer_repair()
    assert pusher.event_queue.empty()
    pusher._roster_initialized = True
    pusher._queue_peer_repair()
    pusher._queue_peer_repair()
    assert pusher.event_queue.qsize() == 1
    _consume_once(pusher)
    assert dual.post.call_count == 2
    assert dual.post.call_args.kwargs["data"]["instances"] == []
    assert not Api.unsynced_targets()


def _instance(name: str, ident: int, role: str = "prefill") -> ReadOnlyInstance:
    return ReadOnlyInstance(Instance(job_name=name, model_name="model", id=ident, role=role))


def test_controller_restart_repairs_empty_peer_without_pruning_live_peer(dual):
    pusher = EventPusher(ControllerConfig())
    existing = {"instances": [{"id": i, "pool": "available"} for i in (1, 2)]}
    dual.get.side_effect = [existing, {"instances": []}, existing]
    pusher.update(_instance("d", 2, "decode"), ObserverEvent.INSTANCE_READY)
    _consume_once(pusher)  # ADD to both peers
    dual.post.reset_mock()
    _consume_once(pusher)  # only the empty peer can accept a partial SET
    assert Api.unsynced_targets() == ["a"]
    dual.post.assert_called_once()
    assert [i["id"] for i in dual.post.call_args.kwargs["data"]["instances"]] == [2]

    pusher.update(_instance("p", 1), ObserverEvent.INSTANCE_READY)
    pusher._next_peer_check = 0
    _consume_once(pusher)
    _consume_once(pusher)
    assert not Api.unsynced_targets()
    assert dual.http.call_args.kwargs["address"] == "a"
    snapshot = dual.post.call_args.kwargs["data"]
    assert snapshot["event"] == EventType.SET
    assert {i["id"] for i in snapshot["instances"]} == {1, 2}


def test_initial_set_does_not_wait_forever_for_lost_instance(dual, monkeypatch):
    now = 0
    monkeypatch.setattr(client, "time", SimpleNamespace(monotonic=lambda: now))
    dual.get.return_value = {"instances": [{"id": 1, "pool": "available"}]}
    empty = InsEventMsg(event=EventType.SET, instances=[])
    assert not Api.send_instance_refresh(empty)
    dual.post.assert_not_called()
    assert Api.unsynced_targets() == ["a", "b"]
    assert Api.send_instance_refresh(InsEventMsg(event=EventType.DEL, instances=[_instance("p", 1).to_instance()]))
    now += Api.controller_config.instance_config.instance_heartbeat_timeout
    assert Api.send_instance_refresh(empty)
    assert not Api.unsynced_targets()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_timeout", [False, True])
async def test_resume_after_partial_pause_repair_restores_both_peers(dual, resume_timeout):
    """A repair SET removes B's only record of P1, so incremental RESUME would be a no-op."""
    pusher = EventPusher(ControllerConfig())
    p1 = _instance("p1", 1)
    pusher.instances = {"p1": p1, "p2": _instance("p2", 2), "d": _instance("d", 3, "decode")}
    pusher._roster_initialized = True
    peers = {"a": InstanceManager(), "b": InstanceManager()}

    async def deliver(event, *, hosts=("a", "b"), timeout=None):
        dual.http.reset_mock()
        dual.post.side_effect = [TimeoutError() if host == timeout else None for host in hosts]
        _consume_once(pusher)
        assert [c.kwargs["address"] for c in dual.http.call_args_list] == list(hosts)
        assert dual.post.call_count == len(hosts)
        for post, host in zip(dual.post.call_args_list, hosts):
            msg = InsEventMsg.model_validate(post.kwargs["data"])
            assert msg.event == event
            if host != timeout:
                await peers[host].refresh_instances(msg.event, msg.instances)

    await deliver(EventType.SET)
    transitions = [
        (ObserverEvent.INSTANCE_PAUSED, EventType.PAUSE, True, {2, 3}),
        (ObserverEvent.INSTANCE_RESUMED, EventType.SET, resume_timeout, {1, 2, 3}),
    ]
    for change, event, failed, expected in transitions:
        pusher.update(p1, change)
        await deliver(event, timeout="b" if failed else None)
        if failed:
            assert Api.unsynced_targets() == ["b"]
            pusher._next_peer_check = 0
            await deliver(EventType.SET, hosts=("b",))
        assert not Api.unsynced_targets()
        for peer in peers.values():
            assert set(peer.get_available_instances()) == expected


def test_dual_resume_does_not_replay_instance_removed_while_queued(dual):
    pusher = EventPusher(ControllerConfig())
    p1 = _instance("p1", 1)
    pusher.update(p1, ObserverEvent.INSTANCE_RESUMED)
    pusher.update(p1, ObserverEvent.INSTANCE_REMOVED)
    _consume_once(pusher)
    assert dual.post.call_count == 2
    for post in dual.post.call_args_list:
        assert post.kwargs["data"] == {"event": EventType.SET, "instances": []}


@pytest.mark.parametrize(
    "config", [SimpleNamespace(), SimpleNamespace(dual_active_enabled=False)], ids=["legacy", "off"]
)
def test_single_resume_stays_incremental(dual, monkeypatch, config):
    monkeypatch.setattr(Api, "coordinator_config", config)
    assert not Api.is_dual_active()
    client._POD_REVISIONS.pop("b")
    pusher = EventPusher(ControllerConfig())
    p1 = _instance("p1", 1)
    pusher.update(p1, ObserverEvent.INSTANCE_RESUMED)
    _consume_once(pusher)
    dual.post.assert_called_once()
    assert dual.post.call_args.kwargs["data"]["event"] == EventType.RESUME


def test_k8s_pod_identity_excludes_terminating_pod():
    def pod(ip, deletion):
        meta = SimpleNamespace(name="pod", uid="id", deletion_timestamp=deletion)
        container = SimpleNamespace(name="coordinator", restart_count=3)
        status = SimpleNamespace(phase="Running", pod_ip=ip, container_statuses=[container])
        return SimpleNamespace(metadata=meta, status=status)

    k8s = MagicMock()
    k8s.v1.list_namespaced_pod.return_value.items = [pod("a", None), pod("b", "time")]
    revisions = {}
    assert K8sClient.list_pod_ips(k8s, "ns", pod_revisions=revisions) == ["a"]
    assert revisions == {"a": ("id", (("coordinator", 3),))}


@pytest.mark.parametrize("kind", ["instance", "role", "dp", "node"])
@patch.object(Api, "_get_pod_metrics")
def test_engine_view_uses_first_available_replica(query, dual, kind):
    sample = "vllm:num_requests_running 3\n"
    query.side_effect = [sample, None, sample, None, None]
    assert Api.get_metrics(kind, "p") == sample
    query.assert_called_once_with(kind, "p", "a")
    assert Api.get_metrics(kind, "p") == sample
    assert query.call_args_list[1:] == [call(kind, "p", "a"), call(kind, "p", "b")]
    assert Api.get_metrics(kind, "p") is None


@patch.object(Api, "_get_pod_metrics")
def test_split_local_and_shared_samples(query, dual):
    text = (
        "# TYPE motor:coordinator_requests_received_total counter\n"
        "motor:coordinator_requests_received_total 3\n"
        'motor:endpoint_state{stat="total_cnt"} 5\n'
        'motor:endpoint_state{stat="running"} 3\n'
        'vllm:num_requests_running 3\n'
    )
    query.side_effect = [text, text, None, text]
    result = Api.get_metrics("full", "p")
    assert query.call_args_list == [call("full", "p", "a"), call("motor", "p", "b")]
    assert result.count("# TYPE motor:coordinator_requests_received_total ") == 1
    assert result.count("motor:coordinator_requests_received_total{") == 2
    assert result.count("vllm:num_requests_running ") == 1
    assert result.count('stat="running"') == 1
    assert result.count('stat="total_cnt"') == 2
    assert 'motor:endpoint_state{coordinator_replica="b",stat="total_cnt"} 5' in result
    result = Api.get_metrics()
    assert query.call_args_list[-1] == call("full", None, "b")
    assert 'motor:coordinator_scrape_up{coordinator_replica="a"} 0' in result
    assert merge_pod_metrics({"a": None, "b": None}) is None
