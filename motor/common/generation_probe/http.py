# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.


"""HTTP probes for /health and vLLM /health_generate."""

import asyncio
import json
from contextlib import suppress

import httpx

from motor.common.generation_probe.base import GenerationProbe, GenerationResult, ProbeStatus


class HealthProbe(GenerationProbe):
    """Check /health on engines exposing a single readiness endpoint."""

    def __init__(self, timeout: httpx.Timeout | float) -> None:
        self._timeout = timeout

    async def probe(self, client: httpx.AsyncClient, origin: str = "") -> GenerationResult:
        async with client.stream("GET", f"{origin}/health", timeout=self._timeout) as response:
            status = ProbeStatus.OK if response.status_code == 200 else ProbeStatus.ERROR
            return GenerationResult(status, f"HTTP {response.status_code}")


async def _read_body(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > 4096:
            return b""
        body.extend(chunk)
    return bytes(body)


_HTTP_STATUS = {
    200: ProbeStatus.OK,
    404: ProbeStatus.UNSUPPORTED,
    405: ProbeStatus.UNSUPPORTED,
    408: ProbeStatus.UPSTREAM_TIMEOUT,
    504: ProbeStatus.UPSTREAM_TIMEOUT,
}
_REASONS = {
    "engine_dead": ProbeStatus.DEAD,
    "sleeping": ProbeStatus.SLEEPING,
    "scaling": ProbeStatus.SCALING,
    "probe_timeout": ProbeStatus.TIMEOUT,
}


class VllmGenerationProbe(GenerationProbe):
    """Optionally bound body reads to 4 KiB and drain healthy responses for keep-alive."""

    def __init__(self, timeout_s: float, timeout: httpx.Timeout | float, *, body_timeout: float | None = None) -> None:
        self._timeout_s = timeout_s
        self._timeout = timeout
        self._body_timeout = body_timeout

    async def probe(self, client: httpx.AsyncClient, origin: str = "") -> GenerationResult:
        async with client.stream(
            "GET", f"{origin}/health_generate", params={"timeout_s": self._timeout_s}, timeout=self._timeout
        ) as response:
            if self._body_timeout is None:
                await response.aread()
            elif response.status_code == 200:
                # A missing body cannot invalidate an already healthy status.
                with suppress(asyncio.TimeoutError, httpx.HTTPError):
                    await asyncio.wait_for(_read_body(response), self._body_timeout)
            if response.status_code != 503:
                return GenerationResult(
                    _HTTP_STATUS.get(response.status_code, ProbeStatus.ERROR), f"HTTP {response.status_code}"
                )
            raw = (
                response.content
                if self._body_timeout is None
                else await asyncio.wait_for(_read_body(response), self._body_timeout)
            )
            try:
                payload = json.loads(raw)
            except ValueError:
                return GenerationResult(ProbeStatus.ERROR, "HTTP 503")
            if not isinstance(payload, dict):
                return GenerationResult(ProbeStatus.ERROR, "HTTP 503")
            reason, error = payload.get("reason"), payload.get("error")
            reason = reason if isinstance(reason, str) else ""
            error = error if isinstance(error, str) else ""
            if not reason and "currently scaling" in error.lower():
                reason = "scaling"
            return GenerationResult(
                _REASONS.get(reason, ProbeStatus.ERROR), f"HTTP 503: {reason[:128]} {error[:128]}".rstrip()
            )
