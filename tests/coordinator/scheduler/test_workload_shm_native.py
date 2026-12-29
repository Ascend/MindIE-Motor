# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""
Native shared-memory writer contract (schema 7) and tagged CAS.

Drives ``libmindie_workload_shm`` via ctypes and reads back with the production Python reader.
"""

import ctypes
import mmap
import multiprocessing
import os

import pytest

from motor.common.resources.instance import PDRole
from motor.coordinator.scheduler.runtime.workload_shm import native
from motor.coordinator.scheduler.runtime.workload_shm.layout import (
    DEFAULT_WORKLOAD_SHM_MAX_ENTRIES,
    ENTRY_SIZE,
    FLAG_VALID,
    HEADER_SIZE,
    ROLE_PREFILL,
    SCHEMA_VERSION,
)
from motor.coordinator.scheduler.runtime.workload_shm.native import (
    MIN_ABI_VERSION,
    STATUS_BAD_ARG,
    STATUS_BLOCKED,
    STATUS_CHANGED,
    STATUS_OK,
    STATUS_SLOT_INVALID,
    NativeWorkloadShmError,
    NativeWorkloadShmUnavailable,
    WorkloadShm,
    load_native_library,
    pdrole_to_shm_role,
)
from motor.coordinator.scheduler.runtime.workload_shm.reader import WorkloadSharedMemoryReader


class _FakeCache:
    def __init__(self) -> None:
        self.patched: dict[tuple[int, int], tuple[PDRole, float]] = {}

    def patch_workload_from_shm(self, instance_id, endpoint_id, role, active_tokens) -> None:
        self.patched[(instance_id, endpoint_id)] = (role, active_tokens)


@pytest.fixture
def lib():
    try:
        return load_native_library()
    except NativeWorkloadShmUnavailable as e:
        pytest.skip(f"native workload-shm library not built: {e}")
        return None


def _unique(tag: str) -> str:
    return f"mw{os.getpid()}{tag}"[:24]


def _read_with_python(name: str, role: PDRole | None = None) -> tuple[tuple[int | None, bool], _FakeCache]:
    reader = WorkloadSharedMemoryReader(name)
    reader.attach()
    cache = _FakeCache()
    try:
        result = reader.read_and_patch_cache(cache, role=role)
    finally:
        reader.detach()
    return result, cache


def test_native_reports_abi(lib):
    """The library and bindings agree on the ABI and epoch-half selector."""
    assert lib.mindie_wl_abi_version() == MIN_ABI_VERSION == 6
    assert lib.mindie_wl_schema_version() == 7
    name = _unique("ab")
    shm = WorkloadShm.create_v4(name, 4, lib=lib)
    try:
        assert shm.read_header()["schema_version"] == SCHEMA_VERSION == 7
        assert lib.mindie_wl_epoch(shm.handle, 0) == int(shm.epoch[16:], 16)
        assert lib.mindie_wl_epoch(shm.handle, -1) == int(shm.epoch[:16], 16)
    finally:
        shm.close(unlink=True)


@pytest.mark.parametrize("max_entries", [0, DEFAULT_WORKLOAD_SHM_MAX_ENTRIES + 1, 1 << 32])
def test_native_create_rejects_invalid_capacity_before_ffi_conversion(lib, max_entries):
    """The Python boundary rejects zero and over-capacity values without uint32 wrapping."""
    with pytest.raises(ValueError, match="max_entries"):
        WorkloadShm.create_v4(_unique("cap"), max_entries, lib=lib)


def test_native_load_entries_rejects_over_capacity_before_allocation(lib):
    """A corrupt header count cannot turn into a giant ctypes row array."""
    shm = WorkloadShm.create_v4(_unique("rows"), 4, lib=lib)
    try:
        with pytest.raises(NativeWorkloadShmError, match="outside product capacity"):
            shm.load_entries(DEFAULT_WORKLOAD_SHM_MAX_ENTRIES + 1)
    finally:
        shm.close(unlink=True)


def test_native_writer_roundtrips_to_python_reader(lib):
    """Rust schema-7 snapshot -> production Python reader."""
    name = _unique("rt")
    shm = WorkloadShm.create_v4(name, 16, lib=lib)
    try:
        shm.write_snapshot_v4(
            [
                (1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 7.0),
                (1, 11, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 8.0),
                (2, 20, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 9.0),
            ],
            bump_instance_version=True,
        )
        shm.heartbeat()

        header = shm.read_header()
        assert header["schema_version"] == 7
        assert header["sequence"] % 2 == 0
        assert header["entry_count"] == 3
        assert header["instance_version"] == 1
        assert header["heartbeat"] == 1

        (instance_version, stale), cache = _read_with_python(name)
        assert instance_version == 1
        assert stale is False
        assert cache.patched == {
            (1, 10): (PDRole.ROLE_P, 7.0),
            (1, 11): (PDRole.ROLE_P, 8.0),
            (2, 20): (PDRole.ROLE_P, 9.0),
        }
    finally:
        shm.close(unlink=True)


def test_reader_retries_transient_load_failure(lib, monkeypatch):
    """A transient ctypes read failure is retried and never published as an empty snapshot."""
    name = _unique("trf")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    reader = WorkloadSharedMemoryReader(name)
    try:
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 5.0)])
        reader.attach()
        cache = _FakeCache()
        assert reader.read_and_patch_cache(cache) == (1, False)
        original = reader.native.load_entries
        attempts = 0

        def flaky_load(entry_count, *, metrics=True):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise NativeWorkloadShmError("transient load failure")
            return original(entry_count, metrics=metrics)

        monkeypatch.setattr(reader.native, "load_entries", flaky_load)
        assert reader.read_and_patch_cache(cache) == (1, False)
        assert attempts == 2
        assert cache.patched == {(1, 10): (PDRole.ROLE_P, 5.0)}
    finally:
        reader.detach()
        shm.close(unlink=True)


def test_reader_preserves_previous_snapshot_after_permanent_load_failure(lib, monkeypatch):
    """Exhausted load retries retain prior slot metadata/workload and heartbeat state."""
    name = _unique("prf")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    reader = WorkloadSharedMemoryReader(name)
    try:
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 5.0)])
        reader.attach()
        cache = _FakeCache()
        assert reader.read_and_patch_cache(cache) == (1, False)
        previous_meta = reader.entry_meta(1, 10).copy()

        def failed_load(_entry_count, *, metrics=True):
            del metrics
            raise NativeWorkloadShmError("permanent load failure")

        monkeypatch.setattr(reader.native, "load_entries", failed_load)
        assert reader.read_and_patch_cache(cache) == (None, False)
        assert cache.patched == {(1, 10): (PDRole.ROLE_P, 5.0)}
        assert reader.entry_meta(1, 10) == previous_meta
    finally:
        reader.detach()
        shm.close(unlink=True)


def test_reader_rejects_stable_row_count_mismatch(lib):
    """A stable header paired with truncated rows is rejected rather than clearing the cache."""
    name = _unique("mismatch")
    shm = WorkloadShm.create_v4(name, 4, lib=lib)
    reader = WorkloadSharedMemoryReader(name)
    try:
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 5.0)])
        reader.attach()
        cache = _FakeCache()
        assert reader.read_and_patch_cache(cache) == (1, False)
        previous_meta = reader.entry_meta(1, 10).copy()
        # Five is below the product cap but beyond this segment's four physical slots.
        _poke_entry_count(name, 5)
        assert reader.read_and_patch_cache(cache) == (None, False)
        assert cache.patched == {(1, 10): (PDRole.ROLE_P, 5.0)}
        assert reader.entry_meta(1, 10) == previous_meta
    finally:
        reader.detach()
        shm.close(unlink=True)


def test_reader_accepts_legal_empty_snapshot(lib):
    """An actual zero-entry snapshot remains a valid empty result, distinct from read failure."""
    name = _unique("empty")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    reader = WorkloadSharedMemoryReader(name)
    try:
        reader.attach()
        cache = _FakeCache()
        assert reader.read_and_patch_cache(cache) == (0, False)
        assert cache.patched == {}
    finally:
        reader.detach()
        shm.close(unlink=True)


def test_native_odd_sequence_is_rejected_then_accepted(lib):
    """A mid-commit odd seqlock is refused by readers; a subsequent commit makes it readable."""
    name = _unique("od")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    try:
        _poke_sequence(name, 1)
        assert shm.read_header()["sequence"] % 2 == 1

        (instance_version, stale), cache = _read_with_python(name)
        assert instance_version is None
        assert cache.patched == {}

        shm.write_snapshot_v4(
            [(1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 5.0)],
            bump_instance_version=True,
        )
        assert shm.read_header()["sequence"] % 2 == 0

        (instance_version2, _), cache2 = _read_with_python(name)
        assert instance_version2 == 1
        assert cache2.patched == {(1, 10): (PDRole.ROLE_P, 5.0)}
    finally:
        shm.close(unlink=True)


def test_staging_and_failed_snapshot_do_not_leave_sequence_odd(lib):
    """Staging entries or failing pre-commit validation must never block readers with an odd seqlock."""
    name = _unique("stg")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    try:
        shm.write_snapshot_v4([(1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 5.0)])
        seq_before = shm.read_header()["sequence"]
        assert seq_before % 2 == 0

        # Calling snapshot_begin without committing must leave sequence even and readable.
        shm.snapshot_begin()
        assert shm.read_header()["sequence"] == seq_before
        (instance_version, stale), cache = _read_with_python(name)
        assert instance_version == 1
        assert stale is False
        assert cache.patched == {(1, 10): (PDRole.ROLE_P, 5.0)}

        # Non-contiguous slot fails with BadArg and must leave sequence unchanged.
        status = lib.mindie_wl_snapshot_write_entry_v4(
            shm._handle, 2, 1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 0.0
        )
        assert status == STATUS_BAD_ARG
        assert shm.read_header()["sequence"] == seq_before

        # The declared count and physical capacity have different failure modes.
        with pytest.raises(NativeWorkloadShmError, match="BadArg"):
            shm.snapshot_commit(1)
        shm.snapshot_begin()
        with pytest.raises(NativeWorkloadShmError, match="NoSpace"):
            shm.snapshot_commit(9)
        assert shm.read_header()["sequence"] == seq_before

        # A Python exception midway through staging must also leave sequence even and readable.
        with pytest.raises(ValueError):
            shm.write_snapshot_v4([(1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, "not-a-float")])  # type: ignore[list-item]
        assert shm.read_header()["sequence"] == seq_before
        (instance_version2, stale2), cache2 = _read_with_python(name)
        assert instance_version2 == 1
        assert stale2 is False
        assert cache2.patched == {(1, 10): (PDRole.ROLE_P, 5.0)}

        # Failed validate_plan (live migration) must leave sequence completely untouched.
        with pytest.raises(NativeWorkloadShmError, match="BadArg"):
            shm.write_snapshot_v4(
                [
                    (0, 0, 0, 0, 0, 0.0),
                    (1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 0.0),
                ]
            )
        assert shm.read_header()["sequence"] == seq_before
    finally:
        shm.close(unlink=True)


def test_heartbeat_stale_detected_even_when_sequence_stuck_odd(lib):
    """Staleness must be detectable even while sequence is stuck odd (writer crashed mid-commit,
    entries permanently unreadable).
    """
    from motor.coordinator.scheduler.runtime.workload_shm.layout import HEARTBEAT_STALE_SEC

    name = _unique("hbo")
    shm = WorkloadShm.create_v4(name, 4, lib=lib)
    shm.heartbeat()  # bump once, like the real _heartbeat_loop does right after start_control_plane
    reader = WorkloadSharedMemoryReader(name)
    reader.attach()
    try:
        cache = _FakeCache()
        _instance_version, stale = reader.read_and_patch_cache(cache)
        assert stale is False

        # Simulate elapsed time past the staleness threshold with no new heartbeat in between.
        reader._last_heartbeat_time -= HEARTBEAT_STALE_SEC + 1.0

        # Simulate writer crashing mid-commit with sequence stuck odd: entries unreadable.
        _poke_sequence(name, shm.read_header()["sequence"] + 1)
        assert shm.read_header()["sequence"] % 2 == 1

        instance_version2, stale2 = reader.read_and_patch_cache(cache)
        assert instance_version2 is None  # entries still unreadable, as before
        assert stale2 is True  # but heartbeat staleness must still be detected
    finally:
        reader.detach()
        shm.close(unlink=True)


def test_native_create_v4_recovers_from_orphan(lib):
    """Creating over an existing (orphaned) segment unlinks and recreates it."""
    name = _unique("or")
    first = WorkloadShm.create_v4(name, 4, lib=lib)
    first.write_snapshot_v4([(1, 10, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 1.0)])
    first.close(unlink=False)

    second = WorkloadShm.create_v4(name, 4, lib=lib)
    try:
        second.write_snapshot_v4([(2, 20, pdrole_to_shm_role(PDRole.ROLE_P), 0, FLAG_VALID, 2.0)])
        (_, _), cache = _read_with_python(name)
        assert cache.patched == {(2, 20): (PDRole.ROLE_P, 2.0)}
    finally:
        second.close(unlink=True)


def test_missing_library_raises_clear_error():
    """A missing .so must raise NativeWorkloadShmUnavailable (no silent fallback)."""
    with pytest.raises(NativeWorkloadShmUnavailable) as exc:
        load_native_library(path="/nonexistent/does-not-exist/libmindie_workload_shm.so")
    assert native._LIB_BASENAME in str(exc.value)


def _poke_schema_version(name: str, schema: int) -> None:
    """Overwrite header schema_version (offset 4, little-endian u16) on a live POSIX SHM."""
    libc = ctypes.CDLL(None)
    shm_open = libc.shm_open
    shm_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint]
    shm_open.restype = ctypes.c_int
    posix_name = name if name.startswith("/") else f"/{name}"
    fd = shm_open(posix_name.encode("utf-8"), os.O_RDWR, 0o600)
    if fd < 0:
        raise OSError("shm_open failed while poking schema_version")
    try:
        mm = mmap.mmap(fd, 8)
        try:
            mm[4:6] = schema.to_bytes(2, "little")
        finally:
            mm.close()
    finally:
        os.close(fd)


def _poke_sequence(name: str, sequence: int) -> None:
    """Overwrite header sequence (offset 8, little-endian i64) on a live POSIX SHM."""
    libc = ctypes.CDLL(None)
    shm_open = libc.shm_open
    shm_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint]
    shm_open.restype = ctypes.c_int
    posix_name = name if name.startswith("/") else f"/{name}"
    fd = shm_open(posix_name.encode("utf-8"), os.O_RDWR, 0o600)
    if fd < 0:
        raise OSError("shm_open failed while poking sequence")
    try:
        mm = mmap.mmap(fd, 16)
        try:
            mm[8:16] = sequence.to_bytes(8, "little", signed=True)
        finally:
            mm.close()
    finally:
        os.close(fd)


def _poke_entry_count(name: str, entry_count: int) -> None:
    """Set a bounded but physically impossible entry count in this isolated test."""
    libc = ctypes.CDLL(None)
    shm_open = libc.shm_open
    shm_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint]
    shm_open.restype = ctypes.c_int
    posix_name = name if name.startswith("/") else f"/{name}"
    fd = shm_open(posix_name.encode("utf-8"), os.O_RDWR, 0o600)
    if fd < 0:
        raise OSError("shm_open failed while setting entry_count")
    try:
        mm = mmap.mmap(fd, 24)
        try:
            mm[16:20] = entry_count.to_bytes(4, "little")
        finally:
            mm.close()
    finally:
        os.close(fd)


def _poke_stats_tag(name: str, tag: int) -> None:
    """Set the slot-0 stats tag in this isolated integration test."""
    libc = ctypes.CDLL(None)
    shm_open = libc.shm_open
    shm_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint]
    shm_open.restype = ctypes.c_int
    posix_name = name if name.startswith("/") else f"/{name}"
    fd = shm_open(posix_name.encode("utf-8"), os.O_RDWR, 0o600)
    if fd < 0:
        raise OSError("shm_open failed while setting stats tag")
    try:
        mm = mmap.mmap(fd, HEADER_SIZE + ENTRY_SIZE)
        try:
            stats_tag_offset = HEADER_SIZE + 32 + 8
            mm[stats_tag_offset : stats_tag_offset + 8] = tag.to_bytes(8, "little")
        finally:
            mm.close()
    finally:
        os.close(fd)


def test_schema_mismatch_is_refused(lib):
    """A non-schema-7 header is refused by the Reader (runtime guard; attach-time gate is
    covered by the Rust `attach_refuses_foreign_schema` test).
    """
    name = _unique("sm")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    reader = WorkloadSharedMemoryReader(name)
    try:
        shm.write_snapshot_v4([(1, 10, 0, 0, FLAG_VALID, 7.0)])
        # Attach while the header is still valid; poke the schema afterwards so the
        # refusal happens on the read path, not at attach.
        reader.attach()
        _poke_schema_version(name, 4)
        cache = _FakeCache()
        instance_version, _stale = reader.read_and_patch_cache(cache, role=None)
        assert instance_version is None
        assert cache.patched == {}
    finally:
        reader.detach()
        shm.close(unlink=True)


def test_native_stats_tag_mismatch_invalidates_metrics_row(lib):
    """A stats word from another slot generation must expose zero metrics and an invalid row."""
    name = _unique("stats")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    try:
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0)])
        assert shm.cas_add(1, 10, 1, 0.0, 1.0, slot=0)[0] == STATUS_OK
        _poke_stats_tag(name, 2)
        row = shm.load_entry(0)
        assert not row["flags"] & FLAG_VALID
        assert row["total_requests"] == 0
    finally:
        shm.close(unlink=True)


def test_attach_refuses_foreign_schema(lib):
    """Attaching to a segment carrying a foreign schema version fails loudly (SCHEMA_MISMATCH):
    an old writer and a new reader disagree on the entry stride and would corrupt counters.
    """
    name = _unique("sgate")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    try:
        _poke_schema_version(name, 4)
        with pytest.raises(NativeWorkloadShmError):
            WorkloadSharedMemoryReader(name).attach()
    finally:
        shm.close(unlink=True)


def _single_entry_segment(lib, tag: str) -> WorkloadShm:
    shm = WorkloadShm.create_v4(_unique(tag), 8, lib=lib)
    shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, 0, 0.0)])
    return shm


def _cas_add_until_ok(shm: WorkloadShm, instance_id: int, endpoint_id: int, slot_tag: int, delta: float) -> float:
    """Test-only: retry the same slot on CHANGED. Production allocate must not do this."""
    expected = 0.0
    for _ in range(1000):
        status, actual = shm.cas_add(instance_id, endpoint_id, slot_tag, expected, delta, slot=0)
        if status == STATUS_OK:
            return actual
        if status == STATUS_CHANGED:
            expected = actual
            continue
        raise NativeWorkloadShmError(f"cas_add refused: status={status}")
    raise NativeWorkloadShmError("cas_add did not converge after 1000 retries")


def test_snapshot_v4_does_not_clobber_cas_tokens(lib):
    """Membership rewrite must not store stale caller tokens over a live pair."""
    shm = _single_entry_segment(lib, "clob")
    try:
        assert shm.cas_add(1, 10, 1, 0.0, 11.0, slot=0)[0] == STATUS_OK
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0)])
        assert shm.load_entry(0)["active_tokens"] == 11.0
        status, _ = shm.cas_add(1, 10, 1, 11.0, float("nan"), slot=0)
        assert status == STATUS_BAD_ARG
        status, _ = shm.cas_add(1, 10, 1, 11.0, -1.0, slot=0)
        assert status == STATUS_BAD_ARG
        assert shm.load_entry(0)["active_tokens"] == 11.0
        status, _ = shm.cas_sub_floor0(1, 10, 1, float("nan"), slot=0)
        assert status == STATUS_BAD_ARG
        assert shm.load_entry(0)["active_tokens"] == 11.0
    finally:
        shm.close(unlink=True)


def test_snapshot_v4_rejects_live_migration(lib):
    """Moving a live pair would lose writes and invalidate in-flight receipts."""
    shm = WorkloadShm.create_v4(_unique("mv"), 8, lib=lib)
    try:
        shm.write_snapshot_v4(
            [
                (1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
                (2, 20, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
            ]
        )
        assert shm.cas_add(2, 20, 1, 0.0, 7.0, slot=1)[0] == STATUS_OK
        with pytest.raises(NativeWorkloadShmError, match="BadArg"):
            shm.write_snapshot_v4([(2, 20, ROLE_PREFILL, 0, FLAG_VALID, 0.0)])
        assert shm.read_header()["sequence"] % 2 == 0
        entry = shm.load_entry(1)
        assert entry["instance_id"] == 2
        assert entry["endpoint_id"] == 20
        assert entry["active_tokens"] == 7.0
    finally:
        shm.close(unlink=True)


def test_cas_add_ok_then_changed(lib):
    """expected match -> OK and value increments; stale expected -> CHANGED with fresh value, no add."""
    shm = _single_entry_segment(lib, "ok")
    try:
        status, actual = shm.cas_add(1, 10, 1, expected=0.0, delta=3.0, slot=0)
        assert status == STATUS_OK
        assert actual == 3.0
        status, actual = shm.cas_add(1, 10, 1, expected=0.0, delta=100.0, slot=0)
        assert status == STATUS_CHANGED
        assert actual == 3.0
    finally:
        shm.close(unlink=True)


def test_cas_sub_floor0(lib):
    """Release path floors at 0 and never goes negative."""
    shm = _single_entry_segment(lib, "floor0")
    try:
        assert shm.cas_add(1, 10, 1, 0.0, 5.0, slot=0)[0] == STATUS_OK
        status, actual = shm.cas_sub_floor0(1, 10, 1, 9.0, slot=0)
        assert status == STATUS_OK
        assert actual == 0.0
    finally:
        shm.close(unlink=True)


def test_total_requests_is_monotonic(lib):
    """total_requests (stat="total_cnt" source) increments per allocation, never on release."""
    shm = _single_entry_segment(lib, "total")
    try:
        for _ in range(3):
            assert shm.cas_add(1, 10, 1, 0.0, 1.0, slot=0)[0] == STATUS_OK
            # Release the tokens so the next allocation's expected matches again.
            assert shm.cas_sub_floor0(1, 10, 1, 1.0, slot=0)[0] == STATUS_OK
            assert shm.load_entry(0)["request_count"] == 0
        assert shm.load_entry(0)["total_requests"] == 3
        # Release with no in-flight tokens: floors at 0, cumulative untouched.
        assert shm.cas_sub_floor0(1, 10, 1, 1.0, slot=0)[0] == STATUS_BAD_ARG
        assert shm.load_entry(0)["total_requests"] == 3
    finally:
        shm.close(unlink=True)


def test_snapshot_preserves_total_requests_across_refresh_and_shrink(lib):
    """Membership refresh must not reset total_requests; a moved pair carries it; a
    removed-then-re-added pair restarts at 0 (per-endpoint lifetime semantics).
    """
    shm = WorkloadShm.create_v4(_unique("trsnap"), 8, lib=lib)
    try:
        shm.write_snapshot_v4(
            [
                (1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
                (2, 20, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
            ]
        )
        assert shm.cas_add(1, 10, 1, 0.0, 1.0, slot=0)[0] == STATUS_OK
        assert shm.cas_add(2, 20, 1, 0.0, 1.0, slot=1)[0] == STATUS_OK
        # Same-slot refresh: counters preserved.
        shm.write_snapshot_v4(
            [
                (1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
                (2, 20, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
            ]
        )
        assert shm.load_entry(0)["total_requests"] == 1
        assert shm.load_entry(1)["total_requests"] == 1
        # Shrinking the suffix preserves the surviving slot.
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0)])
        moved = shm.load_entry(0)
        assert (moved["instance_id"], moved["endpoint_id"]) == (1, 10)
        assert moved["request_count"] == 1
        assert moved["total_requests"] == 1
    finally:
        shm.close(unlink=True)


def test_blocked_flag_is_final_gate(lib):
    """set_blocked makes cas_add refuse (BLOCKED); clearing it re-enables allocation (C3)."""
    shm = _single_entry_segment(lib, "blocked")
    try:
        assert shm.set_blocked(1, True) == 1
        status, actual = shm.cas_add(1, 10, 1, 0.0, 1.0, slot=0)
        assert status == STATUS_BLOCKED
        assert actual == 0.0
        shm.set_blocked(1, False)
        assert shm.cas_add(1, 10, 1, 0.0, 1.0, slot=0)[0] == STATUS_OK
    finally:
        shm.close(unlink=True)


def test_tag_mismatch_is_slot_invalid(lib):
    """A stale physical tag (slot reused) yields SLOT_INVALID, guarding against ABA."""
    shm = _single_entry_segment(lib, "gen")
    try:
        status, _ = shm.cas_add(1, 10, 2, 0.0, 1.0, slot=0)
        assert status == STATUS_SLOT_INVALID
    finally:
        shm.close(unlink=True)


def test_cas_add_until_ok_retries_on_changed(lib):
    """The CAS-expected retry helper converges even when the starting expected is stale."""
    shm = _single_entry_segment(lib, "retry")
    try:
        shm.cas_add(1, 10, 1, 0.0, 7.0, slot=0)
        final = _cas_add_until_ok(shm, 1, 10, 1, 5.0)
        assert final == 12.0
    finally:
        shm.close(unlink=True)


def _cas_worker(name: str, instance_id: int, endpoint_id: int, slot_tag: int, count: int) -> None:
    """Child process: attach the shared segment and CAS-add `count` times with retry-on-Changed."""
    # Spawned child has a fresh interpreter; re-import is required.
    from motor.coordinator.scheduler.runtime.workload_shm.native import (  # pylint: disable=reimported
        STATUS_CHANGED as _CHANGED,
        STATUS_OK as _OK,
        WorkloadShm as _WorkloadShm,
        load_native_library as _load,
    )

    shm = _WorkloadShm.attach(name, lib=_load())
    try:
        for _ in range(count):
            expected = 0.0
            for _ in range(1000):
                status, actual = shm.cas_add(instance_id, endpoint_id, slot_tag, expected, 1.0, slot=0)
                if status == _OK:
                    break
                if status == _CHANGED:
                    expected = actual
                    continue
                raise RuntimeError(f"cas_add refused: status={status}")
            else:
                raise RuntimeError("cas_add did not converge")
    finally:
        shm.close(unlink=False)


def test_multiprocess_cas_conserves_total(lib):
    """R1 core (A2): N spawned processes each add 1.0 M times; final == N*M exactly (no lost updates)."""
    ctx = multiprocessing.get_context("spawn")
    name = _unique("conserve")
    shm = WorkloadShm.create_v4(name, 8, lib=lib)
    n_procs = 4
    per_proc = 500
    try:
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, 0, 0.0)])
        procs = [ctx.Process(target=_cas_worker, args=(name, 1, 10, 1, per_proc)) for _ in range(n_procs)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=120)
            assert p.exitcode == 0, f"worker exited with {p.exitcode}"
        row = shm.load_entry(0)
        assert row["request_count"] == row["total_requests"] == n_procs * per_proc
        total = row["active_tokens"]
        assert total == float(n_procs * per_proc)
    finally:
        shm.close(unlink=True)


def test_load_entries_matches_per_slot_and_cas_uses_slot(lib):
    """One FFI refresh must equal N load_entry calls; cas_add with a stale slot is SLOT_INVALID."""
    assert ctypes.sizeof(native._ScoreEntry) == 32
    assert ctypes.sizeof(native._LoadedEntry) == 40
    shm = WorkloadShm.create_v4(_unique("batch"), 16, lib=lib)
    try:
        shm.write_snapshot_v4(
            [
                (1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
                (2, 20, ROLE_PREFILL, 0, FLAG_VALID, 0.0),
            ]
        )
        batched = shm.load_entries(2)
        assert shm.load_entries(2, metrics=False) == [
            {key: value for key, value in row.items() if key != "total_requests"} for row in batched
        ]
        with pytest.raises(native.NativeWorkloadShmError, match="NoSpace"):
            shm.load_entries(1, metrics=False)
        assert [row["slot"] for row in batched] == [0, 1]
        assert batched[0]["instance_id"] == 1
        assert batched[1]["instance_id"] == 2
        assert batched[0]["active_tokens"] == shm.load_entry(0)["active_tokens"]
        status, actual = shm.cas_add(1, 10, 1, 0.0, 3.0, slot=0)
        assert status == STATUS_OK
        assert actual == 3.0
        status, _ = shm.cas_add(1, 10, 1, 3.0, 1.0, slot=1)
        assert status == STATUS_SLOT_INVALID
    finally:
        shm.close(unlink=True)


@pytest.mark.parametrize("n_slots", [1, 100, 1000, 10240])
def test_load_entries_scales_with_live_slot_count(lib, n_slots):
    """Batch load of N live slots (reviewer 1/100/1000/10240) returns N rows in one FFI."""
    shm = WorkloadShm.create_v4(_unique(f"n{n_slots}"), n_slots, lib=lib)
    try:
        entries = [(i + 1, i + 1, ROLE_PREFILL, 0, FLAG_VALID, 0.0) for i in range(n_slots)]
        shm.write_snapshot_v4(entries)
        loaded = shm.load_entries(n_slots)
        assert len(loaded) == n_slots
        assert loaded[0]["slot"] == 0
        assert loaded[-1]["slot"] == n_slots - 1
        assert loaded[-1]["instance_id"] == n_slots
    finally:
        shm.close(unlink=True)


@pytest.mark.parametrize("retire", ["replace", "hole", "shrink"])
def test_old_ticket_cannot_charge_or_debit_reused_slot(lib, retire):
    """Reuse (including a same-ID return) cannot revive a previously scored zero or its receipt."""
    shm = _single_entry_segment(lib, "reuse")
    try:
        tag = shm.load_entry(0)["slot_tag"]
        if retire == "hole":
            shm.write_snapshot_v4([(0, 0, 0, 0, 0, 0.0)])
            assert not shm.load_entry(0)["flags"] & FLAG_VALID
        elif retire == "shrink":
            shm.write_snapshot_v4([])
            with pytest.raises(NativeWorkloadShmError, match="SlotInvalid"):
                shm.load_entry(0)
        shm.write_snapshot_v4([(2, 20, ROLE_PREFILL, 0, FLAG_VALID, 0.0)])
        b = shm.load_entry(0)
        assert b["slot_tag"] == tag + 1
        assert shm.cas_add(1, 10, tag, 0, 40, slot=0)[0] == STATUS_SLOT_INVALID
        assert shm.load_entry(0) == b
        shm.write_snapshot_v4([(1, 10, ROLE_PREFILL, 0, FLAG_VALID, 0.0)])
        assert shm.cas_add(1, 10, tag, 0, 40, slot=0)[0] == STATUS_SLOT_INVALID
        assert shm.cas_add(1, 10, tag + 2, 0, 80.125, slot=0)[0] == STATUS_OK
        before = shm.load_entry(0)
        assert shm.cas_sub_floor0(1, 10, tag, 40, slot=0)[0] == STATUS_SLOT_INVALID
        assert shm.load_entry(0) == before
    finally:
        shm.close(unlink=True)


def test_count_guard_and_zero_load_are_atomic(lib):
    """Equal tokens with a different count must reject a stale score without a rollback."""
    shm = _single_entry_segment(lib, "guard")
    try:
        tag = shm.load_entry(0)["slot_tag"]
        assert shm.cas_add(1, 10, tag, 0, 0, slot=0, expected_request_count=0) == (STATUS_OK, 0)
        before = shm.load_entry(0)
        assert before["request_count"] == before["total_requests"] == 1
        assert shm.cas_add(1, 10, tag, 0, 40, slot=0, expected_request_count=0) == (STATUS_CHANGED, 0)
        for bad in (True, -1, 2**32):
            assert shm.cas_add(1, 10, tag, 0, 1, slot=0, expected_request_count=bad)[0] == STATUS_BAD_ARG
        assert shm.load_entry(0) == before
        shm.set_blocked(1, True)
        assert shm.cas_sub_floor0(1, 10, tag, 0, slot=0)[0] == STATUS_OK
        assert shm.load_entry(0)["request_count"] == 0
        assert shm.load_entry(0)["total_requests"] == 1
    finally:
        shm.close(unlink=True)
