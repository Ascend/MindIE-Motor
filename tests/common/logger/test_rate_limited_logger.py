# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of MulanPSL2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Unit tests for motor.common.logger.rate_limited_logger (#411)."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, call, patch

from motor.common.logger.rate_limited_logger import RateLimitedLogger


def _logger() -> MagicMock:
    mock = MagicMock()
    # Ensure level methods exist (getattr fallback uses .error).
    mock.debug = MagicMock()
    mock.info = MagicMock()
    mock.warning = MagicMock()
    mock.error = MagicMock()
    return mock


class TestErrorWindow:
    def test_first_occurrence_emits_immediately(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.error_window("k1", "boom", window_sec=10)
        logger.error.assert_called_once_with("%s", "boom")

    def test_suppresses_inside_window(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", side_effect=[100.0, 105.0]):
            rl.error_window("k1", "boom", window_sec=10)
            rl.error_window("k1", "boom", window_sec=10)
        assert logger.error.call_count == 1

    def test_emits_summary_when_window_expires(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch(
            "motor.common.logger.rate_limited_logger.time.time",
            side_effect=[100.0, 105.0, 111.0],
        ):
            rl.error_window("k1", "boom", window_sec=10)
            rl.error_window("k1", "boom", window_sec=10)
            rl.error_window("k1", "boom", window_sec=10)
        assert logger.error.call_count == 2
        summary = logger.error.call_args_list[1]
        assert summary == call("%s", "boom (last 11s saw 3 occurrences)")

    def test_keys_are_isolated(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.error_window("a", "msg-a", window_sec=10)
            rl.error_window("b", "msg-b", window_sec=10)
        assert logger.error.call_args_list == [call("%s", "msg-a"), call("%s", "msg-b")]

    def test_level_switch_and_sticky_window_level(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch(
            "motor.common.logger.rate_limited_logger.time.time",
            side_effect=[100.0, 105.0, 120.0],
        ):
            rl.error_window("k1", "warn", window_sec=10, level="WARNING")
            # Inside window: still warning method even if later call asks ERROR.
            rl.error_window("k1", "warn", window_sec=10, level="ERROR")
            rl.error_window("k1", "warn", window_sec=10, level="ERROR")
        logger.warning.assert_any_call("%s", "warn")
        assert logger.warning.call_count == 2  # first + summary
        logger.error.assert_not_called()


class TestRecordSuccessAndEmitPeriodic:
    def test_periodic_summary_after_interval(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.record_success("ok")
            rl.record_success("ok")
            rl.emit_periodic("ok", "succeeded {count} times", interval_sec=60)
        logger.info.assert_not_called()

        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=170.0):
            rl.emit_periodic("ok", "succeeded {count} times", interval_sec=60)
        logger.info.assert_called_once_with("succeeded 2 times")

    def test_force_emits_immediately(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.record_success("ok")
            rl.emit_periodic("ok", "succeeded {count} times", interval_sec=60, force=True)
        logger.info.assert_called_once_with("succeeded 1 times")

    def test_skips_when_interval_not_elapsed(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.record_success("ok")
            rl.emit_periodic("ok", "succeeded {count} times", interval_sec=60, force=False)
        logger.info.assert_not_called()

    def test_emit_periodic_debug_level(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.record_success("probe")
            # First emit_periodic with no prior state from record_success shares key -
            # record_success already created state without level; setdefault on emit.
            rl.emit_periodic(
                "probe",
                "probe ok {count}",
                interval_sec=1,
                force=True,
                level="DEBUG",
            )
        logger.debug.assert_called_once_with("probe ok 1")


class TestFlushAll:
    def test_flush_all_with_pending(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.record_success("k")
            rl.flush_all()
        logger.info.assert_called_once_with("Periodic summary: succeeded 1 times")

    def test_flush_all_without_pending(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.flush_all()
        logger.info.assert_not_called()
        logger.debug.assert_not_called()


class TestThreadSafety:
    def test_concurrent_error_window_preserves_count(self):
        logger = _logger()
        rl = RateLimitedLogger(logger)
        # First emit at t=0, then many concurrent calls still inside window,
        # then one call after window to flush summary and observe total count.
        barrier = threading.Barrier(8)
        errors: list[Exception] = []

        def worker():
            try:
                barrier.wait(timeout=5)
                for _ in range(50):
                    rl.error_window("concurrent", "x", window_sec=1000)
            except Exception as exc:
                errors.append(exc)

        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=100.0):
            rl.error_window("concurrent", "x", window_sec=1000)
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            alive = [t.name for t in threads if t.is_alive()]
            assert not alive, f"worker threads still running after join timeout: {alive}"

        assert not errors
        # 1 initial + 8*50 concurrent = 401 total inside same window (suppressed after first).
        assert logger.error.call_count == 1
        with patch("motor.common.logger.rate_limited_logger.time.time", return_value=1200.0):
            rl.error_window("concurrent", "x", window_sec=1000)
        # Summary should report 402 occurrences (401 + this call).
        assert logger.error.call_count == 2
        summary_msg = logger.error.call_args_list[1].args[1]
        assert "saw 402 occurrences" in summary_msg
