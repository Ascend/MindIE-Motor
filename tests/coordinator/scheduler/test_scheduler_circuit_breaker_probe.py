# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.

"""Unit tests for the pre-recovery probe (CircuitBreakerProber)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from motor.common.resources.http_msg_spec import EventType
from motor.common.resources.instance import Instance
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.domain.instance_manager import InstanceManager
from motor.coordinator.domain.circuit_breaker import CircuitBreakerManager
from motor.coordinator.scheduler.runtime.scheduler_server import (
    _SchedulerRequestDispatcher,
)


def _make_dispatcher(cb_manager=None, *, config=None):
    """Dispatcher with mocked instance_manager; no pub_socket."""
    config = config or CoordinatorConfig()
    instance_manager = MagicMock()

    def lookup(iid):
        return instance_manager.get_available_instances.return_value.get(iid)

    instance_manager.get_available_instance.side_effect = lookup
    instance_manager.find_instance_by_id.side_effect = lookup
    instance_manager.is_paused.return_value = False
    dispatcher = _SchedulerRequestDispatcher(
        instance_manager,
        MagicMock(),  # scheduler, unused here
        config,
        circuit_breaker_manager=cb_manager or CircuitBreakerManager(),
        pub_socket=None,
    )
    return dispatcher, instance_manager


def _mock_instance(instance_manager, instance_id=1, endpoints=None):
    """Available pool with one instance exposing optional endpoints."""
    instance = MagicMock(recovery_paused=False, engine_type="vllm")
    instance.get_all_endpoints.return_value = list(endpoints or [])
    instance_manager.get_available_instances.return_value = {instance_id: instance}
    return instance


def _tripped_cb(cb_manager, instance_id=1):
    """Trip the circuit for an instance (3 consecutive failures)."""
    for _ in range(3):
        cb_manager.process_failure(instance_id)
    return cb_manager


def _responses(*responses):
    return patch("httpx.AsyncHTTPTransport.handle_async_request", side_effect=responses)


def _unhealthy(reason):
    return httpx.Response(503, json={"reason": reason})


def _endpoint(port="8080"):
    return MagicMock(ip="127.0.0.1", business_port=port)


class TestProbeInstance:
    """Endpoint HTTP health check before closing a circuit."""

    @pytest.mark.parametrize("timeout", [20.0, 4.5])
    async def test_probe_tls_ipv6(self, timeout):
        config = CoordinatorConfig()
        config.circuit_config.probe_timeout_s = timeout
        dispatcher, manager = _make_dispatcher(config=config)
        _mock_instance(manager, endpoints=[MagicMock(ip="::1", business_port="8080")])
        dispatcher._config.infer_tls_config.enable_tls = True
        with (
            patch("motor.common.http.http_client.CertUtil.create_ssl_context") as tls,
            _responses(httpx.Response(200), httpx.Response(200)) as send,
        ):
            assert await dispatcher.prober._probe_instance_status(1) == "ok"
            assert await dispatcher.prober._probe_instance_status(1) == "ok"
        tls.assert_called_once()
        manager.get_available_instances.assert_not_called()
        client = dispatcher.prober._client
        await dispatcher.stop_probes()
        assert client.is_closed
        assert tls.call_args.kwargs["tls_config"] is dispatcher._config.infer_tls_config
        request = send.call_args.args[0]
        assert str(request.url) == f"https://[::1]:8080/health_generate?timeout_s={timeout}"
        assert request.extensions["timeout"]["read"] == timeout + 5
        assert request.extensions["timeout"]["connect"] == 2

    @pytest.mark.parametrize("recovering", [False, True], ids=["closed", "open"])
    async def test_client_init_failure_skips_probe(self, recovering, caplog):
        dispatcher, manager = _make_dispatcher()
        _mock_instance(manager, endpoints=[_endpoint(), _endpoint("8081")])
        cb, prober = dispatcher._cb_manager, dispatcher.prober
        if recovering:
            _tripped_cb(cb)
        with patch.object(prober, "_get_client", side_effect=OSError("TLS init failed")) as init, _responses() as send:
            if recovering:
                await prober._auto_recover(1, 0)
                assert cb.is_open(1) and cb.get(1).trip_count == 1
                assert 1 in prober._tasks
            else:
                prober.run_cycle()
                await prober._tasks[1]
                assert cb.is_closed(1) and not prober._tasks
            init.assert_awaited_once()
            send.assert_not_called()
            assert "HTTP client initialization failed" in caplog.text
        await dispatcher.stop_probes()

    @pytest.mark.parametrize("status", [200, 404, 405, 503])
    async def test_recovery_requires_all_200(self, status):
        dispatcher, manager = _make_dispatcher()
        _mock_instance(manager, endpoints=[_endpoint(), _endpoint("8081")])
        with _responses(httpx.Response(200), httpx.Response(status), httpx.Response(status)):
            assert (await dispatcher.prober._probe_instance_status(1) == "ok") is (status == 200)

    async def test_probe_instance_not_in_available_pool_drops_recovery(self):
        """Instance outside the available pool is not probed; its circuit record is dropped."""
        cb = _tripped_cb(CircuitBreakerManager())
        dispatcher, instance_manager = _make_dispatcher(cb)
        writer = MagicMock()
        dispatcher._workload_writer = writer
        instance_manager.get_available_instances.return_value = {}
        with _responses() as mock_conn:
            await dispatcher.prober._auto_recover(1, 0)
            mock_conn.assert_not_called()  # no probe attempt on a paused instance
        assert cb.get(1) is None  # circuit record dropped
        writer.set_blocked.assert_called_with(1, False)

    async def test_sglang_uses_health(self):
        dispatcher, manager = _make_dispatcher()
        _mock_instance(manager, endpoints=[_endpoint()]).engine_type = "sglang"
        with _responses(httpx.Response(200)) as send:
            assert await dispatcher.prober._probe_instance_status(1) == "ok"
        assert send.call_args.args[0].url.path == "/health"

    async def test_probe_instance_without_endpoint_returns_error(self):
        dispatcher, instance_manager = _make_dispatcher()
        _mock_instance(instance_manager, 1)  # no endpoint
        assert await dispatcher.prober._probe_instance_status(1) == "error"


class TestAutoRecover:
    """_auto_recover probes first; probe failure keeps the circuit open + retries."""

    @pytest.mark.parametrize(
        "response",
        [
            OSError("refused"),
            _unhealthy("engine_dead"),
            httpx.Response(500),
            _unhealthy("probe_timeout"),
            httpx.Response(503, json={"error": "currently scaling"}),
        ],
    )
    async def test_probe_failure_keeps_open_and_reschedules(self, response):
        cb = _tripped_cb(CircuitBreakerManager())
        dispatcher, instance_manager = _make_dispatcher(cb)
        _mock_instance(
            instance_manager,
            1,
            [_endpoint()],
        )
        with _responses(response) as send:
            await dispatcher.prober._auto_recover(1, 0.001)
        assert send.await_count == 1

        assert cb.is_open(1)
        assert cb.get(1).trip_count == 2
        assert cb.get(1).current_timeout == 30.0  # fixed 30s probe interval (no backoff)
        task = dispatcher.prober._tasks.get(1)
        assert task is not None and not task.done()  # retry scheduled

        dispatcher.prober.cancel(1)
        await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.parametrize("unsupported", [404, 405])
    async def test_legacy_endpoint_recovery(self, unsupported):
        cb = _tripped_cb(CircuitBreakerManager())
        dispatcher, manager = _make_dispatcher(cb)
        instance = _mock_instance(manager, endpoints=[_endpoint(), _endpoint("8081")])
        prober = dispatcher.prober

        def respond(request):
            legacy = request.url.port == 8080 and request.url.path == "/health_generate"
            return httpx.Response(unsupported if legacy else 200)

        with patch("httpx.AsyncHTTPTransport.handle_async_request", side_effect=respond) as send:
            await prober._auto_recover(1, 0)
            assert cb.is_closed(1)
            assert await prober._probe_instance_status(1) == "ok"
        paths = [(r.args[0].url.port, r.args[0].url.path) for r in send.await_args_list]
        assert [path for port, path in paths if port == 8080] == ["/health_generate", "/health", "/health"]
        assert [path for port, path in paths if port == 8081] == ["/health_generate"] * 2
        targets = prober.snapshot_targets()
        instance.get_all_endpoints.return_value = [_endpoint("8081")]
        prober.refresh(targets)
        assert not prober._heartbeat_only

    async def test_legacy_cache_lifetime(self):
        cfg = CoordinatorConfig()
        dispatcher = _SchedulerRequestDispatcher(InstanceManager(cfg), MagicMock(), cfg)
        instance = Instance(id=1, job_name="legacy", role="decode", model_name="test", endpoints={})
        await dispatcher.apply_refresh(EventType.ADD, [instance])
        prober = dispatcher.prober
        prober._heartbeat_only[1] = {"127.0.0.1:8080"}
        _tripped_cb(dispatcher._cb_manager)
        await dispatcher._open_circuit(1, 30)
        await dispatcher._handle_circuit_breaker_report(MagicMock(data={"instance_id": 1, "event": "success"}))
        assert dispatcher._cb_manager.is_closed(1) and not prober._tasks
        for paused in (True, True, False):
            await dispatcher.apply_refresh(EventType.ADD, [instance.model_copy(update={"recovery_paused": paused})])
            assert prober._heartbeat_only[1] == {"127.0.0.1:8080"}
        await dispatcher.apply_refresh(EventType.ADD, [instance])
        assert not prober._heartbeat_only
        prober._heartbeat_only[1] = {"127.0.0.1:8080"}
        await dispatcher.apply_refresh(EventType.DEL, [instance])
        assert not prober._heartbeat_only

    async def test_probe_success_closes_circuit(self):
        cb = _tripped_cb(CircuitBreakerManager())
        dispatcher, instance_manager = _make_dispatcher(cb)
        _mock_instance(instance_manager, 1, [_endpoint()])
        with _responses(httpx.Response(200)):
            await dispatcher.prober._auto_recover(1, 0.001)

        assert cb.is_closed(1)
        assert 1 not in dispatcher.prober._tasks

    async def test_probe_failure_when_closed_does_not_reschedule(self):
        cb = CircuitBreakerManager()  # never tripped
        dispatcher, instance_manager = _make_dispatcher(cb)
        _mock_instance(
            instance_manager,
            1,
            [_endpoint()],
        )
        with _responses(OSError("refused")):
            await dispatcher.prober._auto_recover(1, 0.001)

        assert cb.is_closed(1)
        assert 1 not in dispatcher.prober._tasks

    async def test_probe_not_available_drops_recovery(self):
        """Instance outside the available pool: recovery is dropped (no
        reschedule, circuit record cleared) instead of retrying forever.
        """
        cb = _tripped_cb(CircuitBreakerManager())
        dispatcher, instance_manager = _make_dispatcher(cb)
        instance_manager.get_available_instances.return_value = {}

        dispatcher.prober.schedule_recovery(1, 0.001)
        await dispatcher.prober._tasks[1]

        assert cb.get(1) is None  # circuit record cleared
        assert 1 not in dispatcher.prober._tasks  # no retry scheduled

    async def test_probe_success_resets_trip_count(self):
        """Successful probe resets trip_count; the next trip restarts from the base timeout."""
        cb = _tripped_cb(CircuitBreakerManager())
        cb.process_probe_failure(1)  # extend within the episode
        assert cb.get(1).trip_count == 2
        dispatcher, instance_manager = _make_dispatcher(cb)
        _mock_instance(instance_manager, 1, [_endpoint()])
        with _responses(httpx.Response(200)):
            await dispatcher.prober._auto_recover(1, 0.001)

        assert cb.is_closed(1)
        assert cb.get(1).trip_count == 0


class TestActiveClosedProbe:
    """Active /health_generate probing for CLOSED instances."""

    @pytest.mark.parametrize(
        "responses,expected_open",
        [
            ([_unhealthy("engine_dead")], True),
            ([_unhealthy("sleeping")], True),
            ([httpx.ReadTimeout("timeout")], True),
            ([httpx.Response(404), httpx.Response(200)], False),
            ([httpx.Response(405), *[httpx.Response(503) for _ in range(3)]], True),
            ([httpx.Response(503, json={"error": "Engine currently scaling"})], True),
            ([httpx.Response(500), httpx.Response(503, json={"error": "currently scaling"})], True),
            ([httpx.Response(500), httpx.Response(404), httpx.Response(200)], False),
            ([httpx.Response(408), httpx.Response(504), httpx.Response(200)], False),
            ([httpx.Response(503, content=b'{"reason":"engine_dead"}' + b" " * 4096), httpx.Response(200)], False),
            ([_unhealthy("probe_timeout")], True),
            ([httpx.Response(500), _unhealthy("probe_timeout")], True),
            ([OSError("refused")] * 3, True),
            ([OSError("refused"), OSError("refused"), httpx.Response(200)], False),
        ],
    )
    async def test_active_probe_confirmation(self, responses, expected_open):
        cb = CircuitBreakerManager()
        dispatcher, instance_manager = _make_dispatcher(cb)
        _mock_instance(instance_manager, 1, [_endpoint()])
        cb.process_failure(1)
        assert cb.get(1).failure_count == 1
        cb.process_success(1)
        assert cb.get(1).failure_count == 0
        with (
            _responses(*responses) as mock_conn,
            patch(
                "motor.coordinator.scheduler.runtime.health_check._PROBE_CONFIRM_DELAY_SECS",
                0.001,
            ),
        ):
            dispatcher.prober.run_cycle()
            await dispatcher.prober._tasks[1]

        assert mock_conn.await_count == len(responses)
        assert cb.is_open(1) is expected_open
        assert (1 in dispatcher.prober._tasks) is expected_open
        if task := dispatcher.prober._tasks.get(1):
            dispatcher.prober.cancel(1)
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.parametrize(
        "event, replace",
        [
            (EventType.PAUSE, False),
            (EventType.SET, False),
            (EventType.SET, True),
            (EventType.ADD, False),
        ],
    )
    @pytest.mark.parametrize("recovering", [False, True], ids=["closed", "open"])
    async def test_refresh_cancels_stale_probe(self, event, replace, recovering):
        dispatcher, manager = _make_dispatcher()
        instance = _mock_instance(manager, endpoints=[_endpoint()])
        started, release = asyncio.Event(), asyncio.Event()

        async def refresh(action, _instances):
            if action == EventType.ADD:
                instance.recovery_paused = not instance.recovery_paused
            if replace:
                _mock_instance(manager, endpoints=instance.get_all_endpoints())
                return True, []
            if action == EventType.SET:
                instance.get_all_endpoints.return_value[0].business_port = "8090"
            manager.get_available_instances.return_value = {} if action == EventType.PAUSE else {1: instance}
            return True, []

        async def probe(*_args):
            started.set()
            await release.wait()
            return "ok" if recovering else "dead"

        manager.refresh_instances = refresh
        manager.find_instance_by_id.side_effect = lambda _: instance
        dispatcher.prober._probe_endpoint = probe
        cb = dispatcher._cb_manager
        if recovering:
            _tripped_cb(cb)
            dispatcher.prober.schedule_recovery(1, 0)
        else:
            dispatcher.prober.run_cycle()
        task = dispatcher.prober._tasks[1]
        await asyncio.wait_for(started.wait(), 1)
        dispatcher.prober._heartbeat_only[1] = {"127.0.0.1:8080"}
        await dispatcher.apply_refresh(event, [instance])
        assert (1 in dispatcher.prober._heartbeat_only) is (event != EventType.SET)
        if event == EventType.ADD:
            dispatcher.prober.run_cycle()
            assert not dispatcher.prober._tasks
            await dispatcher.apply_refresh(event, [instance])
        elif event == EventType.PAUSE:
            await dispatcher.apply_refresh(EventType.RESUME, [instance])
        await asyncio.wait_for(asyncio.shield(task), 1)
        assert (1 in dispatcher.prober._tasks) is recovering
        assert cb.is_open(1) is recovering
        if recovering:
            release.set()
            await asyncio.wait_for(dispatcher.prober._tasks[1], 1)
            assert cb.is_closed(1)

    @pytest.mark.parametrize("pause", [EventType.PAUSE, EventType.ADD])
    @pytest.mark.parametrize("trip_first", [True, False])
    async def test_pause_freezes_circuit(self, pause, trip_first):
        cfg = CoordinatorConfig()
        writer = MagicMock()
        dispatcher = _SchedulerRequestDispatcher(InstanceManager(cfg), MagicMock(), cfg, workload_writer=writer)
        ins = Instance(id=1, job_name="test", role="decode", model_name="test", endpoints={})
        await dispatcher.apply_refresh(EventType.ADD, [ins])

        async def report(event):
            await dispatcher._handle_circuit_breaker_report(MagicMock(data={"instance_id": 1, "event": event}))

        paused = ins.model_copy(update={"recovery_paused": pause == EventType.ADD})
        for _ in range(3 if trip_first else 2):
            await report("failure")
        cb = dispatcher._cb_manager
        before = vars(cb.get(1)).copy()
        await dispatcher.apply_refresh(pause, [paused])
        writer.set_blocked.reset_mock()
        await report("failure")
        await report("success")
        await dispatcher.prober._auto_recover(1, 0)
        assert not dispatcher.prober._tasks
        assert vars(cb.get(1)) == before
        writer.set_blocked.assert_not_called()

        published = []
        dispatcher._on_instance_refresh_done = lambda *_: published.append("refresh")
        dispatcher._publish_circuit_breaker = AsyncMock(side_effect=lambda _, state: published.append(state))
        resume = EventType.RESUME if pause == EventType.PAUSE else EventType.ADD
        with patch.object(dispatcher.prober, "_probe_instance_status", return_value="ok") as probe:
            await dispatcher.apply_refresh(resume, [ins.model_copy(update={"recovery_paused": False})])
            assert published == (["refresh", "open"] if trip_first else ["refresh"])
            if trip_first:
                await dispatcher.prober._tasks[1]
                assert published[-1] == "closed"
                probe.assert_awaited_once_with(1)
                assert cb.is_closed(1)
                writer.set_blocked.assert_called_with(1, False)
            else:
                assert not dispatcher.prober._tasks and vars(cb.get(1)) == before
                await report("failure")
                assert cb.is_open(1)
                await dispatcher.stop_probes()

    async def test_add_replacement_clears_old_circuit(self):
        cfg = CoordinatorConfig()
        manager = InstanceManager(cfg)
        writer = MagicMock()
        dispatcher = _SchedulerRequestDispatcher(manager, MagicMock(), cfg, workload_writer=writer)
        old = Instance(id=1, job_name="same", role="decode", model_name="test", endpoints={})
        await dispatcher.apply_refresh(EventType.ADD, [old])
        dispatcher._cb_manager.trip_by_probe(1)
        await dispatcher._open_circuit(1, 30)
        await dispatcher.apply_refresh(EventType.ADD, [old.model_copy(update={"id": 2})])
        assert manager.get_available_instance(2) is not None
        assert dispatcher._cb_manager.get(1) is None and not dispatcher.prober._tasks
        writer.set_blocked.assert_called_with(1, False)

    async def test_dead_endpoint_cancels_slow_peer(self):
        dispatcher, manager = _make_dispatcher()
        slow = _endpoint()
        _mock_instance(manager, endpoints=[slow, _endpoint("8090")])
        pending = asyncio.get_running_loop().create_future()

        async def probe(_iid, endpoint, _probe, _client):
            return await pending if endpoint is slow else "dead"

        dispatcher.prober._probe_endpoint = probe
        assert await asyncio.wait_for(dispatcher.prober._probe_instance_status(1), 1) == "dead"
        assert pending.cancelled()

    @pytest.mark.parametrize(
        "payload, expected",
        [
            ({"error": "The model is currently scaling."}, "scaling"),
            ({"reason": "scaling"}, "scaling"),
            ({"reason": "engine_dead", "error": "currently scaling"}, "dead"),
        ],
    )
    async def test_scaling_reason(self, payload, expected):
        dispatcher, manager = _make_dispatcher()
        _mock_instance(manager, endpoints=[_endpoint()])
        with _responses(httpx.Response(503, json=payload)):
            assert await dispatcher.prober._probe_instance_status(1) == expected

    async def test_probe_logs_failed_endpoint(self, caplog):
        dispatcher, manager = _make_dispatcher()
        _mock_instance(manager, endpoints=[_endpoint("8090")])
        with _responses(httpx.Response(503, json={"reason": "engine_dead", "error": "x" * 128 + "TRUNCATED_MARKER"})):
            assert await dispatcher.prober._probe_instance_status(1) == "dead"
        assert "endpoint=127.0.0.1:8090 status=dead detail=HTTP 503" in caplog.text
        assert "engine_dead" in caplog.text and "TRUNCATED_MARKER" not in caplog.text

    @pytest.mark.parametrize("status, expected", [(503, "error"), (200, "ok")])
    async def test_body_timeout(self, status, expected):
        dispatcher, manager = _make_dispatcher()
        _mock_instance(manager, endpoints=[_endpoint()])

        class StalledBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                await asyncio.sleep(2)
                yield b'{"reason":"engine_dead"}'

        with _responses(httpx.Response(status, stream=StalledBody())):
            assert await dispatcher.prober._probe_instance_status(1) == expected

    async def test_endpoint_changes_before_trip(self):
        dispatcher, manager = _make_dispatcher()
        instance = _mock_instance(manager, endpoints=[_endpoint()])

        async def probe(*_, **_kwargs):
            instance.get_all_endpoints.return_value = [_endpoint("8090")]
            return "dead"

        dispatcher.prober._probe_instance_status = probe
        dispatcher.prober.run_cycle()
        await dispatcher.prober._tasks[1]
        assert dispatcher._cb_manager.is_closed(1)

    async def test_loop_survives_error_and_cancels(self):
        dispatcher, _ = _make_dispatcher(MagicMock(probe_interval=0.001))
        retried = asyncio.Event()

        def run():
            if cycle.call_count == 1:
                raise RuntimeError()
            retried.set()

        with patch.object(dispatcher.prober, "run_cycle", side_effect=run) as cycle:
            dispatcher.start_probes()
            await asyncio.wait_for(retried.wait(), 1)
            await dispatcher.stop_probes()
            assert dispatcher.prober._loop_task is None
