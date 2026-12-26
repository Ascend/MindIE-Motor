# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Machine-wide cooldown and budget state for session-affinity pin migration."""

from __future__ import annotations

import fcntl
import hashlib
import math
import os
import struct
import time

from motor.common.logger import get_logger

logger = get_logger(__name__)

_SHM_DIR = "/dev/shm"  # nosec B108 -- POSIX shared memory namespace
_NAME_PREFIX = "motor_session_affinity_rebalance_"
_LAYOUT_VERSION = 2
_MAGIC = b"MSRBL2".ljust(8, b"\x00")
_HEADER_FMT = "<8sQQII"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)
_BUDGET_ENTRY_FMT = "<ddd"
_BUDGET_ENTRY_SIZE = struct.calcsize(_BUDGET_ENTRY_FMT)
_COOLDOWN_ENTRY_SIZE = 8
_ROLES: tuple[str, ...] = ("prefill", "decode", "union", "encode")
_ROLE_INDEX = {role: index for index, role in enumerate(_ROLES)}
_DEFAULT_COOLDOWN_SLOTS = 65536


def _key_digest_u64(session_id: str, role: str) -> int:
    digest = hashlib.blake2b((session_id + "\0" + role).encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little")


def _safe_key(raw: str) -> str:
    key = raw.strip() or "default"
    sanitized = "".join(char if char.isalnum() or char in "._-" else "_" for char in key)
    if sanitized != key or len(sanitized) > 80:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        sanitized = "%s_%s" % (sanitized[:48] or "default", digest)
    return sanitized[:80]


class PinRebalanceState:
    """Shared cooldown and budget ledger for migration admission."""

    def __init__(
        self,
        shm_key: str = "default",
        cooldown_slots: int = _DEFAULT_COOLDOWN_SLOTS,
        path: str | None = None,
        state_dir: str = _SHM_DIR,
    ) -> None:
        self._cooldown_slots = max(1, int(cooldown_slots))
        self._budget_roles = len(_ROLES)
        self._budget_offset = _HEADER_SIZE
        self._cooldown_offset = _HEADER_SIZE + self._budget_roles * _BUDGET_ENTRY_SIZE
        self._total_size = self._cooldown_offset + self._cooldown_slots * _COOLDOWN_ENTRY_SIZE
        self._path = path or os.path.join(
            state_dir,
            "%s%s_s%d_v%d.bin" % (_NAME_PREFIX, _safe_key(shm_key), self._cooldown_slots, _LAYOUT_VERSION),
        )
        self.failures = 0
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        self._fd: int | None = fd
        try:
            self._init_file()
        except Exception:
            self._fd = None
            os.close(fd)
            raise

    @property
    def path(self) -> str:
        return self._path

    def _init_file(self) -> None:
        fd = self._fd
        if fd is None:
            raise OSError("rebalance state is closed")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            size = os.fstat(fd).st_size
            raw_header = os.pread(fd, _HEADER_SIZE, 0) if size >= _HEADER_SIZE else b""
            valid = False
            if len(raw_header) == _HEADER_SIZE:
                magic, _reserved, version, roles, slots = struct.unpack(_HEADER_FMT, raw_header)
                valid = (
                    magic == _MAGIC
                    and version == _LAYOUT_VERSION
                    and roles == self._budget_roles
                    and slots == self._cooldown_slots
                )
            if size != self._total_size or not valid:
                if size:
                    logger.warning(
                        "pin rebalance sidecar reset path=%s size=%s expected=%s",
                        self._path,
                        size,
                        self._total_size,
                    )
                os.ftruncate(fd, 0)
                os.ftruncate(fd, self._total_size)
                os.pwrite(
                    fd,
                    struct.pack(
                        _HEADER_FMT,
                        _MAGIC,
                        0,
                        _LAYOUT_VERSION,
                        self._budget_roles,
                        self._cooldown_slots,
                    ),
                    0,
                )
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)

    def _budget_entry_offset(self, role: str) -> int | None:
        role_index = _ROLE_INDEX.get(role)
        if role_index is None:
            return None
        return self._budget_offset + role_index * _BUDGET_ENTRY_SIZE

    def _cooldown_slot_offset(self, session_id: str, role: str) -> int:
        slot = _key_digest_u64(session_id, role) % self._cooldown_slots
        return self._cooldown_offset + slot * _COOLDOWN_ENTRY_SIZE

    def commit_migration(
        self,
        session_id: str,
        role: str,
        cooldown_s: float,
        cost: float,
        budget: float,
        window_s: float,
        now: float | None = None,
    ) -> str:
        """Atomically check cooldown, reserve budget and stamp the migration."""
        fd = self._fd
        if fd is None or not isinstance(session_id, str) or not session_id:
            return "degraded"
        budget_offset = self._budget_entry_offset(role)
        if budget_offset is None:
            return "budget"
        try:
            cost_f = float(cost)
            budget_f = float(budget)
            window_f = float(window_s)
        except (TypeError, ValueError):
            return "budget"
        if not math.isfinite(cost_f) or cost_f < 0:
            return "budget"
        if not math.isfinite(budget_f) or budget_f < 0:
            return "budget"
        if not math.isfinite(window_f) or window_f <= 0:
            return "budget"
        try:
            cooldown_f = float(cooldown_s)
        except (TypeError, ValueError):
            return "cooldown"
        if not math.isfinite(cooldown_f) or cooldown_f < 0:
            return "cooldown"

        cooldown_offset = self._cooldown_slot_offset(session_id, role)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                moment = time.time() if now is None else float(now)
                if not math.isfinite(moment) or moment <= 0:
                    return "budget"
                (stamp,) = struct.unpack("<d", os.pread(fd, _COOLDOWN_ENTRY_SIZE, cooldown_offset))
                if math.isfinite(stamp) and stamp > 0 and cooldown_f > 0:
                    if stamp > moment or (moment - stamp) < cooldown_f:
                        return "cooldown"

                stored_start, stored_window, used = struct.unpack(
                    _BUDGET_ENTRY_FMT, os.pread(fd, _BUDGET_ENTRY_SIZE, budget_offset)
                )
                current_start = math.floor(moment / window_f) * window_f
                if stored_window != window_f or not math.isfinite(stored_start) or stored_start < current_start:
                    window_start, used = current_start, 0.0
                elif not math.isfinite(used) or used < 0:
                    self.failures += 1
                    logger.warning(
                        "pin rebalance budget state corrupt path=%s role=%s stored_start=%r "
                        "stored_window=%r used=%r; holding pin",
                        self._path,
                        role,
                        stored_start,
                        stored_window,
                        used,
                    )
                    return "degraded"
                elif stored_start > current_start:
                    return "budget"
                else:
                    window_start = stored_start
                if budget_f <= 0 or used + cost_f > budget_f:
                    return "budget"

                os.pwrite(
                    fd,
                    struct.pack(_BUDGET_ENTRY_FMT, window_start, window_f, used + cost_f),
                    budget_offset,
                )
                newest = moment if not math.isfinite(stamp) or stamp < moment else stamp
                os.pwrite(fd, struct.pack("<d", newest), cooldown_offset)
                return "migrate"
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except (OSError, struct.error) as exc:
            self.failures += 1
            logger.warning(
                "pin rebalance admission failed; holding pin path=%s role=%s session_id=%s error=%s",
                self._path,
                role,
                session_id,
                exc,
                exc_info=True,
            )
            return "degraded"

    def close(self) -> None:
        """Release the sidecar descriptor; idempotent."""
        fd = getattr(self, "_fd", None)
        if fd is None:
            return
        self._fd = None
        try:
            os.close(fd)
        except OSError as exc:
            logger.debug("pin rebalance sidecar close failed: %s", exc)

    def __del__(self) -> None:
        self.close()


def create_pin_rebalance_state(
    state_dir: str,
    shm_key: str | None = None,
    cooldown_slots: int = _DEFAULT_COOLDOWN_SLOTS,
) -> PinRebalanceState | None:
    """Attach the sidecar at an explicit directory/key; ``None`` when unavailable."""
    resolved_key = shm_key.strip() if isinstance(shm_key, str) else ""
    resolved_key = resolved_key or "default"
    resolved_dir = state_dir.strip() if isinstance(state_dir, str) else ""
    if not resolved_dir or "\x00" in resolved_dir:
        logger.warning(
            "pin rebalance sidecar unavailable; rebalancing stays degraded shm_key=%s state_dir=%s",
            resolved_key,
            resolved_dir,
        )
        return None
    try:
        return PinRebalanceState(shm_key=resolved_key, cooldown_slots=cooldown_slots, state_dir=resolved_dir)
    except (OSError, ValueError) as exc:
        logger.warning(
            "pin rebalance sidecar unavailable; rebalancing stays degraded shm_key=%s state_dir=%s error=%s",
            resolved_key,
            resolved_dir,
            exc,
            exc_info=True,
        )
        return None
