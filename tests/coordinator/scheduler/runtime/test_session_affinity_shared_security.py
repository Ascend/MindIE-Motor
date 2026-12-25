# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""Security regressions for the shared session-affinity shm table.

The shm key is attacker-influenced through MOTOR_SESSION_AFFINITY_SHM_KEY, so
it must be a safe filename component, and the backing file must never be
followed through a symlink or shared through a hardlink.  The file is created
0600 (and tightened when an older 0644 file is found).
"""

import os
import stat
import uuid

import pytest

from motor.coordinator.scheduler.runtime.session_affinity_shared import (
    SharedSessionAffinityTable,
    _SHM_DIR,
    _SHM_NAME_PREFIX,
)


def _shm_path(key: str) -> str:
    return os.path.join(_SHM_DIR, _SHM_NAME_PREFIX + key + ".bin")


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _close(table: SharedSessionAffinityTable | None) -> None:
    if table is not None:
        table.close()


@pytest.mark.parametrize(
    "key",
    ["", ".", "..", "../escape", "a/b", "x" * 65, "a b", "nul\x00byte", None, 123],
)
def test_invalid_shm_key_is_rejected(key: str | int | None) -> None:
    with pytest.raises(ValueError):
        SharedSessionAffinityTable(shm_key=key)


def test_symlink_is_rejected_without_touching_target(tmp_path) -> None:
    victim = tmp_path / "victim.bin"
    original = b"victim-data-" * 1024
    victim.write_bytes(original)

    key = "m5-symlink-" + uuid.uuid4().hex[:10]
    link = _shm_path(key)
    _unlink(link)
    os.symlink(victim, link)
    try:
        with pytest.raises(OSError):
            SharedSessionAffinityTable(shm_key=key)
        assert victim.read_bytes() == original, "constructor followed the symlink"
    finally:
        _unlink(link)


def test_hardlink_is_rejected_without_touching_target() -> None:
    key = "m5-hardlink-" + uuid.uuid4().hex[:10]
    victim = os.path.join(_SHM_DIR, "m5-victim-" + uuid.uuid4().hex[:10] + ".bin")
    link = _shm_path(key)
    _unlink(link)
    _unlink(victim)
    with open(victim, "wb") as fh:
        fh.write(b"victim-data")
    os.link(victim, link)
    try:
        with pytest.raises(OSError):
            SharedSessionAffinityTable(shm_key=key)
        with open(victim, "rb") as fh:
            assert fh.read() == b"victim-data"
    finally:
        _unlink(link)
        _unlink(victim)


def test_new_shm_file_is_created_0600() -> None:
    key = "m5-mode-" + uuid.uuid4().hex[:10]
    path = _shm_path(key)
    _unlink(path)
    table = None
    try:
        table = SharedSessionAffinityTable(shm_key=key)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    finally:
        _close(table)
        _unlink(path)


def test_close_and_context_manager_release_fd() -> None:
    key = "m5-close-" + uuid.uuid4().hex[:10]
    path = _shm_path(key)
    _unlink(path)
    table = None
    try:
        with SharedSessionAffinityTable(shm_key=key) as table:
            fd = table._fd
            assert fd >= 0
        assert table._fd == -1
        with pytest.raises(OSError):
            os.fstat(fd)
        table.close()
    finally:
        _close(table)
        _unlink(path)


def test_existing_0644_file_is_tightened_to_0600() -> None:
    key = "m5-oldmode-" + uuid.uuid4().hex[:10]
    path = _shm_path(key)
    _unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o644)
    os.close(fd)
    os.chmod(path, 0o644)
    table = None
    try:
        table = SharedSessionAffinityTable(shm_key=key)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    finally:
        _close(table)
        _unlink(path)
