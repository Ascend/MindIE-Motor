# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Coordinator management process: publish local load and reconcile remote snapshots."""

from __future__ import annotations

import asyncio
import math
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
import zmq
import zmq.asyncio

from motor.common.logger import get_logger
from motor.common.utils.net import format_address, normalize_ip_address
from motor.config.coordinator import DualActiveConfig
from motor.coordinator.scheduler.runtime.dual_workload_protocol import (
    MAX_REMOTE_WORKLOAD_ENTRIES,
    WorkloadEntry,
    WorkloadView,
    merge_entries,
    new_notification_socket,
    validate_entries,
    workload_notification_address,
)

logger = get_logger(__name__)

PEER_WORKLOAD_TOPIC = b"coordinator_workload"
WORKLOAD_PROTOCOL_VERSION = 2

SnapshotProvider = Callable[[], list[WorkloadEntry] | None]
ViewCallback = Callable[[WorkloadView], Awaitable[None]]
IdentityProvider = Callable[[], dict[tuple[int, int], str]]


class WorkloadChangeWindow:
    """Coalesce write notifications against a deadline fixed by the first write."""

    def __init__(self, config: DualActiveConfig) -> None:
        self._sync_window_seconds = config.sync_window_ms / 1000
        self._quiet_window_seconds = config.quiet_window_ms / 1000
        self._change_threshold = config.sync_change_threshold
        self.started_at: float | None = None
        self.count = 0

    def notify(self, now: float) -> bool:
        started = self.started_at is None
        if started:
            self.started_at = now
        # Only notifications before the short deadline affect the decision.
        if now < self.started_at + self._sync_window_seconds:
            self.count += 1
        return started

    def deadline(self, now: float) -> float | None:
        if self.started_at is None:
            return None
        short_deadline = self.started_at + self._sync_window_seconds
        if now >= short_deadline and self.count < self._change_threshold:
            return self.started_at + self._quiet_window_seconds
        return short_deadline

    def reset(self) -> None:
        self.started_at = None
        self.count = 0


def workload_delta(
    previous: dict[tuple[int, int], WorkloadEntry], current: dict[tuple[int, int], WorkloadEntry]
) -> list[WorkloadEntry]:
    changed = [entry for pair, entry in current.items() if entry != previous.get(pair)]
    changed.extend({**entry, "active_tokens": 0.0} for pair, entry in previous.items() if pair not in current)
    return changed


class RemoteWorkloadRegistry:
    """Mgmt-owned, versioned workload books reconstructed from peer messages."""

    def __init__(
        self, cluster_id: str, local_pod_uid: str, local_ip: str, identity_provider: IdentityProvider = dict
    ) -> None:
        self._cluster_id = cluster_id
        self._local_pod_uid = local_pod_uid
        self._view_id = uuid.uuid4().hex
        self._revision = 0
        self._identity_provider = identity_provider
        self._last_view_revision = 0
        self._resolved: dict[tuple[int, int], str | None] = {}
        self._peer_books: dict[str, tuple[str, int, dict[tuple[int, int], WorkloadEntry], float]] = {}
        self._peers_needing_full: set[str] = set()
        self._local_ip = normalize_ip_address(local_ip)
        self._retired_incarnations: dict[str, set[str]] = {}

    def apply_snapshot(self, payload: Any, discovered_peer_ips: set[str]) -> bool:
        """Validate and atomically apply one discovered peer's workload message.

        The discovered IP check prevents accidental cross-service mixing. It is
        not transport authentication; dual mode requires a trusted pod network.
        """
        if not isinstance(payload, dict):
            raise ValueError("peer workload snapshot must be a map")
        version = payload.get("protocol_version")
        kind = "full" if version == 1 else payload.get("kind")
        if version not in (1, WORKLOAD_PROTOCOL_VERSION) or kind not in ("full", "delta"):
            raise ValueError("unsupported peer workload protocol version or message kind")
        if str(payload.get("cluster_id", "")) != self._cluster_id:
            raise ValueError("peer workload cluster_id mismatch")

        sender_id = str(payload.get("sender_id", "")).strip()
        incarnation = str(payload.get("sender_incarnation", "")).strip()
        sender_ip = normalize_ip_address(str(payload.get("sender_ip", "")))
        if not sender_id or not incarnation:
            raise ValueError("peer workload sender identity is incomplete")
        if sender_id == self._local_pod_uid:
            return False
        if sender_ip not in discovered_peer_ips:
            raise ValueError(f"peer workload sender_ip is not discovered: {sender_ip}")

        sequence = payload.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence <= 0:
            raise ValueError("peer workload sequence must be a positive integer")
        entries = validate_entries(payload.get("entries"))

        previous = self._peer_books.get(sender_ip)
        if incarnation in self._retired_incarnations.get(sender_ip, ()):
            return False
        if previous is not None:
            previous_incarnation, previous_sequence, _, _ = previous
            if incarnation == previous_incarnation and sequence <= previous_sequence:
                return False
        if kind == "delta":
            if previous is None or incarnation != previous[0]:
                return False
            if sender_ip in self._peers_needing_full or sequence != previous[1] + 1:
                self._peers_needing_full.add(sender_ip)
                return False
        book = merge_entries(previous[2] if kind == "delta" and previous else None, entries)

        if kind == "full":
            if previous is not None and incarnation != previous[0]:
                self._retired_incarnations.setdefault(sender_ip, set()).add(previous[0])
            self._peers_needing_full.discard(sender_ip)
        self._peer_books[sender_ip] = (incarnation, sequence, book, time.monotonic())
        changed = previous is None or previous[3] == -math.inf or previous[2] != book
        if changed:
            self._revision += 1
        return changed

    def retain_peers(self, peer_ips: set[str]) -> bool:
        """Remove books for Pod IPs no longer returned by the headless Service."""
        removed = (self._peer_books.keys() | self._retired_incarnations.keys()).difference(peer_ips)
        if not removed:
            return False
        for peer_ip in removed:
            self._peer_books.pop(peer_ip, None)
            self._retired_incarnations.pop(peer_ip, None)
            self._peers_needing_full.discard(peer_ip)
        self._revision += 1
        return True

    def expire_stale_peers(self, timeout_seconds: float) -> bool:
        """Drop books whose publishers stopped refreshing their lease."""
        now = time.monotonic()
        expired = [
            peer_ip
            for peer_ip, (_, _, _, received_at) in self._peer_books.items()
            if received_at != -math.inf and now - received_at > timeout_seconds
        ]
        for peer_ip in expired:
            incarnation, sequence, _, _ = self._peer_books[peer_ip]
            self._peer_books[peer_ip] = (incarnation, sequence, {}, -math.inf)
            self._peers_needing_full.add(peer_ip)
        if expired:
            self._revision += 1
        return bool(expired)

    def current_view(self) -> WorkloadView:
        """Sum matching endpoints and resolve reused IDs before building full or delta views."""
        combined: dict[tuple[int, int], WorkloadEntry] = {}
        resolved: dict[tuple[int, int], str | None] = {}
        identities = None
        for _, _, entries, _ in self._peer_books.values():
            for pair, entry in entries.items():
                identity = entry["endpoint_identity"]
                previous = combined.get(pair)
                if previous is not None and previous["endpoint_identity"] != identity:
                    if identities is None:
                        identities = self._identity_provider()
                    resolved[pair] = identities.get(pair)
                    if previous["endpoint_identity"] != resolved[pair]:
                        del combined[pair]
                if pair in resolved and identity != resolved[pair]:
                    continue
                if pair in combined:
                    combined[pair]["active_tokens"] += entry["active_tokens"]
                else:
                    combined[pair] = entry.copy()
        # A local topology change can resolve a conflict without a new peer message.
        if self._revision == self._last_view_revision and resolved != self._resolved:
            self._revision += 1
        self._last_view_revision = self._revision
        self._resolved = resolved
        live_ips = [ip for ip, (_, _, _, received_at) in self._peer_books.items() if received_at != -math.inf]
        return {
            "view_id": self._view_id,
            "revision": self._revision,
            "entries": [combined[key] for key in sorted(combined)],
            "reverse_preference": self._local_ip > live_ips[0] if len(live_ips) == 1 else None,
        }


class DualActiveWorkloadSync:
    """Bidirectional ZMQ PUB/SUB workload exchange discovered through headless DNS."""

    def __init__(
        self,
        config: DualActiveConfig,
        snapshot_provider: SnapshotProvider,
        on_view_changed: ViewCallback,
        shm_name: str,
        identity_provider: IdentityProvider = dict,
    ) -> None:
        self._config = config
        self._full_sync_interval_seconds = config.full_sync_interval_ms / 1000
        self._snapshot_provider = snapshot_provider
        self._on_view_changed = on_view_changed
        self._registry = RemoteWorkloadRegistry(config.cluster_id, config.pod_uid, config.pod_ip, identity_provider)
        self._incarnation = uuid.uuid4().hex
        self._sequence = 0
        self._needs_full = False
        self._context: zmq.asyncio.Context | None = None
        self._publisher: zmq.asyncio.Socket | None = None
        self._subscriber: zmq.asyncio.Socket | None = None
        self._peer_endpoints: dict[str, str] = {}
        self._tasks: list[asyncio.Task] = []
        self._shm_name = shm_name
        self._notification_socket: socket.socket | None = None
        self._changed = asyncio.Event()
        self._window = WorkloadChangeWindow(config) if config.enable_incremental_sync else None
        self._last_published: dict[tuple[int, int], WorkloadEntry] = {}

    @property
    def current_view(self) -> WorkloadView:
        return self._registry.current_view()

    async def start(self) -> None:
        self._context = zmq.asyncio.Context()
        self._publisher = self._context.socket(zmq.PUB)
        self._publisher.setsockopt(zmq.LINGER, 0)
        self._publisher.setsockopt(zmq.IPV6, 1)
        self._publisher.bind(f"tcp://*:{self._config.peer_port}")
        self._subscriber = self._context.socket(zmq.SUB)
        self._subscriber.setsockopt(zmq.LINGER, 0)
        self._subscriber.setsockopt(zmq.IPV6, 1)
        self._subscriber.subscribe(PEER_WORKLOAD_TOPIC)
        try:
            await self._refresh_peer_endpoints()
        except OSError as exc:
            logger.error(
                "Dual-active peer is not discoverable yet service=%s: %s; discovery will retry",
                self._config.peer_service,
                exc,
            )
        if self._window is not None:
            loop = asyncio.get_running_loop()
            self._notification_socket = new_notification_socket()
            self._notification_socket.setblocking(False)
            try:
                self._notification_socket.bind(workload_notification_address(self._shm_name))
                loop.add_reader(self._notification_socket, self._read_notifications)
            except Exception:
                await self.stop()
                raise
        self._tasks = [
            asyncio.create_task(self._publish_loop(), name="dual-workload-publish"),
            asyncio.create_task(self._receive_loop(), name="dual-workload-receive"),
            asyncio.create_task(self._discovery_loop(), name="dual-peer-discovery"),
            asyncio.create_task(self._peer_timeout_loop(), name="dual-peer-timeout"),
        ]
        logger.info(
            "Dual-active workload sync started service=%s port=%s pod_uid=%s",
            self._config.peer_service,
            self._config.peer_port,
            self._config.pod_uid,
        )

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        for zmq_socket in (self._subscriber, self._publisher):
            if zmq_socket is not None:
                zmq_socket.close(linger=0)
        self._subscriber = None
        self._publisher = None
        if self._context is not None:
            self._context.term()
            self._context = None
        self._peer_endpoints = {}
        if self._notification_socket is not None:
            asyncio.get_running_loop().remove_reader(self._notification_socket)
            self._notification_socket.close()
            self._notification_socket = None

    def _read_notifications(self) -> None:
        loop = asyncio.get_running_loop()
        if self._notification_socket is None or self._window is None:
            return
        for _ in range(64):
            try:
                self._notification_socket.recv(1)
            except BlockingIOError:
                break
            now = loop.time()
            if self._window.notify(now):
                self._changed.set()

    async def _publish_loop(self) -> None:
        loop = asyncio.get_running_loop()
        full_deadline = loop.time()
        while True:
            now = loop.time()
            deadline = self._window.deadline(now) if self._window is not None else None
            full = now >= full_deadline
            if not full and (deadline is None or now < deadline):
                wake_at = full_deadline if deadline is None else min(deadline, full_deadline)
                self._changed.clear()
                try:
                    async with asyncio.timeout_at(wake_at):
                        await self._changed.wait()
                except TimeoutError:
                    pass
                continue
            if full:
                full_deadline = now + self._full_sync_interval_seconds
            # Changes arriving while the send yields belong to the next window.
            if self._window is not None:
                self._window.reset()
            try:
                await self._publish_snapshot(full=full)
            except Exception as exc:
                logger.error("Dual-active workload publish failed: %s", exc, exc_info=True)

            if full:
                # A Worker may have missed the last change (including an empty book).
                try:
                    await self._emit_view()
                except Exception:
                    logger.exception("Failed to refresh local Workers' remote workload view")

    async def _publish_snapshot(self, *, full: bool) -> None:
        if not full and not self._config.enable_incremental_sync:
            return
        if self._publisher is None:
            raise RuntimeError("dual-active publisher is not started")
        snapshot = self._snapshot_provider()
        if snapshot is None:
            if not self._needs_full:
                logger.warning("Workload SHM read failed, retaining last published book until full recovery")
            self._needs_full = True
            return
        full = full or self._needs_full or self._sequence == 0
        active = [entry for entry in snapshot if entry["active_tokens"] != 0]
        entries = validate_entries(active)
        current = None
        if self._config.enable_incremental_sync:
            current = {(item["instance_id"], item["endpoint_id"]): item for item in entries}
            if not full:
                entries = workload_delta(self._last_published, current)
                if not entries:
                    return
                if len(entries) > MAX_REMOTE_WORKLOAD_ENTRIES:
                    full = True
                    entries = list(current.values())
        next_sequence = self._sequence + 1
        payload = {
            "protocol_version": WORKLOAD_PROTOCOL_VERSION,
            "kind": "full" if full else "delta",
            "cluster_id": self._config.cluster_id,
            "sender_id": self._config.pod_uid,
            "sender_incarnation": self._incarnation,
            "sender_ip": self._config.pod_ip,
            "sequence": next_sequence,
            "entries": entries,
        }
        await self._publisher.send_multipart([PEER_WORKLOAD_TOPIC, msgspec.msgpack.encode(payload)])
        self._sequence = next_sequence
        self._needs_full = False
        if current is not None:
            self._last_published = current

    async def _receive_loop(self) -> None:
        while True:
            try:
                if self._subscriber is None:
                    raise RuntimeError("dual-active subscriber is not started")
                frames = await self._subscriber.recv_multipart()
                if len(frames) != 2 or frames[0] != PEER_WORKLOAD_TOPIC:
                    logger.warning("Rejected malformed dual-active workload message")
                    continue
                payload = msgspec.msgpack.decode(frames[1])
                if (
                    not self._config.enable_incremental_sync
                    and isinstance(payload, dict)
                    and payload.get("kind") == "delta"
                ):
                    continue
                discovered_peer_ips = set(self._peer_endpoints.values())
                if self._registry.apply_snapshot(payload, discovered_peer_ips):
                    await self._emit_view()
            except ValueError as exc:
                logger.warning("Rejected dual-active workload snapshot: %s", exc)
            except Exception as exc:
                logger.error("Dual-active workload receive failed: %s", exc, exc_info=True)
                await asyncio.sleep(1.0)

    async def _peer_timeout_loop(self) -> None:
        ttl_seconds = 2 * self._full_sync_interval_seconds
        check_interval = max(min(self._full_sync_interval_seconds, 1.0), 0.1)
        while True:
            await asyncio.sleep(check_interval)
            if self._registry.expire_stale_peers(ttl_seconds):
                logger.warning("Expired stale dual-active peer workload after %.3fs", ttl_seconds)
                try:
                    await self._emit_view()
                except Exception:
                    logger.exception("Failed to publish expired peer workload to local Workers")

    async def _discovery_loop(self) -> None:
        while True:
            await asyncio.sleep(self._config.peer_discovery_interval_seconds)
            try:
                await self._refresh_peer_endpoints()
            except Exception as exc:
                logger.error(
                    "Dual-active peer discovery failed service=%s: %s",
                    self._config.peer_service,
                    exc,
                )

    async def _refresh_peer_endpoints(self) -> None:
        if self._subscriber is None:
            raise RuntimeError("dual-active subscriber is not started")
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(
            self._config.peer_service,
            self._config.peer_port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        )
        local_ip = normalize_ip_address(self._config.pod_ip)
        peer_ips = {normalize_ip_address(record[4][0]) for record in records}
        peer_ips.discard(local_ip)
        desired = {f"tcp://{format_address(ip, self._config.peer_port)}": ip for ip in peer_ips}
        for endpoint in set(self._peer_endpoints).difference(desired):
            self._subscriber.disconnect(endpoint)
        for endpoint in set(desired).difference(self._peer_endpoints):
            self._subscriber.connect(endpoint)
        changed = desired != self._peer_endpoints
        self._peer_endpoints = desired
        live_ips = set(desired.values())
        removed = self._registry.retain_peers(live_ips)
        if removed:
            await self._emit_view()
        if changed:
            logger.info("Dual-active peers discovered: %s", sorted(desired.values()))

    async def _emit_view(self) -> None:
        await self._on_view_changed(self._registry.current_view())
