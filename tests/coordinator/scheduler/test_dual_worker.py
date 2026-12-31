# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Worker load reconciliation, topology recovery and affinity-aware allocation."""

from unittest.mock import AsyncMock, Mock

import msgspec
import pytest

from motor.common.resources.endpoint import Endpoint, Workload, WorkloadAction
from motor.common.resources.instance import Instance, PDRole
from motor.config.coordinator import KvAffinityConfig
from motor.coordinator.api_client.conductor_api_client import ConductorApiClient, TENANT_ID, conductor_instance_id
from motor.coordinator.domain import UpdateWorkloadParams
from motor.coordinator.domain.scheduling import AllocatedWorkload, AllocationTicket
from motor.coordinator.models.request import RequestInfo
from motor.coordinator.scheduler.allocate_arbitration import ArbitrationContext, select_authoritative_allocate_candidate
from motor.coordinator.scheduler.policy.kv_cache_affinity import KvCacheAffinityPolicy
from motor.coordinator.scheduler.runtime.dual_scheduler_client import (
    DualAsyncSchedulerClient,
    DualSchedulerInstanceCache,
)
from motor.coordinator.scheduler.runtime.dual_worker import RemoteWorkloadView
from motor.coordinator.scheduler.runtime.scheduler_client import SchedulerClientConfig
from motor.coordinator.scheduler.runtime.scheduler_connection_manager import SchedulerConnectionManager
from motor.coordinator.scheduler.runtime.workload_shm.layout import DEFAULT_WORKLOAD_SHM_MAX_ENTRIES
from motor.coordinator.scheduler.runtime.workload_shm.native import STATUS_CHANGED, STATUS_OK
from motor.coordinator.scheduler.runtime.zmq_protocol import (
    CANDIDATE_POLICY_KV_CACHE_AFFINITY,
    SchedulerResponse,
    SchedulerResponseType,
)
from tests.coordinator.scheduler.dual_fixtures import (
    _config,
    _entry,
    _peer_snapshot,
    _peer_view,
    _prefill,
    _worker_frames,
)

PREFILL = PDRole.ROLE_P


@pytest.fixture
async def make_client():
    clients = []

    def create(config=None, **options):
        if config is None:
            client = DualAsyncSchedulerClient(SchedulerClientConfig(dual_active_enabled=True, **options))
        else:
            client = SchedulerConnectionManager.from_config(config)._client
        clients.append(client)
        return client

    yield create
    for client in clients:
        await client.disconnect()


def _topology_response(instances, view=None):
    data = {"instances": instances}
    if view is not None:
        data["remote_workload"] = view
    return SchedulerResponse(response_type=SchedulerResponseType.SUCCESS, request_id="snapshot", data=data)


def _shm_reader(client, name="local"):
    reader = Mock(shm_name=name)
    reader.read_and_patch_cache.return_value = (2, False)
    reader.native.epoch = "active"
    reader.entry_meta.return_value = {"slot_tag": 1, "slot": 0, "flags": 2}
    reader.native.cas_add.side_effect = lambda *args, **kwargs: (STATUS_OK, args[3] + args[4])
    client._workload_reader = reader
    return reader


def _request(tokens=(1, 2, 3, 4)):
    return RequestInfo(req_id="test", req_data={}, req_len=len(tokens), api="completions", token_ids=list(tokens))


def test_remote_view_swaps_by_version_and_applies_as_read_only_overlay():
    view = RemoteWorkloadView()
    payload = _peer_view(12)
    assert view.update(payload) is True
    assert view.update({**payload, "revision": 0}) is False

    cache = Mock()
    view.apply_to_cache(cache, PREFILL)
    cache.replace_remote_workload.assert_called_once_with(tuple(payload["entries"]), PREFILL)

    restarted_view = {**payload, "view_id": "mgmt-b", "revision": 0, "entries": []}
    assert view.update(restarted_view) is True
    assert not view.update({**payload, "revision": 99})
    assert view.update({**restarted_view, "kind": "delta", "revision": 1, "entries": payload["entries"]})


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {"view_id": ""},
        {"revision": True},
        {"kind": "unknown"},
        {"entries": None},
        {"entries": [None]},
        {"entries": [_entry(True, 2)]},
        {"entries": [_entry(1, 1, "")]},
        {"entries": [_entry(1, False)]},
        {"entries": [_entry(1, -1)]},
        {"entries": [_entry(1, 1)] * 2},
    ],
)
def test_invalid_view_does_not_advance_revision(invalid):
    view = RemoteWorkloadView()
    payload = _peer_view(7)
    with pytest.raises(ValueError, match="(?:remote|peer) workload"):
        view.update(None if invalid is None else {**payload, **invalid})
    assert view.update(payload)


async def _prepare_pool(client, *, heartbeat_stale=False):
    """Two prefill endpoints with local SHM loads 0 and 20 at version 2."""
    instances = [_prefill(), _prefill(2, "192.0.2.20")]
    await client._cache.replace_all(PREFILL, instances)

    def read(cache, role):
        cache.patch_workload_from_shm(1, 0, PREFILL, 0.0)
        cache.patch_workload_from_shm(2, 0, PREFILL, 20.0)
        return 2, heartbeat_stale

    _shm_reader(client).read_and_patch_cache.side_effect = read
    return instances


async def test_remote_overlay_adds_only_to_matching_physical_endpoint():
    instance = _prefill()
    endpoint = instance.get_all_endpoints()[0]
    cache = DualSchedulerInstanceCache()
    await cache.replace_all(PREFILL, [instance])
    cache.patch_workload_from_shm(1, 0, PREFILL, 5.0)
    view = RemoteWorkloadView()
    assert view.update(_peer_view(7))
    view.apply_to_cache(cache, PREFILL)
    assert endpoint.workload.active_tokens == instance.gathered_workload.active_tokens == 12.0
    instance_totals = {1: 5.0}
    cache.add_remote_instance_totals(instance_totals)
    assert instance_totals == {1: 12.0}
    view.apply_to_cache(cache, PREFILL)
    assert endpoint.workload.active_tokens == 12.0

    assert view.update({"view_id": "mgmt-a", "revision": 2, "entries": []})
    view.apply_to_cache(cache, PREFILL)
    assert endpoint.workload.active_tokens == 5.0

    stale = _peer_snapshot(1, tokens=99.0)["entries"]
    stale[0]["endpoint_identity"] = "192.0.2.99|8000||0"
    assert view.update({"view_id": "mgmt-a", "revision": 3, "entries": stale})
    view.apply_to_cache(cache, PREFILL)
    assert endpoint.workload.active_tokens == 5.0


@pytest.mark.parametrize("refresh", ["version", "heartbeat", "role_fetch"])
async def test_instance_refresh_preserves_effective_load_for_allocation(make_client, refresh):
    """Refreshing topology must not make a peer-busy endpoint appear idle."""
    client = make_client(scheduler_type="load_balance")
    instances = await _prepare_pool(client, heartbeat_stale=refresh == "heartbeat")
    wire_instances = [instance.model_dump(mode="json") for instance in instances]
    view = _peer_view(100)
    await client._on_remote_workload_change(view)
    client._transport.send_request = AsyncMock(return_value=_topology_response(wire_instances, view))
    client._last_instance_version = 1 if refresh == "version" else 2
    if refresh == "role_fetch":
        fetched = await client.get_available_instances(PREFILL)
        assert [fetched[i].get_all_endpoints()[0].workload.active_tokens for i in (1, 2)] == [100.0, 20.0]
    selected = await client.select_and_allocate(PREFILL, _request())
    client._transport.send_request.assert_awaited_once()
    assert selected[0].id == 2
    assert selected[2].ticket.shm_epoch == "active"
    client._workload_reader.native.cas_add.assert_called_once_with(2, 0, 1, 20.0, 4.0, slot=0)


async def test_full_sync_only_worker_skips_notifications(make_client):
    config = _config(dual=True, standby=False)
    dual = config.dual_active_config
    dual.enable_incremental_sync = False
    dual.cluster_id, dual.pod_ip, dual.pod_uid = "service-a", "10.0.0.1", "pod-a"
    client = make_client(config)
    await _prepare_pool(client)
    assert await client.select_and_allocate(PREFILL, _request())
    assert client._workload_notifier is None


def test_periodic_full_clears_worker_after_missed_notification():
    worker = RemoteWorkloadView()
    initial = _peer_view(12)
    assert worker.update(initial)
    assert worker.update({**initial, "revision": 2, "entries": []})
    cache = Mock()
    worker.apply_to_cache(cache, None)
    cache.replace_remote_workload.assert_called_once_with((), None)


@pytest.mark.parametrize("threshold,expected", [(24, 2), (20, 1)])
async def test_stagger_respects_priority_gate_on_first_attempt_and_retry(make_client, threshold, expected):
    # Loads 25/20 are within the stagger band. Prefer 1 only when both reach the soft limit.
    client = make_client(scheduler_type="load_balance", priority_load_threshold=threshold)
    await _prepare_pool(client)
    await client._on_remote_workload_change(_peer_view(25))
    cas = client._workload_reader.native.cas_add
    cas.side_effect = [(STATUS_CHANGED, 0.0), (STATUS_OK, 24.0)]
    selected = await client.select_and_allocate(PREFILL, _request())
    assert selected[0].id == expected
    assert [call.args[0] for call in cas.call_args_list] == [expected, expected]


@pytest.mark.parametrize(
    "dual,standby,stagger,expected",
    [
        (False, False, True, 1),
        (False, True, True, 1),
        (True, True, True, 1),
        (True, False, False, 2),
        (True, False, True, 1),
    ],
)
async def test_stagger_switch_controls_selection_independently_of_peer_load(
    make_client, dual, standby, stagger, expected, monkeypatch
):
    """Local loads 0/20 become 25/20 with the peer. Only staggering may prefer the first half."""
    config = _config(dual, standby, stagger)
    active = dual and not standby
    if not active or not stagger:
        monkeypatch.setattr(
            "motor.coordinator.scheduler.allocate_arbitration.ArbitrationContext.select_staggered",
            lambda *args: pytest.fail("staggering disabled"),
        )
    client = make_client(config)
    await _prepare_pool(client)
    if active:
        apply = Mock(wraps=client._remote_workload.apply_to_cache)
        monkeypatch.setattr(client._remote_workload, "apply_to_cache", apply)
        await client._on_remote_workload_change(_peer_view(25))
        apply.assert_called_once_with(client._cache, None)
        client._workload_notifier = Mock()
    reader = client._workload_reader
    selected = await client.select_and_allocate(PREFILL, _request())
    assert selected[0].id == expected
    reader.read_and_patch_cache.assert_called_once()
    reader.native.cas_add.assert_called_once_with(expected, 0, 1, 0.0 if expected == 1 else 20.0, 4.0, slot=0)
    if active:
        apply.assert_called_once()
        client._workload_notifier.notify.assert_called_once_with("local")


async def test_add_restores_local_and_remote_load_before_next_request(make_client):
    client = make_client()
    instances = await _prepare_pool(client)
    client._last_instance_version = 1
    view = _peer_view(7)
    view["entries"][0].update(instance_id=2, endpoint_identity="192.0.2.20|8000||0")
    delta = {"event": "add", "instances": [instances[1].model_dump(mode="json")]}
    await client._on_remote_workload_change(view)
    assert await client._try_apply_instance_delta(2, delta)
    instance = client._cache.get_instances(PREFILL)[1]
    assert instance.get_all_endpoints()[0].workload.active_tokens == instance.gathered_workload.active_tokens == 27
    assert client._cache.local_active_tokens(PREFILL, 2, 0) == 20


async def test_dual_cache_delta_replaces_endpoint_without_inheriting_previous_load():
    cache = DualSchedulerInstanceCache()
    await cache.replace_all(PREFILL, [_prefill()])
    cache.patch_workload_from_shm(1, 0, PREFILL, 5)
    entries = tuple(_peer_snapshot(1)["entries"])
    cache.replace_remote_workload(entries, PREFILL)
    replacement = _prefill(ip="192.0.2.11")
    new_endpoint = replacement.get_all_endpoints()[0]
    assert await cache.apply_add([replacement])
    cache.patch_workload_from_shm(1, 0, PREFILL, 2)
    cache.replace_remote_workload(entries, PREFILL)
    assert new_endpoint.workload.active_tokens == replacement.gathered_workload.active_tokens == 2
    await cache.apply_remove([replacement])
    cache.patch_workload_from_shm(1, 0, PREFILL, 9)
    with pytest.raises(RuntimeError, match="local workload is unavailable"):
        cache.local_active_tokens(PREFILL, 1, 0)


@pytest.mark.parametrize(
    "status,delta,epoch,notify",
    [
        (STATUS_OK, 4, "active", True),
        (STATUS_OK, 0, "active", False),
        (STATUS_CHANGED, 4, "active", False),
        (STATUS_OK, 4, "retired", False),
    ],
)
async def test_dual_release_notifies_only_after_successful_nonzero_release(make_client, status, delta, epoch, notify):
    client = make_client()
    reader = _shm_reader(client)
    reader.native.cas_sub_floor0.return_value = (status, 0.0)
    ticket = AllocationTicket(epoch, 1, 0, 1, 0, delta)
    client._workload_notifier = Mock()
    params = UpdateWorkloadParams(
        instance_id=1,
        endpoint_id=0,
        role=PREFILL,
        req_id="release",
        workload_action=WorkloadAction.RELEASE_TOKENS,
        workload_change=AllocatedWorkload(active_tokens=delta, ticket=ticket),
    )
    assert await client.update_workload(params) is (status == STATUS_OK)
    if epoch == "retired":
        reader.native.cas_sub_floor0.assert_not_called()
    else:
        reader.native.cas_sub_floor0.assert_called_once_with(1, 0, 1, delta, slot=0)
    if notify:
        client._workload_notifier.notify.assert_called_once_with("local")
    else:
        client._workload_notifier.notify.assert_not_called()


@pytest.mark.parametrize("dual,standby", [(False, False), (False, True), (True, True), (True, False)])
async def test_instance_fetch_only_syncs_peer_and_reloads_shm_in_dual_mode(make_client, dual, standby):
    config = _config(dual, standby)
    client = make_client(config)
    view = {"view_id": "mgmt", "revision": 0, "entries": []} if dual and not standby else None
    response = _topology_response([], view)
    reader = Mock()
    client._workload_reader = reader
    client._transport.send_request = AsyncMock(return_value=response)
    await client.get_available_instances(PREFILL)
    if view is not None:
        reader.read_and_patch_cache.assert_called_once_with(client._cache, role=PREFILL)
        assert not client._remote_workload.update(view)
    else:
        assert client._push_subscriber._on_remote_workload_change is None
        reader.read_and_patch_cache.assert_not_called()


async def test_worker_delta_preserves_other_endpoint_and_repairs_gap_and_reconnect(make_client):
    client = make_client(_config(True, False))
    instances = [_prefill(1), _prefill(2)]
    await client._cache.replace_all(PREFILL, instances)
    for i in (1, 2):
        client._cache.patch_workload_from_shm(i, 0, PREFILL, 2)

    initial, delta, _, after_gap, full, _, empty = [message for _, message in _worker_frames()]
    # Drop revision 3 and the clearing delta. Each gap must wait for a full snapshot.
    frames = [(initial, [12, 22]), (delta, [2, 22]), (after_gap, [2, 22]), (full, [7, 32]), (empty, [2, 2])]
    for frame, expected in frames:
        await client._on_remote_workload_change(msgspec.msgpack.decode(msgspec.msgpack.encode(frame)))
        assert [i.gathered_workload.active_tokens for i in instances] == expected

    worker = RemoteWorkloadView()
    assert not worker.update(delta)
    assert worker.update(full)
    assert not worker.update({**delta, "revision": 5, "view_id": "restart"})
    assert worker.update({"view_id": "restart", "revision": 0, "entries": []})


def test_peer_and_worker_accept_local_capacity_and_reject_overflow():
    cap = DEFAULT_WORKLOAD_SHM_MAX_ENTRIES
    view = {"view_id": "a", "revision": 1, "entries": [_entry(i, 1) for i in range(cap)]}
    worker = RemoteWorkloadView()
    assert worker.update(view)
    extra = [_entry(cap, 5)]
    with pytest.raises(ValueError, match="book limit"):
        worker.update({**view, "revision": 2, "kind": "delta", "entries": extra})
    assert worker.update({**view, "revision": 2, "kind": "delta", "entries": [_entry(0, 0), *extra]})
    with pytest.raises(ValueError, match="entry limit"):
        worker.update({**view, "revision": 3, "entries": [*view["entries"], *extra]})


def _snapshot(instances):
    return _topology_response(instances, {"view_id": "a", "revision": 1, "entries": []})


@pytest.mark.parametrize(
    "source,prior,failure",
    [
        ("notify", 1, None),
        ("notify", None, None),
        ("notify_twice", 1, None),
        ("shm", 1, SchedulerResponse(response_type=SchedulerResponseType.ERROR, request_id="error", error="busy")),
        ("heartbeat", 1, _snapshot([_prefill(2).model_dump(mode="json"), {}])),
    ],
)
async def test_dual_retries_failed_topology_on_shm_read_or_same_version_notify(make_client, source, prior, failure):
    client = make_client(_config(True, False))
    await client._cache.replace_all(PREFILL, [_prefill()])
    client._last_instance_version = prior
    client._notify_instance_refreshed = AsyncMock()
    retry_notify = source == "notify_twice"
    if retry_notify:
        client._cb_blocked_instances = {1}
        failure = _snapshot([])
        assert isinstance(failure.data, dict)
        failure.data.pop("instances")
    else:
        client._workload_reader = Mock()
        client._workload_reader.read_and_patch_cache.return_value = (2, source == "heartbeat")
    replacement = _snapshot([] if retry_notify else [_prefill(2).model_dump(mode="json")])
    client._transport.send_request = AsyncMock(side_effect=[failure, replacement])
    if source == "notify" or retry_notify:
        await client._on_instance_change_notify(2)
    else:
        await client._refresh_cache_from_workload_reader()
    assert client._last_instance_version == prior
    assert [i.id for i in client._cache.get_instances(PREFILL)] == [1]
    client._notify_instance_refreshed.assert_not_awaited()

    if retry_notify:
        assert client._cb_blocked_instances == {1}
    else:
        client._workload_reader.read_and_patch_cache.return_value = (2, False)
        await client._refresh_cache_from_workload_reader()
    await client._on_instance_change_notify(2)
    assert client._transport.send_request.await_count == 2
    assert client._last_instance_version == 2
    assert [i.id for i in client._cache.get_instances(PREFILL)] == ([] if retry_notify else [2])
    assert not client._cb_blocked_instances
    client._notify_instance_refreshed.assert_awaited_once()


async def test_single_worker_still_bootstraps_shm_version_without_an_extra_get(make_client):
    client = make_client(_config(False, False))
    client._workload_reader = Mock()
    client._workload_reader.read_and_patch_cache.return_value = (2, False)
    client._transport.send_request = AsyncMock(return_value=None)
    await client._refresh_cache_from_workload_reader()
    assert client._last_instance_version == 2
    client._transport.send_request.assert_not_awaited()
    assert await client.get_available_instances(None) == {}


def _pool(loads, role=PREFILL):
    instances = {}
    for iid, load in enumerate(loads, 1):
        ep = Endpoint(id=0, ip=f"192.0.2.{iid}", business_port="8000", workload=Workload(active_tokens=load))
        instances[iid] = Instance(
            id=iid, job_name=f"job-{iid}", model_name="model", role=role, endpoints={"pod": {0: ep}}
        )
    return instances


def _context(pool, prefer_high=True, blocked=()):
    return ArbitrationContext(
        get_available_instances=Mock(return_value=pool),
        is_instance_circuit_open=blocked.__contains__,
        endpoint_instance_score_weight=0.0,
        stagger_preference=prefer_high,
        stagger_score_tolerance=8.0,
    )


def _select(ctx, hits, *, unified=False, excluded=()):
    pairs = [(iid, 0) for iid in range(1, len(hits) + 1)]
    return select_authoritative_allocate_candidate(
        ctx,
        pairs[0],
        pairs,
        PREFILL,
        CANDIDATE_POLICY_KV_CACHE_AFFINITY,
        affinity_candidates=[(iid, 0, 128 - hits[iid - 1]) for iid, _ in pairs] if unified else None,
        matched_tokens_map=dict(zip(pairs, hits)),
        excluded=set(excluded),
    )


@pytest.mark.parametrize("prefer_high", [False, True])
@pytest.mark.parametrize("load,expected", [(64, 1), (72, 1), (73, 2)])
def test_unified_preserves_affinity_in_combined_score_window(prefer_high, load, expected):
    ctx = _context(_pool([load, 0]), prefer_high)
    selected = _select(ctx, [96, 32], unified=True)
    assert selected[0].id == expected
    assert selected[2] == (load + 32 if expected == 1 else 96)
    ctx.get_available_instances.assert_called_once_with(PREFILL)


def test_unified_band_is_never_expanded_after_affinity_filtering():
    # Combined scores 96, 104, 105. The last endpoint is ineligible even though
    # its cost is identical to the protected endpoint and its load is just one higher.
    ctx = _context(_pool([0, 72, 73]))
    assert _select(ctx, [32, 96, 96], unified=True)[0].id == 2


@pytest.mark.parametrize("unified", [False, True])
@pytest.mark.parametrize("prefer_high,expected", [(False, 1), (True, 3)])
def test_same_hit_tier_still_staggers(unified, prefer_high, expected):
    ctx = _context(_pool([2, 1, 3]), prefer_high)
    assert _select(ctx, [64, 63, 64], unified=unified)[0].id == expected
    ctx.get_available_instances.assert_called_once_with(PREFILL)


@pytest.mark.parametrize("unified", [False, True])
def test_top_hit_unavailable_falls_through_to_next_valid_tier(unified):
    ctx = _context(_pool([0, 0, 4, 0]), blocked=(1,))
    result = _select(ctx, [128, 96, 64, 32], unified=unified, excluded={(2, 0)})
    assert result[0].id == 3


def test_no_peer_retains_original_single_selection():
    ctx = _context(_pool([70, 0]), prefer_high=None)
    assert _select(ctx, [96, 32], unified=True)[0].id == 2
    assert _select(ctx, [96, 32])[0].id == 2


@pytest.mark.parametrize("role", [PREFILL, PDRole.ROLE_U])
@pytest.mark.parametrize("mode", ["load_gated", "unified"])
@pytest.mark.parametrize("hits,expected", [((64, 0), 1), ((64, 64), 2)])
async def test_worker_affinity_through_cas(make_client, monkeypatch, role, mode, hits, expected):
    """Keep the real ranking, metadata, role gate and arbitration. Stub conductor and SHM."""
    client = make_client(
        enable_incremental_sync=False,
        prefill_scheduler_type=CANDIDATE_POLICY_KV_CACHE_AFFINITY,
        kv_affinity=KvAffinityConfig(mode=mode),
    )
    pool = _pool([0, 0], role)
    await client._cache.replace_all(role, list(pool.values()))
    client._remote_workload.reverse_preference = True
    assert client._arbitration_context(PDRole.ROLE_E).stagger_preference is None
    tenant = {conductor_instance_id(inst): {"DP": {"0": hits[iid - 1]}} for iid, inst in pool.items()}
    query = Mock(return_value={TENANT_ID: tenant})
    monkeypatch.setattr(ConductorApiClient, "query_conductor", query)
    monkeypatch.setattr(KvCacheAffinityPolicy, "_conductor_block_size", staticmethod(lambda: 32))
    reader = _shm_reader(client, "test")
    selected = await client.select_and_allocate(role, _request(range(128)))
    query.assert_called_once()
    assert selected[0].id == expected
    reader.native.cas_add.assert_called_once()
    assert reader.native.cas_add.call_args.args[:2] == (expected, 0)
