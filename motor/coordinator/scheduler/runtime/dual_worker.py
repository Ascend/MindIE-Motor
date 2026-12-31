# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Worker-side change notifications and versioned remote load overlay."""

from __future__ import annotations

import socket
from collections import deque
from typing import Any

from motor.common.resources.instance import PDRole
from motor.coordinator.scheduler.runtime.dual_workload_protocol import (
    WorkloadEntry,
    merge_entries,
    new_notification_socket,
    validate_entries,
    workload_notification_address,
)


class LocalWorkloadNotifier:
    """Best-effort wakeups from Infer Workers after a local SHM write."""

    def __init__(self) -> None:
        self._socket: socket.socket | None = None

    def notify(self, shm_name: str) -> None:
        try:
            if self._socket is None:
                self._socket = new_notification_socket()
                self._socket.setblocking(False)
            self._socket.sendto(b"1", workload_notification_address(shm_name))
        except OSError:
            # The periodic full snapshot repairs lost wakeups.
            pass

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None


class RemoteWorkloadView:
    """Worker-local immutable remote book, replaced only by a newer Mgmt view."""

    def __init__(self) -> None:
        self._view_id = ""
        self._retired_view_ids: deque[str] = deque(maxlen=8)
        self._revision = -1
        self.reverse_preference: bool | None = None
        self._book: dict[tuple[int, int], WorkloadEntry] = {}
        self._changes: tuple[WorkloadEntry, ...] | None = None

    def update(self, payload: Any) -> bool:
        if not isinstance(payload, dict):
            raise ValueError("remote workload view must be a map")
        view_id = str(payload.get("view_id", "")).strip()
        revision = payload.get("revision")
        if not view_id:
            raise ValueError("remote workload view_id is required")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("remote workload revision must be a non-negative integer")
        changed_view = view_id != self._view_id
        if changed_view and view_id in self._retired_view_ids:
            return False
        if not changed_view and revision <= self._revision:
            return False
        kind = payload.get("kind", "full")
        if kind not in ("full", "delta"):
            raise ValueError("unsupported remote workload view kind")
        incremental = kind == "delta"
        if incremental and (changed_view or revision != self._revision + 1):
            # Wait for a full bootstrap/periodic view after a restart or PUB gap.
            return False
        entries = validate_entries(payload.get("entries"))
        self._book = merge_entries(self._book if incremental else None, entries)
        self._changes = tuple(entries) if incremental else None
        if changed_view and self._view_id:
            self._retired_view_ids.append(self._view_id)
        self._view_id = view_id
        self._revision = revision
        preference = payload.get("reverse_preference")
        self.reverse_preference = preference if isinstance(preference, bool) else None
        return True

    def apply_to_cache(self, cache: Any, role: PDRole | None, *, incremental: bool = False) -> None:
        if incremental and self._changes is not None:
            cache.replace_remote_workload(self._changes, role, partial=True)
        else:
            cache.replace_remote_workload(tuple(self._book.values()), role)
