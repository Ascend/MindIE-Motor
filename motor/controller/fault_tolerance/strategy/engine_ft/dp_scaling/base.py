# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Helpers shared by DP scale-down and scale-up."""

import concurrent.futures
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from motor.common.logger import get_logger
from motor.common.utils.net import format_address
from motor.controller.api_client.node_manager_api_client import NodeManagerApiClient
from motor.controller.fault_tolerance.strategy.base import StrategyBase

logger = get_logger(__name__)


def _engine_http_url(ep: Any, path: str) -> str:
    """Build an engine HTTP URL. IPv6 literals are wrapped in brackets."""
    if not path.startswith("/"):
        path = "/%s" % path
    return "http://%s%s" % (format_address(ep.ip, ep.business_port), path)


@dataclass(frozen=True)
class _NodeManagerFtGroup:
    node_manager: Any
    local_endpoint_ids: tuple[int, ...]
    survivor_endpoint_ids: tuple[int, ...]


def _get_instance(instance_id: int):
    from motor.controller.core.instance_manager import InstanceManager

    return InstanceManager().get_instance(instance_id)


class _EngineFtStrategyBase(StrategyBase):
    def _finish(self, failed: bool, error: str | None = None) -> None:
        if failed:
            self.mark_failed()
            if error:
                logger.error("%s failed: %s", self.name, error)
        with self._lock:
            self._is_finished = True

    def stop(self) -> None:
        self.event.set()

    @property
    def ft_config(self) -> Any:
        if self._controller_config is None:
            raise RuntimeError("strategy configuration is not bound")
        return self._controller_config.fault_tolerance_config


def _iter_raw_endpoints(instance: Any):
    """Yield every endpoint from ``instance.endpoints`` (incl. headless).

    Do not use ``get_all_endpoints()`` here: when ``enable_multi_endpoints``
    is false that helper only returns id==0 per Pod and hides ranks 8–15.
    """
    endpoints = getattr(instance, "endpoints", None)
    if not isinstance(endpoints, dict):
        return
    for pod_endpoints in endpoints.values():
        if not isinstance(pod_endpoints, dict):
            continue
        for endpoint in pod_endpoints.values():
            if getattr(endpoint, "id", None) is None:
                continue
            yield endpoint


def _build_node_manager_groups(instance, dead_ranks: set[int]) -> list[_NodeManagerFtGroup]:
    managers = instance.get_node_managers()
    if not managers:
        raise RuntimeError("instance has no NodeManager topology")
    manager_by_ip = {node_manager.pod_ip: node_manager for node_manager in managers}
    if len(manager_by_ip) != len(managers):
        raise RuntimeError("instance contains duplicate NodeManager addresses")
    local_ids = {pod_ip: set() for pod_ip in manager_by_ip}
    survivor_ids = {pod_ip: set() for pod_ip in manager_by_ip}
    for endpoint in instance.get_all_endpoints(include_headless=True):
        if endpoint.ip not in local_ids:
            raise RuntimeError("no NodeManager found for endpoint rank %s at %s" % (endpoint.id, endpoint.ip))
        local_ids[endpoint.ip].add(endpoint.id)
    for endpoint in instance.get_all_endpoints(include_headless=False):
        if endpoint.id not in dead_ranks:
            survivor_ids[endpoint.ip].add(endpoint.id)
    empty_managers = sorted(pod_ip for pod_ip, endpoint_ids in local_ids.items() if not endpoint_ids)
    if empty_managers:
        raise RuntimeError("NodeManager topology has no local endpoints: %s" % empty_managers)
    return [
        _NodeManagerFtGroup(
            node_manager=manager_by_ip[pod_ip],
            local_endpoint_ids=tuple(sorted(local_ids[pod_ip])),
            survivor_endpoint_ids=tuple(sorted(survivor_ids[pod_ip])),
        )
        for pod_ip in manager_by_ip
    ]


def _fanout_node_managers(
    groups: list[_NodeManagerFtGroup],
    operation: Callable[[_NodeManagerFtGroup], Any],
    executor: concurrent.futures.ThreadPoolExecutor | None = None,
) -> list[tuple[_NodeManagerFtGroup, concurrent.futures.Future]]:
    owns_executor = executor is None
    if executor is None:
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(groups))
    try:
        requests = [(group, executor.submit(operation, group)) for group in groups]
        concurrent.futures.wait(future for _, future in requests)
    finally:
        if owns_executor:
            executor.shutdown(wait=True)
    return requests


def _query_via_node_managers(groups, timeout, executor=None):
    result = {}
    expected_ids = set()
    for group in groups:
        expected_ids.update(group.survivor_endpoint_ids)
    requests = _fanout_node_managers(
        groups,
        lambda group: NodeManagerApiClient.query_engine_ft_entries(
            group.node_manager,
            list(group.survivor_endpoint_ids),
            timeout,
        ),
        executor,
    )
    for _, future in requests:
        result.update(future.result())
    if set(result) != expected_ids:
        raise RuntimeError(
            "NodeManager FT status set mismatch: expected=%s, actual=%s" % (sorted(expected_ids), sorted(result))
        )
    return result
