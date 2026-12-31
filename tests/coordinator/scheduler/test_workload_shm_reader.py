# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 license for more details.

"""Tests for WorkloadSharedMemoryReader snapshots and role mapping. Roundtrip/CAS live in sibling files."""

import unittest
from unittest.mock import Mock

from motor.coordinator.scheduler.runtime.workload_shm.native import NativeWorkloadShmError
from motor.coordinator.scheduler.runtime.workload_shm.reader import WorkloadSharedMemoryReader, _shm_role_to_pdrole
from motor.common.resources.instance import PDRole
from motor.coordinator.scheduler.runtime.workload_shm.layout import (
    ROLE_PREFILL,
    ROLE_DECODE,
    ROLE_HYBRID,
    FLAG_VALID,
    SCHEMA_VERSION,
)


class TestShmRoleToPDRole(unittest.TestCase):
    """Test _shm_role_to_pdrole mapping function."""

    def test_role_prefill(self):
        """ROLE_PREFILL maps to PDRole.ROLE_P."""
        self.assertEqual(_shm_role_to_pdrole(ROLE_PREFILL), PDRole.ROLE_P)

    def test_role_decode(self):
        """ROLE_DECODE maps to PDRole.ROLE_D."""
        self.assertEqual(_shm_role_to_pdrole(ROLE_DECODE), PDRole.ROLE_D)

    def test_role_hybrid_unknown(self):
        """ROLE_HYBRID and unknown values map to PDRole.ROLE_U."""
        self.assertEqual(_shm_role_to_pdrole(ROLE_HYBRID), PDRole.ROLE_U)
        self.assertEqual(_shm_role_to_pdrole(99), PDRole.ROLE_U)


class TestShmReaderSnapshots(unittest.TestCase):
    def setUp(self):
        self.reader = WorkloadSharedMemoryReader("test")
        self.cache = Mock()
        self.native = Mock()
        self.reader._native = self.native
        self.header = dict(schema_version=SCHEMA_VERSION, heartbeat=1, sequence=2, entry_count=2, instance_version=1)
        self.native.read_header.return_value = self.header
        base = dict(instance_id=7, slot_tag=1, flags=FLAG_VALID, role=ROLE_PREFILL, active_tokens=10)
        self.entries = [dict(base, endpoint_id=i, slot=i) for i in range(2)]
        self.native.load_entries.return_value = self.entries
        self.assertEqual(self.reader.read_and_patch_cache(self.cache), (1, False))
        self.cache.reset_mock()
        self.header.update(sequence=4, instance_version=2, heartbeat=2)

    def _assert_snapshot_preserved(self):
        self.assertEqual(self.reader.read_and_patch_cache(self.cache), (None, False))
        self.cache.patch_workload_from_shm.assert_not_called()
        for i, entry in enumerate(self.entries):
            self.assertEqual(self.reader.entry_meta(7, i), entry)

    def test_native_failure_preserves_slots_until_recovery(self):
        self.native.load_entries.side_effect = NativeWorkloadShmError("read failed")
        self._assert_snapshot_preserved()
        self.native.load_entries.side_effect = None
        fresh = [dict(entry, slot_tag=2, active_tokens=20) for entry in self.entries]
        self.native.load_entries.return_value = fresh
        self.assertEqual(self.reader.read_and_patch_cache(self.cache), (2, False))
        for i, entry in enumerate(fresh):
            self.assertEqual(self.reader.entry_meta(7, i), entry)
            self.cache.patch_workload_from_shm.assert_any_call(7, i, PDRole.ROLE_P, 20.0)

    def test_short_reads_never_patch_partial_tokens_or_slots(self):
        for rows in ([], [dict(self.entries[0], active_tokens=100)]):
            with self.subTest(count=len(rows)):
                self.native.load_entries.return_value = rows
                self._assert_snapshot_preserved()

    def test_stable_empty_pool_clears_slots(self):
        self.header.update(entry_count=0)
        self.native.load_entries.return_value = []
        self.assertEqual(self.reader.read_and_patch_cache(self.cache), (2, False))
        self.cache.patch_workload_from_shm.assert_not_called()
        for i in range(2):
            self.assertIsNone(self.reader.entry_meta(7, i))


class TestWorkloadSharedMemoryReaderSnapshot(unittest.TestCase):
    """Regression coverage for the reader's stable-header sampling order."""

    def test_first_header_is_reused_for_snapshot_attempt(self):
        native = Mock()
        native.read_header.side_effect = [
            {
                "schema_version": SCHEMA_VERSION,
                "sequence": 0,
                "entry_count": 0,
                "instance_version": 4,
                "heartbeat": 9,
            },
            {
                "schema_version": SCHEMA_VERSION,
                "sequence": 0,
                "entry_count": 0,
                "instance_version": 4,
                "heartbeat": 10,
            },
        ]
        native.load_entries.return_value = []
        reader = WorkloadSharedMemoryReader("/workload-test")
        reader._native = native

        instance_version, heartbeat_stale = reader.read_and_patch_cache(Mock())

        self.assertEqual((instance_version, heartbeat_stale), (4, False))
        self.assertEqual(reader._last_heartbeat_value, 9)
        self.assertEqual(native.read_header.call_count, 2)
