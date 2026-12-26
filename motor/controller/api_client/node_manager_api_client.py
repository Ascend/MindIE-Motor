# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from enum import Enum
from typing import Any

import requests

from motor.common.http.http_client import SafeHTTPSClient
from motor.common.logger import get_logger
from motor.common.resources import NodeManagerInfo, PDRole, StartCmdMsg
from motor.common.utils.net import format_address
from motor.config.controller import ControllerConfig

logger = get_logger(__name__)


class NodeManagerStopStatus(str, Enum):
    """Outcome of POST ``/node-manager/stop``."""

    OK = "ok"
    UNREACHABLE = "unreachable"
    FAILED = "failed"


def _is_node_manager_unreachable(exc: BaseException) -> bool:
    """True when stop/start failed because the NodeManager is already gone."""
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    text = str(exc).lower()
    return any(token in text for token in ("timed out", "connection refused", "failed to establish a new connection"))


class NodeManagerApiClient:
    tls_config = ControllerConfig.from_json().mgmt_tls_config

    @classmethod
    def migration_request(
        cls, node_mgr: NodeManagerInfo, action: str, payload: dict | None = None, *, timeout: float = 12
    ) -> dict:
        with SafeHTTPSClient(**cls._generate_client_args(node_mgr), timeout=timeout) as client:
            path = "/node-manager/migration/" + action
            if action in ("inventory", "status"):
                return client.get(path, params=payload)
            return client.post(path, data=payload)

    @staticmethod
    def send_start_command(node_mgr: NodeManagerInfo, start_cmd_msg: StartCmdMsg) -> bool:
        is_succeed = True
        client = None
        try:
            # For `superpod_id` we need to use `exclude_none` to avoid error,
            # when we use atlas A2 server which doesn't have superpod_id.
            client_args = NodeManagerApiClient._generate_client_args(node_mgr)
            client = SafeHTTPSClient(**client_args)
            client.post(
                "/node-manager/start",
                data=start_cmd_msg.model_dump(exclude_none=True),
            )
            logger.info(
                "Start command sent to node manager %s for instance %s successfully.",
                client_args.get('address', 'unknown'),
                start_cmd_msg.job_name,
            )
        except Exception as e:
            is_succeed = False
            logger.error(
                "Error sending start command to node manager %s for instance %s: %s",
                client_args.get('address', 'unknown'),
                start_cmd_msg.job_name,
                e,
            )
        finally:
            if client is not None:
                client.close()

        return is_succeed

    @classmethod
    def pause(cls, node_mgr: NodeManagerInfo, timeout: float = 10.0) -> dict[str, Any]:
        """POST ``/node-manager/pause`` to mark endpoints PAUSED."""
        with SafeHTTPSClient(**cls._generate_client_args(node_mgr), timeout=timeout) as client:
            return client.post("/node-manager/pause", data={})

    @classmethod
    def drain(cls, node_mgr: NodeManagerInfo, timeout_sec: float) -> dict[str, Any]:
        """POST ``/node-manager/drain`` to wait for active requests to finish."""
        http_timeout = max(10.0, timeout_sec + 10.0)
        with SafeHTTPSClient(**cls._generate_client_args(node_mgr), timeout=http_timeout) as client:
            return client.post("/node-manager/drain", data={"timeout_sec": timeout_sec})

    @classmethod
    def switch_role(
        cls,
        node_mgr: NodeManagerInfo,
        target_role: PDRole,
        target_job_name: str | None = None,
        target_dp_rpc_port: int | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """POST ``/node-manager/switch-role`` to switch role and trigger native re-registration."""
        payload: dict[str, Any] = {"target_role": target_role.value}
        if target_job_name is not None:
            payload["target_job_name"] = target_job_name
        if target_dp_rpc_port is not None:
            payload["target_dp_rpc_port"] = target_dp_rpc_port
        with SafeHTTPSClient(**cls._generate_client_args(node_mgr), timeout=timeout) as client:
            return client.post("/node-manager/switch-role", data=payload)

    @staticmethod
    def stop(node_mgr: NodeManagerInfo) -> bool:
        return NodeManagerApiClient.stop_status(node_mgr) == NodeManagerStopStatus.OK

    @staticmethod
    def set_paused(node_mgr: NodeManagerInfo, paused: bool) -> bool:
        """Pause or resume request admission on one NodeManager."""
        path = "/node-manager/pause" if paused else "/node-manager/resume"
        try:
            with SafeHTTPSClient(**NodeManagerApiClient._generate_client_args(node_mgr)) as client:
                client.post(path, data={})
            return True
        except Exception as error:
            logger.error("Failed to send %s to NodeManager %s: %s", path, node_mgr.pod_ip, error)
            return False

    @staticmethod
    def query_drain_status(node_mgr: NodeManagerInfo) -> dict[str, Any]:
        """Read native engine drain counters from one NodeManager."""
        with SafeHTTPSClient(**NodeManagerApiClient._generate_client_args(node_mgr), timeout=15) as client:
            return client.get("/node-manager/drain-status")

    @staticmethod
    def stop_status(node_mgr: NodeManagerInfo) -> NodeManagerStopStatus:
        """POST ``/node-manager/stop`` and distinguish unreachable from other errors."""
        addr = format_address(node_mgr.pod_ip, node_mgr.port)
        client = None
        try:
            client_args = NodeManagerApiClient._generate_client_args(node_mgr)
            client = SafeHTTPSClient(**client_args)
            client.post("/node-manager/stop", data={})
            logger.info("Stop command sent to node manager %s", addr)
            return NodeManagerStopStatus.OK
        except Exception as e:
            if _is_node_manager_unreachable(e):
                logger.warning(
                    "NodeManager already unreachable for stop, treating as exiting. address=%s, error=%s",
                    addr,
                    e,
                )
                return NodeManagerStopStatus.UNREACHABLE
            logger.error("Error sending stop command to node manager %s: %s", addr, e)
            return NodeManagerStopStatus.FAILED
        finally:
            if client is not None:
                client.close()

    @staticmethod
    def restart_engine(node_mgr: NodeManagerInfo, action: str = "restart", instance_id: int | None = None) -> bool:
        """Dispatch the engine relaunch (or its abort) to a NodeManager.

        ``action="restart"``: kill and re-pull all engines without restarting
        the container. ``action="abort"``: resume the NodeManager's heartbeat arbitration. Returns False when the NodeManager is
        unreachable or rejects the request.

        A 409 (relaunch already in progress on that NodeManager) counts as
        success: the work is being done there — treating it as a dispatch
        failure would retry and then wrongly escalate to container restart
        while the engines are actually being relaunched.
        """
        is_succeed = True
        addr = format_address(node_mgr.pod_ip, node_mgr.port)
        data = {"action": action}
        if instance_id is not None:
            data["instance_id"] = instance_id
        client = None
        try:
            client_args = NodeManagerApiClient._generate_client_args(node_mgr)
            client = SafeHTTPSClient(**client_args)
            client.post("/node-manager/engine-restart", data=data)
            logger.info("Engine restart command (%s) sent to node manager %s", action, addr)
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 409:
                logger.info(
                    "Engine relaunch already in progress on node manager %s (409), treating as dispatched", addr
                )
            else:
                is_succeed = False
                logger.error("Error sending engine restart command (%s) to node manager %s: %s", action, addr, e)
        except Exception as e:
            is_succeed = False
            logger.error("Error sending engine restart command (%s) to node manager %s: %s", action, addr, e)
        finally:
            if client is not None:
                client.close()

        return is_succeed

    @staticmethod
    def apply_fault_tolerance(node_mgr: NodeManagerInfo, payload: dict[str, Any]) -> bool:
        """Forward an engine FT instruction to a NodeManager for local vLLM dispatch."""
        is_succeed = True
        addr = format_address(node_mgr.pod_ip, node_mgr.port)
        client = None
        try:
            client_args = NodeManagerApiClient._generate_client_args(node_mgr)
            client = SafeHTTPSClient(**client_args)
            response = client.post("/node-manager/fault-tolerance/apply", data=payload)
            if isinstance(response, dict) and "engines" in response:
                entries = response["engines"]
                if (
                    not isinstance(entries, list)
                    or not entries
                    or not all(isinstance(entry, dict) and entry.get("success") is True for entry in entries)
                ):
                    logger.error("Fault tolerance apply rejected by engines on node manager %s", addr)
                    return False
            logger.info("Fault tolerance apply command sent to node manager %s", addr)
        except (requests.RequestException, RuntimeError) as e:
            is_succeed = False
            logger.error("Error sending fault tolerance apply command to node manager %s: %s", addr, e)
        finally:
            if client is not None:
                client.close()

        return is_succeed

    @staticmethod
    def query_fault_tolerance_status(node_mgr: NodeManagerInfo) -> dict[str, Any]:
        """GET vLLM FT status for every engine managed by this NodeManager."""
        addr = format_address(node_mgr.pod_ip, node_mgr.port)
        client = None
        try:
            client_args = NodeManagerApiClient._generate_client_args(node_mgr)
            client = SafeHTTPSClient(**client_args)
            response = client.get("/node-manager/fault-tolerance/status")
            if not isinstance(response, dict):
                logger.error(
                    "Unexpected FT status payload type from node manager %s: %s", addr, type(response).__name__
                )
                return {}
            return response
        except (requests.RequestException, RuntimeError) as e:
            logger.error("Error querying fault tolerance status from node manager %s: %s", addr, e)
            return {}
        finally:
            if client is not None:
                client.close()

    @classmethod
    def query_status(cls, node_mgr: NodeManagerInfo, relaxed: bool = False, timeout: float = 5) -> dict[str, Any]:
        """Query the NodeManager's endpoint readiness.

        ``relaxed=True`` (engine-relaunch flow): True when no endpoint is
        ABNORMAL — a freshly relaunched engine is INITIAL (model loading) and
        counts as recovering; the strict mode requires all NORMAL.
        """
        client_args = NodeManagerApiClient._generate_client_args(node_mgr)
        with SafeHTTPSClient(**client_args, timeout=timeout) as client:
            params = {"relaxed": "true"} if relaxed else None
            return client.get("/node-manager/status", params=params)

    @classmethod
    def query_engine_ft_entries(
        cls, node_mgr: NodeManagerInfo, endpoint_ids: list[int], timeout: float
    ) -> dict[int, dict[str, Any]]:
        data = {"endpoint_ids": endpoint_ids}
        response = cls._post_ft(node_mgr, "/node-manager/fault-tolerance/status", data, timeout)
        return {int(endpoint_id): value for endpoint_id, value in response.items()}

    @classmethod
    def apply_engine_ft_instructions(
        cls,
        node_mgr: NodeManagerInfo,
        endpoint_ids: list[int],
        instruction: str,
        params: dict,
        request_id: str,
        timeout: float,
    ) -> dict:
        return cls._post_ft(
            node_mgr,
            "/node-manager/fault-tolerance/apply",
            {
                "endpoint_ids": endpoint_ids,
                "instruction": instruction,
                "params": params,
                "request_id": request_id,
            },
            timeout,
        )

    @classmethod
    def finalize_engine_ft(
        cls,
        node_mgr: NodeManagerInfo,
        request_id: str,
        retired_endpoint_ids: list[int],
        commit: bool,
        dp_master_rank: int | None,
        timeout: float,
    ) -> dict:
        return cls._post_ft(
            node_mgr,
            "/node-manager/fault-tolerance/finalize",
            {
                "request_id": request_id,
                "retired_endpoint_ids": retired_endpoint_ids,
                "commit": commit,
                "dp_master_rank": dp_master_rank,
            },
            timeout,
        )

    @classmethod
    def guard_engine_ft(cls, node_mgr: NodeManagerInfo, request_id: str, lease_sec: float, timeout: float) -> dict:
        data = {"request_id": request_id, "lease_sec": lease_sec}
        return cls._post_ft(node_mgr, "/node-manager/fault-tolerance/guard", data, timeout)

    @classmethod
    def kill_engine_workers(
        cls,
        node_mgr: NodeManagerInfo,
        endpoint_ids: list[int],
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Ask NodeManager to SIGKILL local VLLM::Worker processes only."""
        return cls._post_ft(
            node_mgr,
            "/node-manager/fault-tolerance/kill-workers",
            {"endpoint_ids": list(endpoint_ids)},
            timeout,
        )

    @classmethod
    def _post_ft(cls, node_mgr: NodeManagerInfo, path: str, data: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Post one NodeManager FT request and always close its client."""
        client = SafeHTTPSClient(**cls._generate_client_args(node_mgr), timeout=timeout)
        try:
            return client.post(path, data=data)
        finally:
            client.close()

    @classmethod
    def _generate_client_args(cls, node_mgr: NodeManagerInfo) -> dict[str, str]:
        client_ars = {
            "address": format_address(node_mgr.pod_ip, node_mgr.port),
            "tls_config": cls.tls_config,
        }
        return client_ars
