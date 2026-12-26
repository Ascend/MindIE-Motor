# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Inference-worker tests for the in-band AgentHint lifecycle state.

Lifecycle state is carried by the request body ``agent_hint.session.state`` and
applied inside the request path. The public ``/agent-status`` compatibility
channel is intentionally absent.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.api_server.inference_server import InferenceServer
from motor.coordinator.domain.agent_session_status import AgentSessionStateMachine
from motor.coordinator.domain.request_manager import RequestManager
from motor.coordinator.scheduler.runtime.agent_hint_lifecycle import AgentHintLifecycleManager


class _FakeSchedulerConnection:
    def __init__(self) -> None:
        self.drop_session_pins_calls: list[str] = []
        self.client = SimpleNamespace(
            drop_session_pins=self._drop_session_pins,
            report_agent_status=AsyncMock(return_value=None),
        )

    def _drop_session_pins(self, session_id: str) -> int:
        self.drop_session_pins_calls.append(session_id)
        return 2

    def get_client(self):
        return self.client


def _build_server(enabled: bool = True) -> tuple[InferenceServer, _FakeSchedulerConnection]:
    server = InferenceServer.__new__(InferenceServer)
    server.coordinator_config = CoordinatorConfig()
    server._agent_status_machine = AgentSessionStateMachine() if enabled else None
    connection = _FakeSchedulerConnection()
    server._scheduler_connection = connection
    server._inference_app = FastAPI()
    return server, connection


def _run_and_drain(server: InferenceServer, hint) -> None:
    async def _run() -> None:
        await server._on_agent_hint_state(hint)
        await server._close_central_agent_status_forwarder()

    asyncio.run(_run())


def test_inference_server_does_not_expose_public_agent_status_route():
    config = CoordinatorConfig()
    config.agent_status_config.enabled = True
    server = InferenceServer(config, request_manager=RequestManager(config))

    paths = {route.path for route in server.app.routes}

    assert "/agent-status" not in paths
    assert not hasattr(server, "_register_agent_status_routes")


def test_inband_stop_releases_pins_without_state_machine():
    """Affinity-only deployments still release pins on in-band stop."""
    server, connection = _build_server(enabled=False)
    hint = SimpleNamespace(
        session_id="s-inband-stop",
        session_hint=SimpleNamespace(state="stop", epoch=1),
        context_management=SimpleNamespace(manage_request=True),
    )

    asyncio.run(server._on_agent_hint_state(hint))

    assert connection.drop_session_pins_calls == ["s-inband-stop"]
    assert connection.client.report_agent_status.await_args.args == ("s-inband-stop", "finalize", 1)


def test_inband_missing_epoch_is_not_treated_as_stale():
    """A stop without an epoch still applies after the session advanced."""
    server, connection = _build_server(enabled=True)
    start = SimpleNamespace(
        session_id="s-inband-no-epoch",
        session_hint=SimpleNamespace(state="start", epoch=5),
        context_management=SimpleNamespace(manage_request=True),
    )
    stop = SimpleNamespace(
        session_id="s-inband-no-epoch",
        session_hint=SimpleNamespace(state="stop", epoch=None),
        context_management=SimpleNamespace(manage_request=True),
    )

    asyncio.run(server._on_agent_hint_state(start))
    asyncio.run(server._on_agent_hint_state(stop))

    assert server._agent_status_machine.get("s-inband-no-epoch").state == "finalize"
    assert connection.drop_session_pins_calls == ["s-inband-no-epoch"]
    assert connection.client.report_agent_status.await_args.args == ("s-inband-no-epoch", "finalize", None)


def test_inband_central_forward_preserves_missing_epoch(monkeypatch):
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    response = SimpleNamespace(status_code=200)
    fake_client = SimpleNamespace(post=AsyncMock(return_value=response))
    fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
    monkeypatch.setattr(
        "motor.coordinator.api_server.inference_server.HTTPClientPool",
        lambda: fake_pool,
    )
    hint = SimpleNamespace(
        session_id="s-central-no-epoch",
        session_hint=SimpleNamespace(state="stop", epoch=None),
        context_management=SimpleNamespace(manage_request=True),
    )

    _run_and_drain(server, hint)

    call = fake_client.post.await_args
    assert call.kwargs["json"]["session"] == {"session_id": "s-central-no-epoch", "epoch": None}


def test_inband_central_forward_does_not_depend_on_local_state_machine(monkeypatch):
    """The central single owner still receives events without a local machine."""
    server, _ = _build_server(enabled=False)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    response = SimpleNamespace(status_code=200)
    fake_client = SimpleNamespace(post=AsyncMock(return_value=response))
    fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
    monkeypatch.setattr(
        "motor.coordinator.api_server.inference_server.HTTPClientPool",
        lambda: fake_pool,
    )
    hint = SimpleNamespace(
        session_id="s-central-no-machine",
        session_hint=SimpleNamespace(state="stop", epoch=2),
        context_management=SimpleNamespace(manage_request=True),
    )

    _run_and_drain(server, hint)

    assert server._agent_status_machine is None
    assert fake_client.post.await_args.kwargs["json"]["session"] == {
        "session_id": "s-central-no-machine",
        "epoch": 2,
    }


def test_inband_central_forward_returns_without_waiting_for_observation_post(monkeypatch):
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    response = SimpleNamespace(status_code=200)

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_post(*args, **kwargs):
            started.set()
            await release.wait()
            return response

        fake_client = SimpleNamespace(post=AsyncMock(side_effect=slow_post))
        fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
        monkeypatch.setattr(
            "motor.coordinator.api_server.inference_server.HTTPClientPool",
            lambda: fake_pool,
        )
        hint = SimpleNamespace(
            session_id="s-central-async",
            session_hint=SimpleNamespace(state="stop", epoch=1),
            context_management=SimpleNamespace(manage_request=True),
        )

        await asyncio.wait_for(server._on_agent_hint_state(hint), timeout=1)
        await asyncio.wait_for(started.wait(), timeout=1)
        assert fake_client.post.await_args.kwargs["timeout"] == 2.0
        worker = server._central_agent_status_forward_worker
        assert worker is not None and not worker.done()

        release.set()
        await server._close_central_agent_status_forwarder()
        assert server._central_agent_status_forward_worker is None

    asyncio.run(scenario())


def _central_hint(session_id: str, state: str = "pause", epoch: int = 1):
    return SimpleNamespace(
        session_id=session_id,
        session_hint=SimpleNamespace(state=state, epoch=epoch),
        context_management=SimpleNamespace(manage_request=True),
    )


def test_inband_central_forward_preserves_session_order(monkeypatch):
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    response = SimpleNamespace(status_code=200)
    posted_states: list[str] = []

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def post(*args, **kwargs):
            posted_states.append(kwargs["json"]["agent_status"]["state"])
            if len(posted_states) == 1:
                started.set()
                await release.wait()
            return response

        fake_client = SimpleNamespace(post=AsyncMock(side_effect=post))
        fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
        monkeypatch.setattr(
            "motor.coordinator.api_server.inference_server.HTTPClientPool",
            lambda: fake_pool,
        )

        await server._on_agent_hint_state(_central_hint("s-central-ordered", "pause"))
        await asyncio.wait_for(started.wait(), timeout=1)
        await server._on_agent_hint_state(_central_hint("s-central-ordered", "resume"))
        assert posted_states == ["pause"]
        release.set()
        await server._close_central_agent_status_forwarder()
        assert posted_states == ["pause", "resume"]

    asyncio.run(scenario())


def test_inband_central_forward_drops_events_when_queue_full(monkeypatch):
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    server._central_agent_status_forward_queue_size = 1
    response = SimpleNamespace(status_code=200)
    forwarded: list[str] = []

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def post(*args, **kwargs):
            forwarded.append(kwargs["json"]["session"]["session_id"])
            if len(forwarded) == 1:
                started.set()
                await release.wait()
            return response

        fake_client = SimpleNamespace(post=AsyncMock(side_effect=post))
        fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
        monkeypatch.setattr(
            "motor.coordinator.api_server.inference_server.HTTPClientPool",
            lambda: fake_pool,
        )

        await server._on_agent_hint_state(_central_hint("s-first"))
        await asyncio.wait_for(started.wait(), timeout=1)
        await server._on_agent_hint_state(_central_hint("s-second"))
        await server._on_agent_hint_state(_central_hint("s-third"))
        release.set()
        await server._close_central_agent_status_forwarder()
        assert forwarded == ["s-first", "s-second"]

    asyncio.run(scenario())


def test_central_forward_shutdown_drains_inflight_and_pending_events(monkeypatch):
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    response = SimpleNamespace(status_code=200)
    forwarded: list[str] = []

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def post(*args, **kwargs):
            forwarded.append(kwargs["json"]["session"]["session_id"])
            if len(forwarded) == 1:
                started.set()
                await release.wait()
            return response

        fake_client = SimpleNamespace(post=AsyncMock(side_effect=post))
        fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
        monkeypatch.setattr(
            "motor.coordinator.api_server.inference_server.HTTPClientPool",
            lambda: fake_pool,
        )

        await server._on_agent_hint_state(_central_hint("s-first"))
        await asyncio.wait_for(started.wait(), timeout=1)
        await server._on_agent_hint_state(_central_hint("s-second"))
        close_task = asyncio.create_task(server._close_central_agent_status_forwarder())
        await asyncio.sleep(0)
        assert not close_task.done()
        release.set()
        await asyncio.wait_for(close_task, timeout=1)
        assert forwarded == ["s-first", "s-second"]
        assert server._central_agent_status_forward_worker is None

    asyncio.run(scenario())


def test_central_forward_shutdown_cancels_stuck_worker(monkeypatch):
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    monkeypatch.setattr(
        "motor.coordinator.api_server.inference_server._CENTRAL_AGENT_STATUS_FORWARD_DRAIN_TIMEOUT_S",
        0.01,
    )

    async def scenario() -> None:
        started = asyncio.Event()

        async def post(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        fake_client = SimpleNamespace(post=AsyncMock(side_effect=post))
        fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
        monkeypatch.setattr(
            "motor.coordinator.api_server.inference_server.HTTPClientPool",
            lambda: fake_pool,
        )

        await server._on_agent_hint_state(_central_hint("s-stuck"))
        await asyncio.wait_for(started.wait(), timeout=1)
        worker = server._central_agent_status_forward_worker
        await asyncio.wait_for(server._close_central_agent_status_forwarder(), timeout=1)
        assert worker is not None and worker.cancelled()
        assert server._central_agent_status_forward_worker is None
        assert server._central_agent_status_forward_queue is None

    asyncio.run(scenario())


def test_inband_state_drives_machine_and_releases_pins():
    server, connection = _build_server(enabled=True)
    pause = SimpleNamespace(
        session_id="s-inband",
        session_hint=SimpleNamespace(state="pause", epoch=0),
        context_management=SimpleNamespace(manage_request=True),
    )
    stop = SimpleNamespace(
        session_id="s-inband",
        session_hint=SimpleNamespace(state="stop", epoch=0),
        context_management=SimpleNamespace(manage_request=True),
    )

    asyncio.run(server._on_agent_hint_state(pause))
    assert server._agent_status_machine.get("s-inband").state == "pause"
    assert connection.drop_session_pins_calls == []

    asyncio.run(server._on_agent_hint_state(stop))
    assert server._agent_status_machine.get("s-inband").state == "finalize"
    assert connection.drop_session_pins_calls == ["s-inband"]


@pytest.mark.parametrize(
    "state, manage_request, expected_state, expected_dispatch, inband_edits, expected_inband",
    [
        (
            "stop",
            True,
            "finalize",
            False,
            (
                SimpleNamespace(type="evict", target="session"),
                SimpleNamespace(type="offload", target="messages"),
            ),
            ["evict"],
        ),
        (
            "stop",
            True,
            "finalize",
            True,
            (SimpleNamespace(type="offload", target="session"),),
            ["offload"],
        ),
        ("resume", False, "resume", True, (SimpleNamespace(type="offload", target="session"),), []),
        (
            "resume",
            True,
            "resume",
            True,
            (SimpleNamespace(type="offload", target="session"),),
            ["offload"],
        ),
        (
            "resume",
            True,
            "resume",
            False,
            (SimpleNamespace(type="prefetch", target="session"),),
            ["prefetch"],
        ),
    ],
)
def test_inband_central_forward_normalizes_state_and_flags(
    monkeypatch, state, manage_request, expected_state, expected_dispatch, inband_edits, expected_inband
):
    """Central workers forward canonical state, edit intent and action suppression."""
    server, _ = _build_server(enabled=True)
    server._central_agent_status = True
    server._central_agent_status_endpoint = ("127.0.0.1", 8000)
    response = SimpleNamespace(status_code=200)
    fake_client = SimpleNamespace(post=AsyncMock(return_value=response))
    fake_pool = SimpleNamespace(get_client=AsyncMock(return_value=fake_client))
    monkeypatch.setattr(
        "motor.coordinator.api_server.inference_server.HTTPClientPool",
        lambda: fake_pool,
    )
    hint = SimpleNamespace(
        session_id="s-central-inband",
        session_hint=SimpleNamespace(state=state, epoch=3),
        context_management=SimpleNamespace(manage_request=manage_request, edits=inband_edits),
    )

    _run_and_drain(server, hint)

    call = fake_client.post.await_args
    assert call.args[0] == "/internal/agent-status"
    assert call.kwargs["json"] == {
        "session": {"session_id": "s-central-inband", "epoch": 3},
        "agent_status": {"state": expected_state},
        "dispatch_action": expected_dispatch,
        "inband_edits": expected_inband,
    }


def test_inband_compact_forwards_session_edit_intent_to_local_lifecycle():
    """Canonical running alone cannot distinguish compact; the real local path records the edit."""
    server, _ = _build_server(enabled=True)
    server._kvc_lifecycle = AgentHintLifecycleManager(enabled=True)
    send_manage = AsyncMock(return_value=[])
    server._get_scheduler_client = lambda: SimpleNamespace(
        send_session_manage_request=send_manage,
    )
    hint = SimpleNamespace(
        session_id="s-local-compact",
        session_hint=SimpleNamespace(state="compact", epoch=4),
        context_management=SimpleNamespace(
            manage_request=True,
            edits=[
                SimpleNamespace(type="evict", target="messages"),
                SimpleNamespace(type="evict", target="session"),
                SimpleNamespace(type="offload", target="messages"),
            ],
        ),
    )

    asyncio.run(server._on_agent_hint_state(hint))

    session = server._kvc_lifecycle._sessions["s-local-compact"]
    assert session.state == "running"
    assert session.evicted is True
    assert session.offloaded is False
    send_manage.assert_not_awaited()
