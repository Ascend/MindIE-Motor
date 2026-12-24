# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Native vLLM generation probe. No business requests or device sampling."""

import asyncio
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass
from time import monotonic

import httpx

from motor.common.http.http_client import AsyncSafeHTTPSClient
from motor.common.logger import get_logger
from motor.common.utils.net import format_address
from motor.config.tls_config import TLSConfig

logger = get_logger(__name__)
_PROBE_INTERVAL_SECONDS = 3
_LOG_EVERY_N_PROBES = 60
_SCALING_GRACE_SECONDS = 30.0


class _EngineSleeping(RuntimeError):
    """vLLM intentionally paused generation."""


class _EngineScaling(RuntimeError):
    """vLLM temporarily blocks generation during Elastic EP scaling."""


class _GenerationProbeUnsupported(RuntimeError):
    """The engine does not support GET /health_generate."""


@dataclass(frozen=True)
class NativeGenerationSpec:
    instance_id: int
    endpoint_id: int
    host: str
    port: int
    tls_config: TLSConfig | None
    max_failure_count: int
    request_timeout_seconds: float
    timeout_grace_seconds: float


class NativeGenerationMonitor:
    """Run one cancellable probe at a time, outside the heartbeat thread."""

    def __init__(self, spec: NativeGenerationSpec) -> None:
        self.spec = spec
        self.paused_until = 0.0
        self._lock = threading.Lock()
        self._abnormal = threading.Event()
        self._thread: threading.Thread | None = None
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._warmup_timeout_grace_deadline: float | None = None
        self._scaling_grace_deadline: float | None = None

    def is_abnormal(self) -> bool:
        return self._abnormal.is_set() and monotonic() >= self.paused_until

    def start(self) -> bool:
        with self._lock:
            if self._stopped or self._thread is not None:
                return False
            try:
                thread = threading.Thread(
                    target=self._run, name=f"health_generate_{self.spec.endpoint_id}", daemon=True
                )
                thread.start()
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Cannot start generation monitor for endpoint %s: %s", self.spec.endpoint_id, exc)
                self._stopped = True
                return False
            self._thread = thread
            return True

    def cancel(self) -> None:
        """Request cancellation without delaying the process death report."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            if self._task is not None:
                self._task.get_loop().call_soon_threadsafe(self._task.cancel)

    def stop(self) -> None:
        self.cancel()
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                logger.warning("Generation monitor still stopping for endpoint %s", self.spec.endpoint_id)

    def _run(self) -> None:
        try:
            asyncio.run(self._run_probe_loop())
        except asyncio.CancelledError:
            pass
        except Exception:  # pylint: disable=broad-except
            logger.exception("Generation monitor failed for endpoint %s", self.spec.endpoint_id)
            self._abnormal.set()

    def _should_ignore_warmup_timeout(self) -> bool:
        """Start the warmup grace period on the first timeout. Successful probes do not reset it."""
        now = monotonic()
        if self._warmup_timeout_grace_deadline is None:
            self._warmup_timeout_grace_deadline = now + self.spec.timeout_grace_seconds
        return now < self._warmup_timeout_grace_deadline

    def _should_ignore_scaling(self) -> bool:
        """Bound the scaling window until the next successful probe."""
        now = monotonic()
        if self._scaling_grace_deadline is None:
            self._scaling_grace_deadline = now + _SCALING_GRACE_SECONDS
        return now < self._scaling_grace_deadline

    async def _run_probe_loop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._task = asyncio.current_task()
        spec = self.spec
        try:
            async with AsyncExitStack() as stack:
                try:
                    client_context = AsyncSafeHTTPSClient.create_client(
                        address=format_address(spec.host, spec.port), tls_config=spec.tls_config
                    )
                    client = await stack.enter_async_context(client_context)
                except Exception as exc:  # pylint: disable=broad-except
                    logger.warning("Cannot initialize generation client for endpoint %s: %s", spec.endpoint_id, exc)
                    return
                consecutive_failures = 0
                probe_count = 0
                while True:
                    started_at = monotonic()
                    if started_at < self.paused_until:
                        await asyncio.sleep(_PROBE_INTERVAL_SECONDS)
                        continue
                    probe_count += 1
                    probe_issue = None
                    log_probe = logger.info
                    try:
                        await self._probe(client, spec.request_timeout_seconds)
                        self._scaling_grace_deadline = None
                        consecutive_failures = 0
                        self._abnormal.clear()
                    except _GenerationProbeUnsupported as exc:
                        self._abnormal.clear()
                        logger.warning(
                            "Stopping generation checks for endpoint %s: %s. Heartbeats continue.",
                            spec.endpoint_id,
                            exc,
                        )
                        return
                    except Exception as exc:  # pylint: disable=broad-except
                        is_first_timeout = self._warmup_timeout_grace_deadline is None
                        if started_at < self.paused_until:
                            probe_issue = f"Ignoring probe during scale-down: {exc}"
                        elif isinstance(exc, _EngineSleeping):
                            consecutive_failures = 0
                            probe_issue = str(exc)
                        elif isinstance(exc, _EngineScaling) and self._should_ignore_scaling():
                            probe_issue = str(exc)
                        elif isinstance(exc, httpx.TimeoutException) and self._should_ignore_warmup_timeout():
                            if is_first_timeout:
                                log_probe = logger.warning
                                probe_issue = (
                                    f"First timeout, starting {spec.timeout_grace_seconds:g}s grace period: {exc}"
                                )
                            else:
                                probe_issue = f"Ignoring timeout during grace period: {exc}"
                        else:
                            consecutive_failures += 1
                            log_probe = logger.warning
                            probe_issue = (
                                f"Failed (count={consecutive_failures}, limit={spec.max_failure_count}): {exc}"
                            )

                    if probe_count % _LOG_EVERY_N_PROBES == 0 or probe_issue is not None:
                        log_probe(
                            "GET /health_generate probe #%s for endpoint %s: %s",
                            probe_count,
                            spec.endpoint_id,
                            probe_issue or "HTTP 200",
                        )
                    if consecutive_failures and consecutive_failures >= spec.max_failure_count:
                        # Keep probing so a surviving rank can recover without an engine restart.
                        self._abnormal.set()
                    await asyncio.sleep(_PROBE_INTERVAL_SECONDS)
        finally:
            with self._lock:
                self._task = None

    @staticmethod
    async def _probe(client: httpx.AsyncClient, probe_timeout_seconds: float) -> None:
        """Return only on HTTP 200 and signal all other outcomes with exceptions."""
        response = await client.get(
            "/health_generate", params={"timeout_s": probe_timeout_seconds}, timeout=probe_timeout_seconds + 1.0
        )
        if response.status_code in (408, 504):
            raise httpx.ReadTimeout(f"HTTP {response.status_code}", request=response.request)
        if response.status_code == 503:
            try:
                body = response.json()
            except ValueError:
                body = None
            reason = body.get("reason") if isinstance(body, dict) else None
            if reason == "probe_timeout":
                raise httpx.ReadTimeout("vLLM probe_timeout", request=response.request)
            if reason == "sleeping":
                raise _EngineSleeping("HTTP 503: sleeping")
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, str) and "currently scaling" in error.lower():
                raise _EngineScaling("HTTP 503: currently scaling")
        if response.status_code in (404, 405):
            raise _GenerationProbeUnsupported(f"GET /health_generate returned HTTP {response.status_code}")
        response.raise_for_status()
        if response.status_code != 200:
            raise RuntimeError(f"Unexpected /health_generate status: {response.status_code}")
