# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import hashlib
from unittest.mock import patch

import pytest

from motor.common.etcd.persistent_state import PersistentState


def _make_state(**overrides):
    defaults = {
        "data": {"key": "value"},
        "version": 1,
        "timestamp": 1710000000.0,
        "checksum": "",
    }
    defaults.update(overrides)
    state = PersistentState(**defaults)
    if not defaults["checksum"]:
        state.checksum = state.calculate_checksum()
    return state


class TestPersistentStateChecksum:
    def test_calculate_checksum_is_deterministic(self):
        state = _make_state()
        first = state.calculate_checksum()
        second = state.calculate_checksum()
        assert first == second
        assert len(first) == 64

    def test_calculate_checksum_changes_when_data_changes(self):
        state_a = _make_state(data={"a": 1})
        state_b = _make_state(data={"b": 2})
        assert state_a.calculate_checksum() != state_b.calculate_checksum()

    def test_calculate_checksum_exception_returns_empty_string(self):
        state = _make_state()
        with patch("motor.common.etcd.persistent_state.hashlib.sha256", side_effect=RuntimeError("hash error")):
            assert state.calculate_checksum() == ""


class TestPersistentStateValidation:
    def test_is_valid_with_matching_checksum(self):
        state = _make_state()
        assert state.is_valid() is True

    def test_is_valid_with_mismatched_checksum(self):
        state = _make_state(checksum="deadbeef")
        assert state.is_valid() is False

    def test_is_valid_when_checksum_calculation_raises(self):
        state = _make_state()
        with patch.object(
            PersistentState,
            "calculate_checksum",
            side_effect=RuntimeError("boom"),
        ):
            assert state.is_valid() is False

    def test_checksum_matches_manual_sha256(self):
        data = {"instance": 1}
        version = 2
        timestamp = 12345.6
        expected = hashlib.sha256(f"{str(list(data.items()))}{version}{timestamp}".encode()).hexdigest()
        state = PersistentState(data=data, version=version, timestamp=timestamp, checksum=expected)
        assert state.is_valid() is True

    @pytest.mark.parametrize(
        "data,version,timestamp",
        [
            ({}, 0, 0.0),
            ({"nested": {"x": 1}}, 10, 9999999999.0),
        ],
    )
    def test_roundtrip_checksum_for_varied_payloads(self, data, version, timestamp):
        state = PersistentState(data=data, version=version, timestamp=timestamp, checksum="")
        state.checksum = state.calculate_checksum()
        assert state.is_valid() is True
