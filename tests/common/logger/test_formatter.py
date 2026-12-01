# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of MulanPSL2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Unit tests for motor.common.logger.formatter (#412)."""

from __future__ import annotations

import logging
from pathlib import Path

from motor.common.logger.formatter import (
    LOCATION_FORMAT,
    ColoredFormatter,
    NewLineFormatter,
    _shrink_path,
)


def _make_record(
    msg: str = "hello",
    *,
    level: int = logging.INFO,
    name: str = "node_manager",
    pathname: str = "/app/motor/node_manager/main.py",
    filename: str = "main.py",
    lineno: int = 31,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name=name,
        level=level,
        pathname=pathname,
        lineno=lineno,
        msg=msg,
        args=(),
        exc_info=None,
    )
    record.filename = filename
    record.processName = "MainProcess"
    record.process = 1
    return record


class TestNewLineFormatter:
    """Coverage for NewLineFormatter.format and use_relpath."""

    def test_single_line_message(self):
        fmt = NewLineFormatter("%(levelname)s %(message)s", use_relpath=False)
        output = fmt.format(_make_record("single line"))
        assert output == "INFO single line"

    def test_multiline_message_header_alignment(self):
        fmt = NewLineFormatter("%(levelname)s %(message)s", use_relpath=False)
        record = _make_record("line one\nline two")
        output = fmt.format(record)
        assert "line one" in output
        assert "line two" in output
        # Continuation lines are prefixed with header + \\r\\n expansion.
        assert output.count("INFO") == 2
        assert "\r\nINFO " in output

    def test_use_relpath_false_uses_filename(self):
        fmt = NewLineFormatter(f"{LOCATION_FORMAT} %(message)s", use_relpath=False)
        output = fmt.format(_make_record("ok"))
        assert "[node_manager][main.py:31]" in output
        assert "ok" in output

    def test_use_relpath_true_uses_shrunk_relpath(self):
        # Build a deep path under motor root so relative_to(_MOTOR_ROOT) + shrink applies.
        motor_root = Path(__file__).resolve().parents[3] / "motor"
        deep = motor_root / "coordinator" / "router" / "a" / "b" / "c" / "dispatch.py"
        fmt = NewLineFormatter(f"{LOCATION_FORMAT} %(message)s", use_relpath=True)
        record = _make_record(
            "rel",
            pathname=str(deep),
            filename="dispatch.py",
            name="router",
            lineno=10,
        )
        output = fmt.format(record)
        assert "..." in output  # deep nest compressed
        assert "dispatch.py" in output
        assert "rel" in output


class TestShrinkPath:
    """Coverage for _shrink_path helper."""

    def test_strips_motor_prefix_and_keeps_first_segment(self):
        result = _shrink_path(Path("motor/common/logger/formatter.py"))
        assert result == "common/logger/formatter.py"

    def test_deep_nested_compressed_with_ellipsis(self):
        result = _shrink_path(Path("motor/a/b/c/d/e/module.py"))
        # After dropping "motor" and keeping first segment, middle collapses to "...".
        assert result == "a/.../e/module.py"
        assert "..." in result

    def test_non_motor_path_unchanged_shape(self):
        result = _shrink_path(Path("other/project/module.py"))
        # no motor prefix; first segment kept, remaining short -> other/project/module.py
        assert result == "other/project/module.py"

    def test_root_short_path(self):
        result = _shrink_path(Path("motor/main.py"))
        assert result == "main.py"


class TestColoredFormatter:
    """Coverage for ColoredFormatter color injection and RESET restore."""

    def test_level_colors_injected(self):
        fmt = ColoredFormatter("%(levelname)s %(message)s")
        for level_name, levelno, code in [
            ("DEBUG", logging.DEBUG, ColoredFormatter.COLORS["DEBUG"]),
            ("INFO", logging.INFO, ColoredFormatter.COLORS["INFO"]),
            ("WARNING", logging.WARNING, ColoredFormatter.COLORS["WARNING"]),
            ("ERROR", logging.ERROR, ColoredFormatter.COLORS["ERROR"]),
            ("CRITICAL", logging.CRITICAL, ColoredFormatter.COLORS["CRITICAL"]),
        ]:
            record = _make_record("msg", level=levelno)
            record.levelname = level_name
            output = fmt.format(record)
            assert f"{code}{level_name}{ColoredFormatter.RESET}" in output
            # levelname restored after format
            assert record.levelname == level_name

    def test_grey_wrappers_for_asctime_and_location(self):
        fmt = ColoredFormatter(
            f"%(asctime)s {LOCATION_FORMAT} %(levelname)s %(message)s",
            datefmt="%H:%M:%S",
        )
        output = fmt.format(_make_record("hi"))
        assert ColoredFormatter.GREY in output
        assert ColoredFormatter.RESET in output
        assert "hi" in output

    def test_color_codes_present_and_reset(self):
        fmt = ColoredFormatter("%(levelname)s %(message)s")
        output = fmt.format(_make_record("x", level=logging.ERROR))
        # Bind to COLORS so palette tweaks do not break this assertion.
        err_color = ColoredFormatter.COLORS["ERROR"]
        assert f"{err_color}ERROR{ColoredFormatter.RESET}" in output
        assert ColoredFormatter.RESET in output
