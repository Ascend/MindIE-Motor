# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Shared wire format and validation for Coordinator and worker workload views."""

from __future__ import annotations

import math
import socket
from typing import Any, NotRequired, TypedDict

from motor.common.resources.endpoint import Endpoint
from motor.coordinator.scheduler.runtime.workload_shm.layout import DEFAULT_WORKLOAD_SHM_MAX_ENTRIES

MAX_REMOTE_WORKLOAD_ENTRIES = DEFAULT_WORKLOAD_SHM_MAX_ENTRIES


class WorkloadEntry(TypedDict):
    instance_id: int
    endpoint_id: int
    endpoint_identity: str
    active_tokens: float


class WorkloadView(TypedDict):
    view_id: str
    revision: int
    entries: list[WorkloadEntry]
    reverse_preference: NotRequired[bool | None]
    kind: NotRequired[str]


def endpoint_identity(endpoint: Endpoint) -> str:
    """Return a stable physical identity for rejecting stale ID reuse."""
    return "|".join(
        (
            str(endpoint.ip),
            str(endpoint.business_port),
            str(endpoint.bootstrap_port or ""),
            "1" if endpoint.headless else "0",
        )
    )


def workload_notification_address(shm_name: str) -> str:
    return "\0" + shm_name + "_changed"


def new_notification_socket() -> socket.socket:
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        raise OSError("Local workload notifications require Unix domain sockets")
    return socket.socket(family, socket.SOCK_DGRAM)


def merge_entries(
    previous: dict[tuple[int, int], WorkloadEntry] | None,
    entries: list[WorkloadEntry],
) -> dict[tuple[int, int], WorkloadEntry]:
    """Apply absolute values and tombstones without mutating the committed book."""
    book = previous.copy() if previous else {}
    for entry in entries:
        pair = (entry["instance_id"], entry["endpoint_id"])
        if entry["active_tokens"]:
            book[pair] = entry
        else:
            book.pop(pair, None)
    if len(book) > MAX_REMOTE_WORKLOAD_ENTRIES:
        raise ValueError("peer workload book limit exceeded")
    return book


def validate_entries(raw_entries: Any) -> list[WorkloadEntry]:
    if not isinstance(raw_entries, list):
        raise ValueError("peer workload entries must be a list")
    if len(raw_entries) > MAX_REMOTE_WORKLOAD_ENTRIES:
        raise ValueError("peer workload entry limit exceeded")
    entries: list[WorkloadEntry] = []
    pairs: set[tuple[int, int]] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ValueError("peer workload entry must be a map")
        instance_id = raw.get("instance_id")
        endpoint_id = raw.get("endpoint_id")
        identity = str(raw.get("endpoint_identity", "")).strip()
        tokens = raw.get("active_tokens")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (instance_id, endpoint_id)):
            raise ValueError("peer workload ids must be integers")
        if not identity:
            raise ValueError("peer workload endpoint_identity is required")
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)):
            raise ValueError("peer workload active_tokens must be numeric")
        tokens = float(tokens)
        if not math.isfinite(tokens) or tokens < 0:
            raise ValueError("peer workload active_tokens must be finite and non-negative")
        pair = (instance_id, endpoint_id)
        if pair in pairs:
            raise ValueError("peer workload contains duplicate endpoint ids")
        pairs.add(pair)
        entries.append(
            {
                "instance_id": instance_id,
                "endpoint_id": endpoint_id,
                "endpoint_identity": identity,
                "active_tokens": tokens,
            }
        )
    return entries
