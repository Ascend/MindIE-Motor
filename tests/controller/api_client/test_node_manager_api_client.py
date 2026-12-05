# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Tests for the Controller -> NodeManager client (engine restart dispatch)."""

from unittest.mock import MagicMock, patch

import pytest
import requests
from motor.common.resources.instance import NodeManagerInfo
from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient, NodeManagerStopStatus

# pylint: disable=redefined-outer-name


@pytest.fixture
def node_mgr():
    return NodeManagerInfo(pod_ip="10.0.0.1", port="8080")


@pytest.fixture
def mock_http_client():
    with patch("motor.controller.api_client.node_manager_api_client.SafeHTTPSClient") as mock_cls:
        mock_client = MagicMock()
        mock_cls.return_value = mock_client
        yield mock_client


def test_readiness_probe_respects_timeout_and_releases_client(node_mgr):
    with patch("motor.controller.api_client.node_manager_api_client.SafeHTTPSClient") as client:
        client.return_value.__enter__.return_value.get.return_value = {"status": False}
        assert NodeManagerApiClient.query_status(node_mgr, timeout=0.5) == {"status": False}
    assert client.call_args.kwargs["timeout"] == 0.5
    client.return_value.__exit__.assert_called_once()


def test_restart_engine_posts_restart(node_mgr, mock_http_client):
    assert NodeManagerApiClient.restart_engine(node_mgr, action="restart", instance_id=7) is True
    posted = mock_http_client.post.call_args
    assert posted.args[0] == "/node-manager/engine-restart"
    assert posted.kwargs["data"] == {"action": "restart", "instance_id": 7}


def test_restart_engine_abort_payload(node_mgr, mock_http_client):
    assert NodeManagerApiClient.restart_engine(node_mgr, action="abort") is True
    posted = mock_http_client.post.call_args
    assert posted.kwargs["data"] == {"action": "abort"}


def test_restart_engine_failure_returns_false(node_mgr, mock_http_client):
    mock_http_client.post.side_effect = RuntimeError("unreachable")
    assert NodeManagerApiClient.restart_engine(node_mgr, action="restart", instance_id=7) is False


def test_restart_engine_client_construction_failure_returns_false(node_mgr):
    """A SafeHTTPSClient construction failure must not raise UnboundLocalError in close()."""
    with patch(
        "motor.controller.api_client.node_manager_api_client.SafeHTTPSClient",
        side_effect=RuntimeError("tls config invalid"),
    ):
        assert NodeManagerApiClient.restart_engine(node_mgr, action="restart") is False


def test_engine_ft_proxy_contract_carries_explicit_endpoint_ids(node_mgr, mock_http_client):
    mock_http_client.post.return_value = {"0": {"status": "unhealthy"}}

    result = NodeManagerApiClient.query_engine_ft_entries(node_mgr, [0], 3)
    assert result == {0: {"status": "unhealthy"}}
    assert mock_http_client.post.call_args.kwargs["data"] == {"endpoint_ids": [0]}

    NodeManagerApiClient.apply_engine_ft_instructions(
        node_mgr, [0], "scale_down", {"removed_dp_ranks": [1]}, "request", 3
    )
    assert mock_http_client.post.call_args.kwargs["data"]["endpoint_ids"] == [0]


@pytest.mark.parametrize(
    "commit,path,payload",
    [
        (
            True,
            "/node-manager/fault-tolerance/finalize",
            {"request_id": "request", "retired_endpoint_ids": [1], "commit": True, "dp_master_rank": 2},
        ),
        (
            False,
            "/node-manager/fault-tolerance/finalize",
            {"request_id": "request", "retired_endpoint_ids": [], "commit": False, "dp_master_rank": None},
        ),
    ],
)
def test_finalize_engine_ft_contract(node_mgr, mock_http_client, commit, path, payload):
    NodeManagerApiClient.finalize_engine_ft(
        node_mgr, "request", payload["retired_endpoint_ids"], commit, 2 if commit else None, 3
    )
    assert mock_http_client.post.call_args.args[0] == path
    assert mock_http_client.post.call_args.kwargs["data"] == payload


def test_guard_engine_ft_contract(node_mgr, mock_http_client):
    NodeManagerApiClient.guard_engine_ft(node_mgr, "request", 45, 3)
    assert mock_http_client.post.call_args.args[0] == "/node-manager/fault-tolerance/guard"
    assert mock_http_client.post.call_args.kwargs["data"] == {"request_id": "request", "lease_sec": 45}


def test_stop_addresses_the_verified_pod_uid(node_mgr, mock_http_client):
    from motor.controller.fault_tolerance.kv_migration_service import stop_original_member

    mock_http_client.__enter__.return_value = mock_http_client
    node_mgr.pod_uid = "survivor-uid"
    assert stop_original_member(node_mgr)
    mock_http_client.post.assert_called_once_with("/node-manager/migration/stop", data={"source_uid": "survivor-uid"})


def test_stop_timeout_returns_false(node_mgr, mock_http_client):
    """Stop timeout is unreachable, not a dispatch exception to retry as ERROR."""
    mock_http_client.post.side_effect = requests.exceptions.ReadTimeout("read timeout=5")
    assert NodeManagerApiClient.stop(node_mgr) is False
    mock_http_client.post.side_effect = requests.exceptions.ReadTimeout("read timeout=5")
    assert NodeManagerApiClient.stop_status(node_mgr) == NodeManagerStopStatus.UNREACHABLE


def test_stop_http_error_is_failed_not_unreachable(node_mgr, mock_http_client):
    """NM still reachable but rejecting stop must not look like already-exiting."""
    mock_http_client.post.side_effect = RuntimeError("http response error 500, boom")
    assert NodeManagerApiClient.stop_status(node_mgr) == NodeManagerStopStatus.FAILED
    assert NodeManagerApiClient.stop(node_mgr) is False


def test_apply_fault_tolerance_posts_payload(node_mgr, mock_http_client):
    payload = {"instruction": "retry", "params": {"engine_id": 1}}
    assert NodeManagerApiClient.apply_fault_tolerance(node_mgr, payload) is True
    posted = mock_http_client.post.call_args
    assert posted.args[0] == "/node-manager/fault-tolerance/apply"
    assert posted.kwargs["data"] == payload


def test_apply_fault_tolerance_failure_returns_false(node_mgr, mock_http_client):
    mock_http_client.post.side_effect = RuntimeError("unreachable")
    assert NodeManagerApiClient.apply_fault_tolerance(node_mgr, {"instruction": "retry"}) is False


def test_query_fault_tolerance_status_returns_payload(node_mgr, mock_http_client):
    mock_http_client.get.return_value = {"engines": [{"engine_id": 1, "engines": [{"status": "unhealthy"}]}]}
    payload = NodeManagerApiClient.query_fault_tolerance_status(node_mgr)
    assert payload["engines"][0]["engine_id"] == 1
    mock_http_client.get.assert_called_once_with("/node-manager/fault-tolerance/status")


def test_query_fault_tolerance_status_failure_returns_empty(node_mgr, mock_http_client):
    mock_http_client.get.side_effect = RuntimeError("unreachable")
    assert NodeManagerApiClient.query_fault_tolerance_status(node_mgr) == {}


@pytest.mark.parametrize("entries", [[], [{"engine_id": 0, "success": False}], [{"success": True}, {"success": False}]])
def test_apply_recovery_instruction_rejects_partial_engine_acknowledgements(node_mgr, mock_http_client, entries):
    mock_http_client.post.return_value = {"engines": entries}
    assert not NodeManagerApiClient.apply_fault_tolerance(node_mgr, {"instruction": "retry"})
