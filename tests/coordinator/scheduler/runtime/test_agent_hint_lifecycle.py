# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Unit tests for the Agent Hint KVC lifecycle controller (L0/L1)."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from motor.config.coordinator import KvcLifecycleConfig
from motor.coordinator.scheduler.runtime.agent_hint_lifecycle import (
    AgentHintLifecycleManager,
    CentralAgentLifecycle,
    build_manage_request_body,
    summarize_edit_results,
)


def test_build_manage_request_body_session_edit_has_no_block_coords():
    body = build_manage_request_body("s-1", "evict", model="m")

    assert body["model"] == "m"
    assert body["messages"]
    hint = body["agent_hint"]
    assert hint["session_id"] == "s-1"
    assert hint["context_management"] == {
        "manage_request": True,
        "edits": [{"type": "evict", "target": "session"}],
    }


def test_build_manage_request_body_messages_requires_block_coords():
    with pytest.raises(ValueError):
        build_manage_request_body("s-1", "evict", model="m", target="messages")

    body = build_manage_request_body("s-1", "evict", model="m", target="messages", block_start=0, block_end=6)
    assert body["agent_hint"]["context_management"]["edits"][0]["block_end"] == 6


@pytest.mark.asyncio
async def test_finalize_is_idempotent_and_sends_one_evict():
    sender = AsyncMock(return_value=[{"op_status": True, "actual_op_block_num": 3}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status("s-1", "finalize")
        await manager.on_status("s-1", "finalize")

        sender.assert_awaited_once_with("s-1", "evict")
        assert manager.stats()["evict_total"] == 1
        assert manager.stats()["edit_success"] == 1
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_non_finalize_status_only_records_state():
    sender = AsyncMock(return_value=[])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status("s-1", "pause")

        sender.assert_not_awaited()
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_sender_failure_is_counted_and_never_raised():
    sender = AsyncMock(side_effect=RuntimeError("boom"))
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status("s-1", "finalize")

        assert manager.stats()["send_fail"] == 1
        assert manager.stats()["evict_total"] == 0
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_missing_sender_degrades_to_warning():
    manager = AgentHintLifecycleManager(sender=None)
    try:
        await manager.on_status("s-1", "finalize")

        assert manager.stats()["evict_total"] == 0
    finally:
        await manager.aclose()


def test_summarize_edit_results_counts_status_and_ignores_garbage():
    assert summarize_edit_results([{"op_status": True}, {"op_status": False}, "ignored", {}]) == (1, 1)
    assert summarize_edit_results(None) == (0, 0)


@pytest.mark.asyncio
async def test_scheduler_client_manage_request_without_pin_degrades():
    """No affinity pin -> no engine call and no exception (WARN-only degradation)."""
    from motor.coordinator.scheduler.runtime.scheduler_client import AsyncSchedulerClient

    client = AsyncSchedulerClient.__new__(AsyncSchedulerClient)
    client._kvc_lifecycle = SimpleNamespace(enabled=True, manage_timeout_s=1)
    client._session_affinity = None

    assert await client.send_session_manage_request("s-1", "evict") == []


@pytest.mark.asyncio
async def test_scheduler_client_manage_request_disabled_returns_empty():
    from motor.coordinator.scheduler.runtime.scheduler_client import AsyncSchedulerClient

    client = AsyncSchedulerClient.__new__(AsyncSchedulerClient)
    client._kvc_lifecycle = SimpleNamespace(enabled=False, manage_timeout_s=1)

    assert await client.send_session_manage_request("s-1", "evict") == []


@pytest.mark.asyncio
async def test_missing_epoch_is_not_stale_and_reuses_session_epoch():
    """An epoch-less resume still acts on a session that already advanced."""
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status(
            "s-1",
            "pause",
            epoch=5,
            dispatch_action=False,
            inband_edits=("offload",),
        )
        sender.assert_not_awaited()

        await manager.on_status("s-1", "resume", epoch=None)

        sender.assert_awaited_once_with("s-1", "prefetch")
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_resume_after_inband_offload_prefetches():
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status(
            "s-1",
            "pause",
            dispatch_action=False,
            inband_edits=("offload",),
        )
        sender.assert_not_awaited()

        await manager.on_status("s-1", "resume")

        sender.assert_awaited_once_with("s-1", "prefetch")
        assert manager.stats()["offload_total"] == 1
        assert manager.stats()["prefetch_total"] == 1
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_running_after_inband_offload_does_not_prefetch_without_resume():
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status(
            "s-1",
            "pause",
            dispatch_action=False,
            inband_edits=("offload",),
        )
        await manager.on_status("s-1", "running")

        sender.assert_not_awaited()
        assert manager._sessions["s-1"].offloaded is True
        assert manager.stats()["prefetch_total"] == 0
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_finalize_then_new_epoch_running_revives_ledger():
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status("s-1", "finalize", epoch=0)
        await manager.on_status("s-1", "running", epoch=1)
        await manager.on_status(
            "s-1",
            "pause",
            epoch=1,
            dispatch_action=False,
            inband_edits=("offload",),
        )

        sender.assert_awaited_once_with("s-1", "evict")
        assert manager.stats()["epoch_revive"] == 1
        assert manager._sessions["s-1"].offloaded is True
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_explicit_lifecycle_actions_follow_inband_intent():
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status(
            "s-1",
            "pause",
            dispatch_action=False,
            inband_edits=("offload",),
        )
        sender.assert_not_awaited()

        await manager.on_status("s-1", "resume")
        sender.assert_awaited_once_with("s-1", "prefetch")

        await manager.on_status("s-1", "finalize")
        assert sender.await_args_list[-1].args == ("s-1", "evict")
    finally:
        await manager.aclose()


def test_affinity_load_gate_drops_pins_above_relative_load():
    from motor.coordinator.scheduler.runtime.scheduler_client import AsyncSchedulerClient

    client = AsyncSchedulerClient.__new__(AsyncSchedulerClient)
    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = lambda: {1: 100.0, 2: 140.0, 3: 1000.0}

    assert client._apply_affinity_load_gate({1, 2, 3}) == {1, 2}


def test_affinity_load_gate_is_disabled_at_zero_and_never_empties():
    from motor.coordinator.scheduler.runtime.scheduler_client import AsyncSchedulerClient

    client = AsyncSchedulerClient.__new__(AsyncSchedulerClient)
    client._affinity_load_gate_ratio = 0.0
    client._instance_active_tokens = lambda: {1: 0.0, 2: 1000.0}

    assert client._apply_affinity_load_gate({1, 2}) == {1, 2}

    client._affinity_load_gate_ratio = 0.5
    client._instance_active_tokens = lambda: {1: 0.0, 2: 1000.0}
    # The gate may drop all non-zero instances; an all-gated pool falls back.
    assert client._apply_affinity_load_gate({1, 2}) == {1}
    client._instance_active_tokens = lambda: {1: 1000.0, 2: 1000.0}
    assert client._apply_affinity_load_gate({1, 2}) == {1, 2}


@pytest.mark.asyncio
async def test_stats_listener_receives_counter_snapshots():
    snapshots: list[dict[str, int]] = []
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    manager.set_stats_listener(snapshots.append)
    try:
        await manager.on_status("s-1", "finalize")
        assert snapshots
        assert snapshots[-1]["evict_total"] == 1
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_central_lifecycle_in_band_flags_suppress_duplicate_actions():
    """An in-band manage edit must not trigger a second lifecycle action."""
    sender = AsyncMock(return_value=[{"op_status": True}])
    central = CentralAgentLifecycle(kvc_config=KvcLifecycleConfig(enabled=True))
    central.set_sender(sender)
    try:
        await central.apply("s-central", "pause", dispatch_action=False)
        await central.apply("s-central", "resume", dispatch_action=False)
        await central.apply("s-central", "finalize", dispatch_action=False)

        sender.assert_not_awaited()
        assert central.get("s-central")["state"] == "finalize"
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_central_lifecycle_in_band_edits_update_residency_intent_synchronously():
    """In-band edits move the local ledger without an engine response or resend."""
    sender = AsyncMock(return_value=[{"op_status": True}])
    central = CentralAgentLifecycle(
        kvc_config=KvcLifecycleConfig(enabled=True, prefetch_enabled=True),
    )
    central.set_sender(sender)
    try:
        await central.apply(
            "s-inband-ledger",
            "pause",
            dispatch_action=False,
            inband_edits=("offload",),
        )
        session = central.lifecycle._sessions["s-inband-ledger"]
        assert (session.offloaded, session.evicted) == (True, False)

        await central.apply(
            "s-inband-ledger",
            "running",
            dispatch_action=False,
            inband_edits=("evict",),
        )
        session = central.lifecycle._sessions["s-inband-ledger"]
        assert (session.offloaded, session.evicted) == (False, True)

        await central.apply(
            "s-inband-ledger",
            "resume",
            dispatch_action=False,
            inband_edits=("prefetch",),
        )
        session = central.lifecycle._sessions["s-inband-ledger"]
        assert (session.offloaded, session.evicted) == (False, False)

        await central.apply(
            "s-inband-ledger",
            "finalize",
            dispatch_action=False,
            inband_edits=("evict",),
        )
        session = central.lifecycle._sessions["s-inband-ledger"]
        assert (session.offloaded, session.evicted) == (False, True)
        assert central.stats()["offload_total"] == 1
        assert central.stats()["prefetch_total"] == 1
        assert central.stats()["evict_total"] == 2
        sender.assert_not_awaited()
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_inband_evict_after_pause_does_not_warn_about_missing_resume(caplog):
    """compact maps to running + evict, so the resulting eviction is expected."""
    central = CentralAgentLifecycle(
        kvc_config=KvcLifecycleConfig(enabled=True, prefetch_enabled=True),
    )
    try:
        await central.apply("s-compact", "pause", dispatch_action=False, inband_edits=("offload",))
        with caplog.at_level(logging.WARNING):
            await central.apply("s-compact", "running", dispatch_action=False, inband_edits=("evict",))

        assert not any("without an explicit resume" in record.getMessage() for record in caplog.records)
        session = central.lifecycle._sessions["s-compact"]
        assert (session.offloaded, session.evicted) == (False, True)
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_finalized_session_ignores_offload_intent():
    """A terminal stop must not be undone by a conflicting explicit offload edit."""
    central = CentralAgentLifecycle(kvc_config=KvcLifecycleConfig(enabled=True))
    try:
        await central.apply("s-finalized", "finalize", dispatch_action=False, inband_edits=("offload",))

        session = central.lifecycle._sessions["s-finalized"]
        assert session.finalized is True
        assert session.offloaded is False
        assert session.evicted is False
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_central_missing_epoch_is_not_stale():
    """The central lifecycle preserves a missing epoch through its KVC layer."""
    sender = AsyncMock(return_value=[{"op_status": True}])
    central = CentralAgentLifecycle(
        kvc_config=KvcLifecycleConfig(enabled=True, prefetch_enabled=True),
    )
    central.set_sender(sender)
    try:
        await central.apply(
            "s-central",
            "pause",
            epoch=7,
            dispatch_action=False,
            inband_edits=("offload",),
        )
        sender.assert_not_awaited()

        await central.apply("s-central", "resume", epoch=None)

        sender.assert_awaited_once_with("s-central", "prefetch")
        assert central.get("s-central")["state"] == "resume"
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_central_lifecycle_finalize_without_in_band_action_still_releases_pins():
    sender = AsyncMock(return_value=[{"op_status": True}])
    release = AsyncMock(return_value=None)
    central = CentralAgentLifecycle(kvc_config=KvcLifecycleConfig(enabled=True))
    central.set_sender(sender)
    try:
        result = await central.apply(
            "s-central",
            "finalize",
            finalize_release=release,
            dispatch_action=False,
        )

        assert result["applied"] is True
        release.assert_awaited_once_with("s-central", None)
        sender.assert_not_awaited()
        session = central.lifecycle._sessions["s-central"]
        assert (session.offloaded, session.evicted) == (False, False)
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_central_lifecycle_finalize_evicts_and_releases_pins():
    sender = AsyncMock(return_value=[{"op_status": True}])
    release = AsyncMock(return_value=None)
    central = CentralAgentLifecycle(kvc_config=KvcLifecycleConfig(enabled=True))
    central.set_sender(sender)
    try:
        result = await central.apply("s-central", "finalize", finalize_release=release)

        assert result["applied"] is True
        release.assert_awaited_once_with("s-central", None)
        sender.assert_awaited_once_with("s-central", "evict")
        assert central.stats()["evict_total"] == 1
        assert central.get("s-central")["state"] == "finalize"
    finally:
        await central.aclose()


@pytest.mark.asyncio
async def test_tool_and_suspend_aliases_are_pause():
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status("s-tool", "tool")
        await manager.on_status("s-suspend", "suspend")

        sender.assert_not_awaited()
        assert manager._sessions["s-tool"].state == "pause"
        assert manager._sessions["s-suspend"].state == "pause"
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_resume_after_finalize_does_not_revive():
    sender = AsyncMock(return_value=[{"op_status": True}])
    manager = AgentHintLifecycleManager(sender=sender)
    try:
        await manager.on_status("s-1", "finalize", epoch=0)
        await manager.on_status("s-1", "resume", epoch=1)

        sender.assert_awaited_once_with("s-1", "evict")
        assert manager.stats()["epoch_revive"] == 0
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_manage_request_build_error_keeps_prior_results_and_continues(monkeypatch):
    """A ValueError for one pin must not discard results or skip remaining pins."""
    from motor.coordinator.scheduler.runtime import scheduler_client as sc_module

    client = sc_module.AsyncSchedulerClient.__new__(sc_module.AsyncSchedulerClient)
    client._kvc_lifecycle = SimpleNamespace(enabled=True, manage_timeout_s=1)
    pins = [SimpleNamespace(instance_id=1, endpoint_id=10), SimpleNamespace(instance_id=2, endpoint_id=20)]
    instances = {1: SimpleNamespace(model_name="m1"), 2: SimpleNamespace(model_name="m2")}
    client._session_pins_for_manage = lambda _sid: pins
    client._instances_from_cache = lambda _role=None: instances
    client._endpoint_for_pin = lambda _instance, _endpoint_id: SimpleNamespace(ip="127.0.0.1", business_port=8000)
    client._post_manage_request = AsyncMock(return_value={"op_status": True})
    calls = {"count": 0}

    def _build_once_then_fail(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise ValueError("bad body")
        return {"body": True}

    monkeypatch.setattr(sc_module, "build_manage_request_body", _build_once_then_fail)

    results = await client.send_session_manage_request("s-1", "evict")

    assert results == [{"op_status": True}]
    assert client._post_manage_request.await_count == 1


def test_endpoint_for_pin_falls_back_when_pinned_endpoint_is_gone(monkeypatch):
    """A stale endpoint_id must fall back to a healthy endpoint, not drop the pin."""
    from motor.coordinator.scheduler.runtime import scheduler_client as sc_module

    fallback = object()
    instance = SimpleNamespace(id=7, get_all_endpoints=lambda include_headless=True: [])
    monkeypatch.setattr(sc_module, "select_endpoint_for_instance", lambda _instance: fallback)

    assert sc_module.AsyncSchedulerClient._endpoint_for_pin(instance, 99) is fallback
