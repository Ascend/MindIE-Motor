# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Real API v3 plugin execution and partial-capability scheduler integration."""

import os
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from motor.common.resources.endpoint import Endpoint, Workload
from motor.common.resources.instance import Instance, PDRole
from motor.config.coordinator import PolicyPluginConfig
from motor.coordinator.models.request import RequestInfo
from motor.coordinator.scheduler.policy.api import (
    AffinityContext,
    CandidateId,
    CandidateSnapshot,
    PlacementDecision,
    RankedCandidate,
    RequestContext,
    SchedulingDecision,
    SelectionInput,
)
from motor.coordinator.scheduler.policy.plugin_runner import PolicyRunner
from motor.coordinator.scheduler.runtime.scheduler_client import AsyncSchedulerClient, SchedulerClientConfig
from motor.coordinator.scheduler.runtime.session_affinity import SessionAffinityTable
from motor.coordinator.scheduler.runtime.workload_shm.layout import FLAG_BLOCKED, FLAG_VALID
from motor.coordinator.scheduler.runtime.workload_shm.native import STATUS_OK
from tests.coordinator.scheduler.dual_fixtures import _peer_view


@pytest.fixture
def v3_plugin_distribution(tmp_path, monkeypatch):
    (tmp_path / "customer_v3_policy.py").write_text(
        '''
from motor.coordinator.scheduler.policy.api import (
    MigrationDecision,
    PlacementDecision,
    RankedCandidate,
    SchedulingDecision,
    SchedulingPolicy,
)

class Policy(SchedulingPolicy):
    def decide(self, selection):
        mode = self.options.get("mode", "placement")
        if mode == "error":
            raise RuntimeError("v3 customer failure")
        if mode == "none":
            return None
        if mode == "ranked":
            return SchedulingDecision(
                ranked=(RankedCandidate(selection.candidates[-1].id, -1.0),)
            )
        if mode == "migrate":
            return SchedulingDecision(
                migration=MigrationDecision(
                    instance_id=2,
                    migration_cost=100.0,
                    migration_benefit=500.0,
                )
            )
        if mode == "invalid_migration":
            return SchedulingDecision(
                migration=MigrationDecision(
                    instance_id=2,
                    migration_cost=50.0,
                    migration_benefit=500.0,
                )
            )
        if mode == "placement":
            return SchedulingDecision(
                placement=PlacementDecision(instance_id=2),
            )
        if mode == "stale_placement":
            return SchedulingDecision(
                placement=PlacementDecision(instance_id=2, endpoint_id=1),
            )
        if mode == "least_eligible":
            return SchedulingDecision(
                placement=PlacementDecision(
                    instance_id=min(selection.affinity.placement_eligible_instance_ids),
                ),
            )
        if mode == "hard_pin_hit":
            own = selection.affinity.own_pin
            if selection.affinity.hard_pin and own is not None:
                return SchedulingDecision(placement=PlacementDecision(instance_id=2))
            raise RuntimeError("hard pin context missing")
        if mode == "invalid_placement":
            return SchedulingDecision(placement=PlacementDecision(instance_id=99))
        return None
''',
        encoding="utf-8",
    )
    metadata = tmp_path / "customer_v3_policy-0.1.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: customer-v3-policy\nVersion: 0.1\n", encoding="utf-8")
    (metadata / "entry_points.txt").write_text(
        "[mindie_motor.scheduling_policies]\ncustomer.v3 = customer_v3_policy:Policy\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    return PolicyPluginConfig(role=["prefill"], name="customer.v3", timeout_ms=100, startup_timeout_ms=3000)


def _affinity_context(route=True, migration_allowed=False):
    return AffinityContext(
        session_id="s-1",
        parent_session_id=None,
        epoch=None,
        own_pin=None,
        parent_pin=None,
        eligible_instance_ids=(1, 2),
        placement_eligible_instance_ids=(1, 2),
        pin_counts=(),
        instance_active_tokens=(),
        request_active_tokens=10.0,
        route_enabled=route,
        migration_allowed=migration_allowed,
    )


def _selection():
    return SelectionInput(
        request=RequestContext("req", "prefill", "model", 10, 20, session_id="s-1"),
        candidates=(
            CandidateSnapshot(CandidateId(1, 0), 2.0, 2.0, "node1", "vllm"),
            CandidateSnapshot(CandidateId(2, 0), 9.0, 9.0, "node2", "vllm"),
        ),
        excluded=frozenset(),
        attempt=0,
        affinity=_affinity_context(),
    )


@pytest.mark.asyncio
async def test_real_v3_entry_point_decodes_affinity_and_returns_decision(v3_plugin_distribution):
    runner = PolicyRunner(v3_plugin_distribution)
    try:
        await runner.start()
        assert runner.api_version == 3
        decision = await runner.decide(_selection())
        assert decision.placement == PlacementDecision(instance_id=2)
        assert decision.migration is None
        assert decision.ranked is None
        assert not hasattr(decision, "pin")
        assert 'motor_policy_loads_total{policy="customer.v3",role="prefill"} 1' in runner.metrics_text()
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_v3_rank_wrapper_returns_only_ranked_capability(v3_plugin_distribution):
    runner = PolicyRunner(v3_plugin_distribution)
    try:
        await runner.start()
        ranked = await runner.rank(_selection())
        assert ranked is None
        assert runner._counts["calls"] == 1
    finally:
        await runner.close()


@pytest.mark.parametrize(
    "response",
    [
        {
            "decision": {
                "pin": {
                    "outcome": "bogus",
                    "instance_id": None,
                    "endpoint_id": None,
                    "drop_own": False,
                    "migration_cost": 0.0,
                    "migration_benefit": 0.0,
                    "expected_own": None,
                }
            }
        },
        {"decision": {"placement": {"instance_id": None, "endpoint_id": None}}},
        {
            "decision": {
                "migration": {
                    "instance_id": 2,
                    "migration_cost": 100.0,
                    "migration_benefit": -1.0,
                }
            }
        },
        {"decision": {"ranked": [{"id": {"instance_id": 99, "endpoint_id": 0}, "score": 0.0}]}},
        {"decision": {"placement": None, "migration": None, "ranked": None, "extra": 1}},
    ],
)
def test_v3_invalid_decision_is_rejected(response):
    with pytest.raises(ValueError):
        PolicyRunner._validate_decision(response, _selection())


def test_worker_decodes_affinity_context_from_json():
    from motor.coordinator.scheduler.policy.plugin_worker import decode_selection

    payload = asdict(_selection())
    payload["excluded"] = []
    decoded = decode_selection(payload)
    assert decoded.affinity == _selection().affinity
    assert decoded.candidates == _selection().candidates


def _make_instance(instance_id: int, endpoint_ids: tuple[int, ...] = (0,)) -> Instance:
    return Instance(
        id=instance_id,
        job_name=f"job-{instance_id}",
        model_name="model",
        role="prefill",
        engine_type="vllm",
        endpoints={
            "pod": {
                endpoint_id: Endpoint(
                    id=endpoint_id,
                    ip="127.0.0.1",
                    business_port="8080",
                    workload=Workload(active_tokens=float(instance_id * 10)),
                )
                for endpoint_id in endpoint_ids
            }
        },
    )


async def _client_with_v3_plugin(spec, mode, *, rebalance=None, dual: bool = False):
    plugin = PolicyPluginConfig(
        role=["prefill"],
        name=spec.name,
        options={"mode": mode},
        timeout_ms=100,
        startup_timeout_ms=3000,
    )
    client = AsyncSchedulerClient(
        SchedulerClientConfig(
            policy_plugin=[plugin],
            session_affinity_rebalance=rebalance,
            dual_active_enabled=dual,
            enable_incremental_sync=False,
        )
    )
    instances = [_make_instance(1), _make_instance(2)]
    await client._cache.replace_all(PDRole.ROLE_P, instances)
    client._session_affinity = SessionAffinityTable()
    client._refresh_cache_from_workload_reader = AsyncMock()
    client.get_available_instances = AsyncMock(return_value={item.id: item for item in instances})
    client._snapshot_dp_stats = Mock(return_value=[(1, 0, 10.0), (2, 0, 20.0)])
    native = Mock()
    native.cas_add.side_effect = lambda *args, **kwargs: (STATUS_OK, args[3] + args[4])
    client._workload_reader = Mock(native=native)
    client._workload_reader.entry_meta.return_value = {"slot_tag": 1, "slot": 0, "flags": 2}
    request = RequestInfo(
        req_id="test-v3",
        req_data={"model": "model"},
        req_len=10,
        api="v1/chat/completions",
        token_ids=list(range(10)),
    )
    request.agent_hint_info.session_id = "s-v3"
    await client._policy_runners["prefill"].start()
    return client, native, request


@pytest.mark.asyncio
async def test_v3_plugin_placement_commits_pin_and_allocates_selected_instance(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "placement")
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 2
        assert native.cas_add.call_args.args[:2] == (2, 0)
        assert client._policy_runners["prefill"]._counts["calls"] == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_partial_ranked_override_preserves_motor_affinity(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "ranked")
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 2
        assert native.cas_add.call_args.args[:2] == (2, 0)
        assert client._policy_runners["prefill"]._counts["calls"] == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_plugin_failure_falls_back_to_motor_builtin(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "error")
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert native.cas_add.call_count == 1
        assert client._policy_runners["prefill"]._counts["errors"] == 1
        assert client._policy_runners["prefill"]._counts["fallbacks"] >= 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_stale_placement_uses_revision_after_own_pin_drop(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "stale_placement")
    instance = _make_instance(2, endpoint_ids=(0, 1))
    await client._cache.replace_all(PDRole.ROLE_P, [instance])
    client.get_available_instances = AsyncMock(return_value={2: instance})
    client._session_affinity.record("s-v3", 1, "prefill", endpoint_id=7)
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 1)
        assert client._session_affinity.peek("s-v3", "prefill").endpoint_id == 1
        assert native.cas_add.call_args.args[:2] == (2, 1)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_stale_placement_falls_back_when_pin_changes_after_drop(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "stale_placement")
    instance = _make_instance(2, endpoint_ids=(0, 1))
    await client._cache.replace_all(PDRole.ROLE_P, [instance])
    client.get_available_instances = AsyncMock(return_value={2: instance})
    client._session_affinity.record("s-v3", 1, "prefill", endpoint_id=7)
    runtime = client._get_affinity_runtime()
    original_place = runtime.place

    def place_after_concurrent_pin(*args, **kwargs):
        client._session_affinity.record("other", 2, "prefill")
        return original_place(*args, **kwargs)

    runtime.place = place_after_concurrent_pin
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 0)
        assert client._session_affinity.peek("s-v3", "prefill").endpoint_id == 0
        assert native.cas_add.call_args.args[:2] == (2, 0)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_manage_request_exposes_hard_pin_and_keeps_gated_pin(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "hard_pin_hit")
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._session_affinity.record("s-v3", 1, "prefill", endpoint_id=0)
    request.agent_hint_info.session_control = SimpleNamespace(type="pause")
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (1, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 1
        assert native.cas_add.call_args.args[:2] == (1, 0)
        assert client._policy_runners["prefill"]._counts["fallbacks"] == 0
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_migration_decision_without_policy_guard_is_rejected(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "migrate")
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._session_affinity.record("s-v3", 1, "prefill", endpoint_id=0)
    runtime = client._get_affinity_runtime()
    runtime._migration_guard.enabled_for = Mock(return_value=True)
    runtime._builtin_rebalance_policy = None
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (1, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 1
        assert native.cas_add.call_args.args[:2] == (1, 0)
        assert client._policy_runners["prefill"]._counts["fallbacks"] == 0
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_migration_decision_uses_configured_motor_guard(v3_plugin_distribution, tmp_path):
    client, native, request = await _client_with_v3_plugin(
        v3_plugin_distribution,
        "migrate",
        rebalance={
            "enabled": True,
            "roles": ["prefill"],
            "budget": 1000.0,
            "budget_window_s": 60.0,
            "cooldown_s": 0.0,
            "state_dir": str(tmp_path),
        },
    )
    client._instance_active_tokens = Mock(return_value={1: 1000.0, 2: 100.0})
    client._session_affinity.record("s-v3", 1, "prefill", endpoint_id=0)
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 2
        assert native.cas_add.call_args.args[:2] == (2, 0)
        assert 'motor_session_affinity_rebalance_total{role="prefill",result="migrate"} 1' in (
            client.policy_metrics_text()
        )
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("dual", [False, True])
async def test_v3_ranked_override_is_used_with_balanced_placement(v3_plugin_distribution, monkeypatch, dual: bool):
    monkeypatch.setenv("MOTOR_SESSION_AFFINITY_PLACEMENT", "balanced")
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "ranked", dual=dual)
    try:
        if dual:
            view = _peer_view(7)
            view["entries"][0].update(instance_id=2, endpoint_identity="127.0.0.1|8080||0")
            await client._on_remote_workload_change(view)
        runner = client._policy_runners["prefill"]
        monkeypatch.setattr(runner, "decide", AsyncMock(wraps=runner.decide))
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 2
        candidate = runner.decide.await_args.args[0].candidates[-1]
        assert candidate.active_tokens == candidate.instance_active_tokens == (27.0 if dual else 20.0)
        assert native.cas_add.call_args.args[:2] == (2, 0)
        assert native.cas_add.call_args.args[3] == 20.0  # Only local tokens participate in CAS.
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_context_eligible_excludes_blocked_candidates(v3_plugin_distribution):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "least_eligible")
    client._workload_reader.entry_meta.side_effect = lambda instance_id, endpoint_id: {
        "slot_tag": 1,
        "slot": 0,
        "flags": FLAG_BLOCKED if instance_id == 1 else FLAG_VALID,
    }
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert (result[0].id, result[1].id) == (2, 0)
        assert client._session_affinity.peek("s-v3", "prefill").instance_id == 2
        assert native.cas_add.call_args.args[:2] == (2, 0)
        assert client._policy_runners["prefill"]._counts["fallbacks"] == 0
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_no_candidates_skips_plugin_and_records_fallback(v3_plugin_distribution, monkeypatch):
    monkeypatch.setenv("MOTOR_SESSION_AFFINITY_PLACEMENT", "balanced")
    client, _native, request = await _client_with_v3_plugin(v3_plugin_distribution, "least_eligible")
    client._workload_reader.entry_meta.side_effect = lambda _instance_id, _endpoint_id: {
        "slot_tag": 1,
        "slot": 0,
        "flags": FLAG_BLOCKED,
    }
    try:
        await client.select_and_allocate(PDRole.ROLE_P, request)
        runner = client._policy_runners["prefill"]
        assert runner._counts["calls"] == 0
        assert runner._fallback_reasons["no_eligible_candidates"] == 1
        assert client._session_affinity.peek("s-v3", "prefill") is None
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v3_semantic_placement_rejection_records_fallback(v3_plugin_distribution):
    client, _native, request = await _client_with_v3_plugin(v3_plugin_distribution, "invalid_placement")
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        runner = client._policy_runners["prefill"]
        assert runner._counts["fallbacks"] == 1
        assert runner._fallback_reasons["invalid_output"] == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("reattach", [False, True])
async def test_v3_membership_change_while_deciding_drops_ranked_choice(v3_plugin_distribution, reattach):
    client, native, request = await _client_with_v3_plugin(v3_plugin_distribution, "ranked")

    async def decide_and_replace_slot(_selection):
        if reattach:
            client._workload_reader.native = Mock()
            client._workload_reader.native.cas_add.side_effect = native.cas_add.side_effect
        else:
            client._workload_reader.entry_meta.return_value = {"slot_tag": 2, "slot": 0, "flags": 2}
        return SchedulingDecision(ranked=(RankedCandidate(CandidateId(2, 0), 0.0),))

    client._policy_runners["prefill"].decide = AsyncMock(side_effect=decide_and_replace_slot)
    try:
        result = await client.select_and_allocate(PDRole.ROLE_P, request)
        assert result is not None
        assert result[0].id == 1
        if reattach:
            native.cas_add.assert_not_called()
        assert client._workload_reader.native.cas_add.call_args.args[2] == (1 if reattach else 2)
        runner = client._policy_runners["prefill"]
        assert runner._counts["fallbacks"] == 1
        assert runner._fallback_reasons["membership_changed"] == 1
    finally:
        await client.disconnect()
