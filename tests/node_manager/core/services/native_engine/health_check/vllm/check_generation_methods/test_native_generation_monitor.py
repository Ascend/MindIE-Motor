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
import threading
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from motor.common.generation_probe import GenerationResult, ProbeStatus, VllmGenerationProbe
from motor.node_manager.core.services.native_engine.health_check.vllm.check_generation_methods.native_generation_monitor import (
    AsyncSafeHTTPSClient,
    NativeGenerationMonitor,
    NativeGenerationSpec,
)


def _make_monitor(timeout_grace_seconds=0.0, request_timeout_seconds=5.0):
    return NativeGenerationMonitor(
        NativeGenerationSpec(
            instance_id=1,
            endpoint_id=0,
            host="127.0.0.1",
            port=8000,
            tls_config=None,
            max_failure_count=2,
            request_timeout_seconds=request_timeout_seconds,
            timeout_grace_seconds=timeout_grace_seconds,
        )
    )


async def _probe_states(monitor, count):
    """Record the abnormal flag after each probe and cancel at the last interval."""
    states = []

    async def sleep(seconds):
        assert seconds == 3
        states.append(monitor.is_abnormal())
        if len(states) == count:
            raise asyncio.CancelledError

    with patch.object(asyncio, "sleep", sleep), pytest.raises(asyncio.CancelledError):
        await monitor._run_probe_loop()
    return states


@pytest.mark.parametrize("status_code", [404, 405])
async def test_unsupported_route_warns_once_and_stops_native_probe(status_code):
    monitor = _make_monitor()
    monitor._abnormal.set()
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(status_code)

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with (
        patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client),
        patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep,
        patch(NativeGenerationMonitor.__module__ + ".logger") as logger,
    ):
        await monitor._run_probe_loop()
    assert requests == ["/health_generate"]
    sleep.assert_not_awaited()
    logger.warning.assert_called_once()
    assert len(logger.mock_calls) == 1
    message, *args = logger.warning.call_args.args
    warning = message % tuple(args)
    assert f"GET /health_generate returned HTTP {status_code}" in warning
    assert f"Stopping generation checks for endpoint {monitor.spec.endpoint_id}" in warning
    assert client.is_closed
    assert not monitor.is_abnormal()


@pytest.mark.parametrize("failure", [401, 503, 204, "timeout", "unexpected"])
async def test_generation_probe_only_uses_native_route_and_counts_consecutive_failures(failure):
    monitor = _make_monitor()
    results = iter([failure, "sleeping", failure, 200, failure, failure, failure, 200, failure])
    calls = []

    def respond(request):
        calls.append(
            (request.method, request.url.path, request.url.params["timeout_s"], request.extensions["timeout"]["read"])
        )
        result = next(results)
        if result == "timeout":
            raise httpx.ReadTimeout("probe timed out")
        if result == "unexpected":
            raise ValueError("unexpected probe error")
        if result == "sleeping":
            return httpx.Response(503, json={"reason": "sleeping"})
        return httpx.Response(result)

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client):
        assert await _probe_states(monitor, 9) == [False] * 5 + [True, True, False, False]
    assert client.is_closed
    assert calls == [("GET", "/health_generate", "5.0", 6.0)] * 9


@pytest.mark.parametrize("interruption", [500, 408, "sleeping"])
async def test_logs_every_60_probes_and_every_non_200(interruption, caplog):
    caplog.set_level("WARNING", logger="httpx")
    monitor = _make_monitor(120)
    results = iter([200] * 9 + [interruption] + [200] * 109 + [500, 500])
    probe_number = 0
    info_logged_at = []
    warnings_logged_at = []

    def respond(_request):
        nonlocal probe_number
        probe_number += 1
        result = next(results)
        if result == "sleeping":
            return httpx.Response(503, json={"reason": "sleeping"})
        return httpx.Response(result)

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with (
        patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client),
        patch(NativeGenerationMonitor.__module__ + ".logger") as logger,
    ):
        logger.info.side_effect = lambda *args: info_logged_at.append(probe_number)
        logger.warning.side_effect = lambda *args: warnings_logged_at.append(probe_number)
        await _probe_states(monitor, 121)
    if interruption == "sleeping":
        message, *args = logger.info.call_args_list[0].args
        assert "sleeping" in message % tuple(args)
    assert info_logged_at == ([10, 60] if interruption == "sleeping" else [60])
    assert warnings_logged_at == ([120, 121] if interruption == "sleeping" else [10, 120, 121])


async def test_scale_down_skips_probes_until_deadline():
    monitor = _make_monitor()
    monitor.paused_until = 115
    monitor._abnormal.set()
    with (
        patch.object(AsyncSafeHTTPSClient, "create_client"),
        patch.object(VllmGenerationProbe, "probe", return_value=GenerationResult(ProbeStatus.OK)) as probe,
        patch(NativeGenerationMonitor.__module__ + ".monotonic", return_value=111) as clock,
    ):
        assert await _probe_states(monitor, 1) == [False]
        probe.assert_not_awaited()
        clock.return_value = 115
        await _probe_states(monitor, 1)
        probe.assert_awaited_once()


@pytest.mark.parametrize("paused_until", [102, 160], ids=["released", "paused"])
async def test_inflight_timeout_across_scale_down_does_not_consume_grace(paused_until):
    monitor = _make_monitor(120)

    async def timeout(*_args):
        monitor.paused_until = paused_until
        clock.return_value = 103
        raise httpx.ReadTimeout("probe timed out")

    with (
        patch.object(AsyncSafeHTTPSClient, "create_client"),
        patch.object(VllmGenerationProbe, "probe", side_effect=timeout),
        patch(NativeGenerationMonitor.__module__ + ".monotonic", return_value=100) as clock,
    ):
        await _probe_states(monitor, 1)
    assert monitor._warmup_timeout_grace_deadline is None


def test_stop_cancels_inflight_probe_and_closes_client():
    monitor = _make_monitor()
    started = threading.Event()
    cancelled = threading.Event()

    async def respond(_request):
        started.set()
        try:
            # Simulate a probe that never completes.
            while True:
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client):
        assert monitor.start()
        try:
            assert started.wait(timeout=3)
            assert not monitor.start()
        finally:
            monitor.stop()
    assert cancelled.is_set()
    assert client.is_closed
    assert not monitor.is_abnormal()
    assert not monitor.start()


@pytest.mark.parametrize("failure", ["client", "engine", 408, 504])
async def test_timeouts_ignored_only_before_grace_deadline(failure):
    monitor = _make_monitor(120, request_timeout_seconds=2.5)
    calls = []
    # First timeout at 3603. Success during grace must not extend the deadline at 3723.
    probes = iter(
        [(3600, True), (3603, False), (3610, True), (3722, False), (3723, False), (3731, False), (3734, True)]
    )

    def respond(request):
        clock.return_value, success = next(probes)
        calls.append((request.url.params["timeout_s"], request.extensions["timeout"]["read"]))
        if success:
            return httpx.Response(200)
        if failure == "client":
            raise httpx.ReadTimeout("timeout")
        if failure == "engine":
            return httpx.Response(503, json={"reason": "probe_timeout"})
        return httpx.Response(failure)

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with (
        patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client),
        patch(NativeGenerationMonitor.__module__ + ".monotonic", return_value=0) as clock,
        patch(NativeGenerationMonitor.__module__ + ".logger") as logger,
    ):
        assert await _probe_states(monitor, 7) == [False] * 5 + [True, False]
    assert calls == [("2.5", 3.5)] * 7
    warnings = [call.args[0] % call.args[1:] for call in logger.warning.call_args_list]
    assert len(warnings) == 3
    assert "grace" in warnings[0] and "120s" in warnings[0]
    assert all("grace" not in message for message in warnings[1:])
    logger.info.assert_called_once()


async def test_scaling_grace_is_independent_of_timeout_grace_and_restarts_after_success():
    monitor = _make_monitor(10)
    # The first scaling window must leave the timeout grace available at 40s.
    # The next window starts at 60s, so only probes at 90s and 93s should count.
    probes = [(0, 503), (3, 503), (32, 200), (40, 408), (43, 408), (60, 503), (89, 503), (90, 503), (93, 503)]
    results = iter(probes)

    def respond(_request):
        clock.return_value, status = next(results)
        if status == 503:
            return httpx.Response(503, json={"error": "The model is currently scaling. Please try again later."})
        return httpx.Response(status)

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with (
        patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client),
        patch(NativeGenerationMonitor.__module__ + ".monotonic", return_value=0) as clock,
    ):
        assert await _probe_states(monitor, len(probes)) == [False] * 8 + [True]


@pytest.mark.parametrize("ignored", [{"reason": "probe_timeout"}, {"error": "The model is currently scaling."}])
async def test_ignored_probe_preserves_other_failures(ignored):
    monitor = _make_monitor(120)
    retired = {"error": "This data-parallel rank has been retired and is awaiting shutdown."}
    results = iter([{"reason": "engine_error"}, ignored, retired])

    def respond(request):
        return httpx.Response(503, json=next(results))

    client = httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond))
    with patch.object(AsyncSafeHTTPSClient, "create_client", return_value=client):
        assert await _probe_states(monitor, 3) == [False, False, True]


@pytest.mark.parametrize("stage", ["factory", "enter"])
async def test_native_client_initialization_failure_warns_and_skips_probe(stage):
    monitor = _make_monitor()
    with (
        patch.object(AsyncSafeHTTPSClient, "create_client") as create,
        patch.object(VllmGenerationProbe, "probe") as probe,
        patch(NativeGenerationMonitor.__module__ + ".logger.warning") as warning,
    ):
        target = create if stage == "factory" else create.return_value.__aenter__
        target.side_effect = RuntimeError("client initialization failed")
        await monitor._run_probe_loop()
        warning.assert_called_once()
        probe.assert_not_called()
    assert not monitor.is_abnormal()
