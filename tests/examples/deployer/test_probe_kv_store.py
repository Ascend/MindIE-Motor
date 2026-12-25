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
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from examples.deployer.probe import probe


@pytest.mark.parametrize("probe_name", ["startupProbe", "livenessProbe", "readinessProbe"])
def test_kv_store_timeout_leaves_room_for_process_startup(probe_name):
    template = Path(probe.__file__).parents[1] / "yaml_template" / "kv_cache_store_template.yaml"
    documents = yaml.safe_load_all(template.read_text(encoding="utf-8"))
    deployment = next(doc for doc in documents if doc["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert probe.KV_STORE_HTTP_TIMEOUT < container[probe_name]["timeoutSeconds"]


@pytest.mark.parametrize("status", [200, 503, 404])
def test_liveness_only_falls_back_on_404(monkeypatch, status):
    request = AsyncMock(side_effect=[httpx.Response(status), httpx.Response(200, text="OK")])
    monkeypatch.setattr(httpx.AsyncClient, "get", request)
    assert probe.probe_kv_store("localhost", 8080, {}, "liveness") is (status != 503)
    paths = [call.args[0] for call in request.await_args_list]
    assert paths == (["/livez", "/health"] if status == 404 else ["/livez"])


@pytest.mark.parametrize("probe_type", ["startup", "readiness"])
@pytest.mark.parametrize(
    "body,expected",
    [
        ("OK", True),
        ('{"status":"ok","service_ready":true,"role":"unknown"}', True),
        ('{"status":"ok","service_ready":false}', False),
        ('{"status":"ok"}', False),
        ('{"success":false}', False),
        ("invalid", False),
    ],
)
def test_health_checks_body(monkeypatch, probe_type, body, expected):
    request = AsyncMock(return_value=httpx.Response(200, text=body))
    monkeypatch.setattr(httpx.AsyncClient, "get", request)
    assert probe.probe_kv_store("localhost", 8080, {}, probe_type) is expected
    request.assert_awaited_once_with("/health")


def test_standby_can_start_but_is_not_ready(monkeypatch):
    body = {"status": "ok", "service_ready": True, "role": "standby", "ha_state": "standby"}
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=httpx.Response(200, json=body)))
    assert probe.probe_kv_store("localhost", 8080, {}, "startup")
    assert not probe.probe_kv_store("localhost", 8080, {}, "readiness")


@pytest.mark.parametrize("fallback", [False, True])
def test_probe_interrupts_slow_response(monkeypatch, fallback):
    async def slow_get(self, path):
        if fallback and path == "/livez":
            return httpx.Response(404)
        await asyncio.sleep(0.2)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "get", slow_get)
    assert not probe.probe_kv_store("localhost", 8080, {}, "liveness", timeout=0.05)
