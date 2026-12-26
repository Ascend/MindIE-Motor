# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Unit tests for the Controller management APIs that drive rolling upgrades."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fastapi import HTTPException
from fastapi.testclient import TestClient

import motor.controller.api_server.controller_api as controller_api
from motor.common.resources import InsStatus
from motor.config.controller import ControllerConfig


def _instance(status=InsStatus.ACTIVE, pods=("10.0.0.11",)):
    instance = MagicMock()
    instance.status = status
    instance.engine_type = "vllm"
    instance.get_node_managers.return_value = [SimpleNamespace(pod_ip=ip) for ip in pods]
    instance.endpoints.get.return_value = {}
    return instance


def _client(monkeypatch, instance, pusher=None):
    manager = MagicMock()
    manager.get_instance.return_value = instance
    monkeypatch.setattr(controller_api, "InstanceManager", lambda: manager)
    config = ControllerConfig()
    config.standby_config = MagicMock()
    api = controller_api.ControllerAPI(config, {"EventPusher": pusher or MagicMock()})
    return TestClient(api.app), api


def _async(value):
    async def coro():
        return value

    return coro()


async def test_check_instance_rejects_invalid_id_and_reports_existence(monkeypatch):
    client, api = _client(monkeypatch, _instance())

    assert (await api._check_instance(_req({"instance_id": "7"})))["error"] == "Invalid instance_id"
    monkeypatch.setattr(
        controller_api,
        "InstanceManager",
        lambda: SimpleNamespace(get_instance=lambda iid: MagicMock() if iid == 7 else None),
    )
    assert (await api._check_instance(_req({"instance_id": 7})))["exists"] is True
    assert (await api._check_instance(_req({"instance_id": 8})))["exists"] is False


def _req(payload):
    request = MagicMock()
    request.json = lambda: _async(payload)
    return request


@pytest.mark.parametrize(
    "method,endpoint",
    [("POST", "quiesce"), ("POST", "release"), ("POST", "resume"), ("GET", "resume"), ("GET", "drain-status")],
)
def test_upgrade_api_rejects_standby_controller(monkeypatch, method, endpoint):
    client, api = _client(monkeypatch, None)
    api.enable_master_standby = True
    standby = MagicMock()
    standby.is_initialized.return_value = True
    standby.return_value.is_master.return_value = False
    monkeypatch.setattr(controller_api, "StandbyManager", standby)

    response = client.request(method, f"/controller/instances/7/{endpoint}", json={})

    assert response.status_code == 503
    assert not api._resume_tasks


@pytest.mark.parametrize("master_standby", [False, True])
def test_upgrade_api_allows_serving_controller(monkeypatch, master_standby):
    client, api = _client(monkeypatch, _instance(InsStatus.PAUSED))
    api.enable_master_standby = master_standby
    standby = MagicMock()
    standby.is_initialized.return_value = True
    standby.return_value.is_master.return_value = master_standby
    monkeypatch.setattr(controller_api, "StandbyManager", standby)

    assert client.post("/controller/instances/7/quiesce", json={}).status_code == 200


def test_release_requires_matching_paused_registration(monkeypatch):
    client, _ = _client(monkeypatch, _instance(InsStatus.PAUSED))
    release = MagicMock(return_value=False)
    monkeypatch.setattr(controller_api.InstanceManager(), "release_paused_instance", release)

    assert client.post("/controller/instances/7/release", json={}).status_code == 400
    assert client.post("/controller/instances/7/release", json={"job_name": "d0"}).status_code == 409
    release.return_value = True
    assert client.post("/controller/instances/7/release", json={"job_name": "d0"}).status_code == 200
    release.assert_called_with(7, "d0")


def test_quiesce_returns_404_for_unknown_instance(monkeypatch):
    client, _ = _client(monkeypatch, None)

    assert client.post("/controller/instances/7/quiesce", json={}).status_code == 404


def test_quiesce_pauses_node_managers_and_confirms_controller(monkeypatch):
    client, _ = _client(monkeypatch, _instance())
    paused = []
    monkeypatch.setattr(
        controller_api.NodeManagerApiClient, "set_paused", lambda nm, flag: paused.append((nm.pod_ip, flag)) or True
    )
    monkeypatch.setattr(
        controller_api.ControllerAPI, "_wait_instance_status", staticmethod(lambda *_a, **_k: _async(True))
    )

    body = client.post("/controller/instances/7/quiesce", json={"timeout_sec": 30}).json()

    assert body["data"]["state"] == "paused" and paused == [("10.0.0.11", True)]


def test_quiesce_resumes_node_managers_when_pause_fails(monkeypatch):
    client, _ = _client(monkeypatch, _instance(pods=("10.0.0.11", "10.0.0.12")))
    calls = []
    monkeypatch.setattr(
        controller_api.NodeManagerApiClient,
        "set_paused",
        lambda nm, flag: calls.append((nm.pod_ip, flag)) or (nm.pod_ip != "10.0.0.12" or not flag),
    )

    assert client.post("/controller/instances/7/quiesce", json={}).status_code == 502
    assert calls[-1] == ("10.0.0.12", False)


def test_quiesce_returns_504_when_pause_is_not_confirmed(monkeypatch):
    client, _ = _client(monkeypatch, _instance())
    resumed = []
    monkeypatch.setattr(
        controller_api.NodeManagerApiClient, "set_paused", lambda nm, flag: resumed.append((nm.pod_ip, flag)) or True
    )
    monkeypatch.setattr(
        controller_api.ControllerAPI, "_wait_instance_status", staticmethod(lambda *_a, **_k: _async(False))
    )

    assert client.post("/controller/instances/7/quiesce", json={}).status_code == 504
    assert ("10.0.0.11", False) in resumed


def test_drain_status_returns_404_and_502_paths(monkeypatch):
    client, _ = _client(monkeypatch, None)
    assert client.get("/controller/instances/7/drain-status").status_code == 404

    client, _ = _client(monkeypatch, _instance())
    monkeypatch.setattr(
        controller_api.NodeManagerApiClient,
        "query_drain_status",
        lambda *_a, **_k: {"metrics_available": False, "engines": [], "waiting": 0, "running": 0},
    )
    assert client.get("/controller/instances/7/drain-status").status_code == 502


def test_drain_status_sums_metrics_across_node_managers(monkeypatch):
    client, _ = _client(monkeypatch, _instance(pods=("10.0.0.11", "10.0.0.12")))
    responses = {
        "10.0.0.11": {"metrics_available": True, "waiting": 2, "running": 1, "engines": [{"waiting": 2, "running": 1}]},
        "10.0.0.12": {"metrics_available": True, "waiting": 1, "running": 3, "engines": [{"waiting": 1, "running": 3}]},
    }
    monkeypatch.setattr(
        controller_api.NodeManagerApiClient, "query_drain_status", lambda nm, *_a, **_k: responses[nm.pod_ip]
    )

    body = client.get("/controller/instances/7/drain-status").json()

    assert (body["waiting"], body["running"], body["request_count"], body["drained"]) == (3, 4, 7, False)
    assert body["pool"] == "active"


def test_resume_returns_404_and_starts_a_task(monkeypatch):
    client, _ = _client(monkeypatch, None)
    assert client.post("/controller/instances/7/resume").status_code == 404

    client, api = _client(monkeypatch, _instance())

    async def slow(_iid):
        await asyncio.sleep(3600)

    monkeypatch.setattr(controller_api.ControllerAPI, "_restore_instance_admission", staticmethod(slow))
    response = client.post("/controller/instances/7/resume")

    assert response.status_code == 202 and response.json()["data"]["state"] == "recovering"


def test_resume_status_reports_idle_active_and_reraises_errors(monkeypatch):
    api = controller_api.ControllerAPI(ControllerConfig(), {"EventPusher": MagicMock()})
    assert api._resume_tasks == {}

    async def finish(_iid):
        return None

    async def fail(_iid):
        raise HTTPException(status_code=502, detail="Failed to resume every NodeManager")

    loop = asyncio.new_event_loop()
    try:
        api._resume_tasks[7] = loop.create_task(finish(7))
        loop.run_until_complete(asyncio.sleep(0))
        assert TestClient(api.app).get("/controller/instances/7/resume").json()["data"]["state"] == "active"

        api._resume_tasks[8] = loop.create_task(fail(8))
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()

    assert TestClient(api.app).get("/controller/instances/8/resume").status_code == 502


async def test_resume_timeout_is_reported_and_can_be_retried(monkeypatch):
    _, api = _client(monkeypatch, _instance())
    monkeypatch.setattr(controller_api, "_RESUME_TASK_TIMEOUT_SECONDS", 0.02)
    cancelled = asyncio.Event()

    async def blocked(_iid):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(api, "_restore_instance_admission", blocked)
    await api._resume_instance(7)
    await asyncio.wait_for(asyncio.shield(api._resume_tasks[7]), timeout=1)

    assert cancelled.is_set()
    with pytest.raises(HTTPException, match="did not resume") as error:
        await api._get_resume_status(7)
    assert error.value.status_code == 504
    failed_task = api._resume_tasks[7]
    with pytest.raises(HTTPException, match="did not resume"):
        await api._get_resume_status(7)

    monkeypatch.setattr(api, "_restore_instance_admission", lambda _iid: _async(None))
    await api._resume_instance(7)
    await asyncio.wait_for(asyncio.shield(api._resume_tasks[7]), timeout=1)
    api._expire_resume_result(7, failed_task)
    for _ in range(2):
        assert (await api._get_resume_status(7))["data"]["state"] == "active"


async def test_resume_result_expires_without_reading_it(monkeypatch):
    _, api = _client(monkeypatch, _instance())
    monkeypatch.setattr(controller_api, "_RESUME_RESULT_TTL_SECONDS", 0)
    monkeypatch.setattr(api, "_restore_instance_admission", lambda _iid: _async(None))
    await api._resume_instance(7)
    await api._resume_tasks[7]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert (await api._get_resume_status(7))["data"]["state"] == "idle"


def test_quiesce_already_paused_is_idempotent(monkeypatch):
    client, _ = _client(monkeypatch, _instance(status=InsStatus.PAUSED))
    pause = MagicMock()
    monkeypatch.setattr(controller_api.NodeManagerApiClient, "set_paused", pause)

    assert client.post("/controller/instances/7/quiesce", json={}).json()["data"]["state"] == "paused"
    pause.assert_not_called()


@pytest.mark.parametrize("timeout", [0, -1, "nan", "inf", None])
def test_quiesce_rejects_invalid_timeout(monkeypatch, timeout):
    client, _ = _client(monkeypatch, _instance())
    set_paused = MagicMock()
    monkeypatch.setattr(controller_api.NodeManagerApiClient, "set_paused", set_paused)

    assert client.post("/controller/instances/7/quiesce", json={"timeout_sec": timeout}).status_code == 400
    set_paused.assert_not_called()


def test_drain_status_reports_drained_when_every_endpoint_is_idle(monkeypatch):
    client, _ = _client(monkeypatch, _instance())
    monkeypatch.setattr(
        controller_api.NodeManagerApiClient,
        "query_drain_status",
        lambda *_a, **_k: {
            "metrics_available": True,
            "waiting": 0,
            "running": 0,
            "engines": [{"waiting": 0, "running": 0}],
        },
    )

    body = client.get("/controller/instances/7/drain-status").json()

    assert (body["request_count"], body["drained"]) == (0, True)


def test_drain_status_skips_only_confirmed_headless_nodes(monkeypatch):
    instance = _instance(InsStatus.PAUSED, pods=("10.0.0.11", "10.0.0.12"))
    instance.endpoints = {
        "10.0.0.11": {1: SimpleNamespace(headless=False, ip="10.0.0.11", business_port=8000)},
        "10.0.0.12": {2: SimpleNamespace(headless=True)},
    }
    client, _ = _client(monkeypatch, instance)
    query = MagicMock(return_value={"metrics_available": True, "waiting": 0, "running": 0, "engines": [{"running": 0}]})
    monkeypatch.setattr(controller_api.NodeManagerApiClient, "query_drain_status", query)

    assert client.get("/controller/instances/7/drain-status").json()["drained"] is True
    query.assert_called_once()
    assert query.call_args.args[0].pod_ip == "10.0.0.11"

    del instance.endpoints["10.0.0.12"]
    query.side_effect = [query.return_value, {"metrics_available": True, "engines": []}]
    assert client.get("/controller/instances/7/drain-status").status_code == 502


async def test_resume_retries_failed_coordinator_registration(monkeypatch):
    pusher = MagicMock()
    pusher.register_missing_serving_instance.side_effect = [False, True]
    _, api = _client(monkeypatch, _instance(), pusher)
    query = MagicMock(side_effect=[None, None, "available"])
    monkeypatch.setattr(controller_api.CoordinatorApiClient, "query_instance_pool", query)
    monkeypatch.setattr(controller_api.asyncio, "sleep", lambda _: _async(None))

    await api._restore_instance_admission(7)

    assert pusher.register_missing_serving_instance.call_count == 2


def test_query_instance_pool_reuses_instances_api(monkeypatch):
    from motor.controller.api_client import coordinator_api_client

    client = MagicMock()
    client.__enter__.return_value = client
    client.get.return_value = {"instances": [{"id": 7, "pool": "paused"}]}
    monkeypatch.setattr(coordinator_api_client, "SafeHTTPSClient", MagicMock(return_value=client))
    monkeypatch.setattr(coordinator_api_client.CoordinatorApiClient, "_generate_client_args", lambda: {})
    assert coordinator_api_client.CoordinatorApiClient.query_instance_pool(7) == "paused"
    assert coordinator_api_client.CoordinatorApiClient.query_instance_pool(8) is None
    client.get.assert_called_with("/instances")
