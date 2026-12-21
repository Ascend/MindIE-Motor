# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
import math
import os
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from motor.common.logger import get_logger
from motor.common.resources import (
    InsStatus,
    PDRole,
    PDSwitchMsg,
    ReadOnlyInstance,
)
from motor.common.utils.env import Env
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.config.controller import ControllerConfig
from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient
from motor.controller.core.instance_manager import InstanceManager

logger = get_logger(__name__)


class PDSwitchBadRequestError(ValueError):
    """Raised when the cluster/deploy config or request cannot satisfy PD switch constraints."""


class PDSwitchConflictError(RuntimeError):
    """Raised when PD switch is already running or the cluster/NodeManagers are not ready."""


class PDSwitchManager(ThreadSafeSingleton):
    """Synchronous orchestrator for manual in-place PD role switches in Docker-only deployments."""

    def __init__(self, config: ControllerConfig | None = None) -> None:
        if hasattr(self, "_initialized"):
            return
        self._config = config or ControllerConfig.from_json()
        self._config_lock = threading.RLock()
        self._switch_lock = threading.Lock()
        self._initialized = True
        logger.info("PDSwitchManager initialized.")

    def update_config(self, config: ControllerConfig) -> None:
        """Update ControllerConfig snapshot when configuration reloads."""
        with self._config_lock:
            self._config = config

    def switch_pd_instances(self, msg: PDSwitchMsg) -> dict[str, Any]:
        """Synchronously execute an in-place PD switch and return per-instance outcomes."""
        if not self._switch_lock.acquire(blocking=False):  # pylint: disable=consider-using-with
            raise PDSwitchConflictError("PD switch is already in progress")

        try:
            selected, target_role, source_pod_num, target_pod_num = self._validate_and_select_targets(msg)
            if not selected or target_role is None:
                return {
                    "status": "succeeded",
                    "message": "Cluster already matches target PD instance counts",
                    "instances": [],
                }

            batch_source_count = target_pod_num // math.gcd(source_pod_num, target_pod_num)
            batches = [selected[i : i + batch_source_count] for i in range(0, len(selected), batch_source_count)]
            if len(batches) == 1:
                results = self._switch_batch(
                    batches[0],
                    target_role,
                    target_pod_num,
                    msg.drain_timeout_sec,
                )
            else:
                with ThreadPoolExecutor(max_workers=len(batches)) as executor:
                    batch_futures = [
                        executor.submit(
                            self._switch_batch,
                            batch,
                            target_role,
                            target_pod_num,
                            msg.drain_timeout_sec,
                        )
                        for batch in batches
                    ]
                    results = [item for future in batch_futures for item in future.result()]

            succeeded_count = sum(1 for item in results if item["success"])
            if succeeded_count == len(results):
                status_str = "succeeded"
            elif succeeded_count == 0:
                status_str = "failed"
            else:
                status_str = "partial_failed"

            return {
                "status": status_str,
                "message": f"PD switch {status_str}: {succeeded_count}/{len(results)} instance(s) switched",
                "instances": results,
            }
        finally:
            self._switch_lock.release()

    def _validate_and_select_targets(self, msg: PDSwitchMsg) -> tuple[list[ReadOnlyInstance], PDRole | None, int, int]:
        single_p_pod, single_d_pod = self._validate_docker_only_config()

        all_instances = InstanceManager().get_instances(statuses={InsStatus.ACTIVE})
        if not all_instances:
            raise PDSwitchBadRequestError("No live instances registered in Controller")

        unsupported_roles = [
            inst.role for inst in all_instances if inst.role not in (PDRole.ROLE_P.value, PDRole.ROLE_D.value)
        ]
        if unsupported_roles:
            raise PDSwitchBadRequestError("PD switch only supports prefill/decode topologies")

        p_instances = sorted(
            (inst for inst in all_instances if inst.role == PDRole.ROLE_P.value),
            key=lambda inst: inst.id,
            reverse=True,
        )
        d_instances = sorted(
            (inst for inst in all_instances if inst.role == PDRole.ROLE_D.value),
            key=lambda inst: inst.id,
            reverse=True,
        )

        delta_p = msg.p_instances_num - len(p_instances)
        delta_d = msg.d_instances_num - len(d_instances)
        if delta_p == 0 and delta_d == 0:
            return [], None, single_p_pod, single_d_pod

        if delta_p * single_p_pod + delta_d * single_d_pod != 0:
            current_pods = len(p_instances) * single_p_pod + len(d_instances) * single_d_pod
            target_pods = msg.p_instances_num * single_p_pod + msg.d_instances_num * single_d_pod
            raise PDSwitchBadRequestError(
                f"Total pod count must remain unchanged: requested "
                f"{msg.p_instances_num}*{single_p_pod}+{msg.d_instances_num}*{single_d_pod}={target_pods}, "
                f"current {len(p_instances)}*{single_p_pod}+{len(d_instances)}*{single_d_pod}={current_pods}"
            )

        if delta_p < 0:
            selected = p_instances[:-delta_p]
            target_role = PDRole.ROLE_D
            source_pod_num = single_p_pod
            target_pod_num = single_d_pod
        else:
            selected = d_instances[:-delta_d]
            target_role = PDRole.ROLE_P
            source_pod_num = single_d_pod
            target_pod_num = single_p_pod

        for inst in selected:
            node_managers = inst.get_node_managers()
            if not node_managers:
                raise PDSwitchConflictError(f"Instance {inst.job_name} (id={inst.id}) has no registered NodeManager")
            if len(node_managers) != source_pod_num:
                raise PDSwitchConflictError(
                    f"Instance {inst.job_name} (id={inst.id}) has {len(node_managers)} NodeManager(s), "
                    f"expected {source_pod_num}"
                )

        return selected, target_role, source_pod_num, target_pod_num

    def _validate_docker_only_config(self) -> tuple[int, int]:
        with self._config_lock:
            config_path = self._config.config_path or Env.user_config_path
        if not config_path or not os.path.exists(config_path):
            raise PDSwitchBadRequestError("user_config.json path is missing or does not exist")

        try:
            with open(config_path, "r", encoding="utf-8") as f:
                raw_cfg = json.load(f)
        except Exception as err:
            logger.error("Failed to read user_config.json at %s: %s", config_path, err)
            raise PDSwitchBadRequestError(f"Failed to read user_config.json at {config_path}: {err}") from err

        if not isinstance(raw_cfg, dict):
            raise PDSwitchBadRequestError("user_config.json root must be a JSON object")

        deploy_cfg = raw_cfg.get("motor_deploy_config")
        if not isinstance(deploy_cfg, dict):
            raise PDSwitchBadRequestError("motor_deploy_config is required in user_config.json")

        deploy_mode = str(deploy_cfg.get("deploy_mode") or "").strip().lower()
        if deploy_mode == "single_container":
            raise PDSwitchBadRequestError("PD switch is not supported in single_container mode")
        if deploy_cfg.get("container_restart_managed") is True:
            raise PDSwitchBadRequestError("PD switch requires container_restart_managed=false (docker-only)")

        if not isinstance(raw_cfg.get("motor_engine_prefill_config"), dict) or not isinstance(
            raw_cfg.get("motor_engine_decode_config"), dict
        ):
            raise PDSwitchBadRequestError(
                "Both motor_engine_prefill_config and motor_engine_decode_config must be configured"
            )

        single_p_pod = int(deploy_cfg.get("single_p_instance_pod_num") or 1)
        single_d_pod = int(deploy_cfg.get("single_d_instance_pod_num") or 1)
        p_npu = int(deploy_cfg.get("p_pod_npu_num") or 0)
        d_npu = int(deploy_cfg.get("d_pod_npu_num") or 0)
        if single_p_pod <= 0 or single_d_pod <= 0:
            raise PDSwitchBadRequestError(
                f"Pod count per instance must be positive: p={single_p_pod}, d={single_d_pod}"
            )
        if p_npu <= 0 or p_npu != d_npu:
            raise PDSwitchBadRequestError(
                f"Pod NPU count must match and be positive between P and D: p={p_npu}, d={d_npu}"
            )
        return single_p_pod, single_d_pod

    def _release_old_instances(
        self,
        selected: list[ReadOnlyInstance],
        target_role: PDRole,
        drain_timeout_sec: float,
    ) -> tuple[list[tuple[int, Any]], list[dict[str, Any]]]:
        def _release_one(inst: ReadOnlyInstance) -> tuple[list[tuple[int, Any]] | None, dict[str, Any] | None]:
            old_id = inst.id
            job_name = inst.job_name
            try:
                node_managers = inst.get_node_managers()
                if not node_managers:
                    raise RuntimeError(f"instance {job_name} (id={old_id}) has no node managers")

                self._run_for_nodes(node_managers, NodeManagerApiClient.pause)
                if not InstanceManager().pause_instance(old_id):
                    raise RuntimeError(f"failed to pause instance {job_name} (id={old_id}) in InstanceManager")

                if drain_timeout_sec > 0:
                    self._run_for_nodes(
                        node_managers,
                        lambda nm: NodeManagerApiClient.drain(nm, drain_timeout_sec),
                    )

                if not InstanceManager().remove_instance(old_id):
                    current = InstanceManager().get_instance_by_job_name(job_name)
                    if current is not None and current.id != old_id:
                        raise RuntimeError(f"instance {job_name} was replaced by id {current.id} during PD switch")
                    logger.warning("Instance %s(id=%d) was already removed before switch; continuing", job_name, old_id)
                return [(old_id, nm) for nm in node_managers], None
            except Exception as err:  # noqa: BLE001
                logger.error(
                    "PD switch failed while releasing instance %s (old_id=%s, %s -> %s): %s",
                    job_name,
                    old_id,
                    inst.role,
                    target_role.value,
                    err,
                )
                return None, {
                    "job_name": job_name,
                    "old_instance_ids": [old_id],
                    "from_role": inst.role,
                    "to_role": target_role.value,
                    "success": False,
                    "error": str(err),
                }

        outcomes = self._run_for_nodes(selected, _release_one)
        freed_nodes: list[tuple[int, Any]] = []
        failed_results: list[dict[str, Any]] = []
        for nodes, failure in outcomes:
            if failure is not None or nodes is None:
                failed_results.append(failure)
            else:
                freed_nodes.extend(nodes)
        return freed_nodes, failed_results

    def _switch_batch(
        self,
        selected: list[ReadOnlyInstance],
        target_role: PDRole,
        target_pod_num: int,
        drain_timeout_sec: float,
    ) -> list[dict[str, Any]]:
        from_role = selected[0].role
        freed_nodes, results = self._release_old_instances(selected, target_role, drain_timeout_sec)

        freed_nodes.sort(key=lambda item: (item[0], str(item[1].pod_ip), str(item[1].port)))
        group_count = len(freed_nodes) // target_pod_num
        groups: list[tuple[str, list[tuple[int, Any]]]] = [
            (
                f"{target_role.value}-sw-{uuid.uuid4().hex[:8]}",
                freed_nodes[i * target_pod_num : (i + 1) * target_pod_num],
            )
            for i in range(group_count)
        ]

        def _switch_group(new_job_name: str, group: list[tuple[int, Any]]) -> dict[str, Any]:
            old_ids = sorted({old_id for old_id, _ in group})
            nms = [nm for _, nm in group]
            try:
                first_resp = NodeManagerApiClient.switch_role(nms[0], target_role, target_job_name=new_job_name)
                if len(nms) > 1:
                    raw_dp_port = first_resp.get("dp_rpc_port") if isinstance(first_resp, dict) else None
                    group_dp_rpc_port = int(raw_dp_port) if raw_dp_port is not None else None
                    if group_dp_rpc_port is None:
                        logger.warning(
                            "Primary node %s:%s for regrouped %s did not return dp_rpc_port; "
                            "remaining %d node(s) will reuse their own dp_rpc_port",
                            nms[0].pod_ip,
                            nms[0].port,
                            new_job_name,
                            len(nms) - 1,
                        )
                    self._run_for_nodes(
                        nms[1:],
                        lambda nm: NodeManagerApiClient.switch_role(
                            nm,
                            target_role,
                            target_job_name=new_job_name,
                            target_dp_rpc_port=group_dp_rpc_port,
                        ),
                    )
                logger.info(
                    "PD switch triggered for regrouped %s (old_ids=%s, %s -> %s, pods=%d); awaiting native registration",
                    new_job_name,
                    old_ids,
                    from_role,
                    target_role.value,
                    len(nms),
                )
                return {
                    "job_name": new_job_name,
                    "old_instance_ids": old_ids,
                    "from_role": from_role,
                    "to_role": target_role.value,
                    "success": True,
                    "error": None,
                }
            except Exception as err:  # noqa: BLE001
                logger.error(
                    "PD switch failed for regrouped %s (old_ids=%s, %s -> %s): %s",
                    new_job_name,
                    old_ids,
                    from_role,
                    target_role.value,
                    err,
                )
                return {
                    "job_name": new_job_name,
                    "old_instance_ids": old_ids,
                    "from_role": from_role,
                    "to_role": target_role.value,
                    "success": False,
                    "error": str(err),
                }

        if groups:
            with ThreadPoolExecutor(max_workers=len(groups)) as executor:
                group_futures = [executor.submit(_switch_group, name, grp) for name, grp in groups]
                results.extend(future.result() for future in group_futures)

        leftover = freed_nodes[group_count * target_pod_num :]
        if leftover:
            old_ids = sorted({old_id for old_id, _ in leftover})
            results.append(
                {
                    "job_name": "",
                    "old_instance_ids": old_ids,
                    "from_role": from_role,
                    "to_role": target_role.value,
                    "success": False,
                    "error": f"{len(leftover)} freed pod(s) could not form a complete {target_role.value} instance of size {target_pod_num}",
                }
            )

        return results

    @staticmethod
    def _run_for_nodes(items: list[Any], fn: Callable[[Any], Any]) -> list[Any]:
        if len(items) == 1:
            return [fn(items[0])]
        with ThreadPoolExecutor(max_workers=len(items)) as executor:
            futures = [executor.submit(fn, item) for item in items]
            return [future.result() for future in futures]
