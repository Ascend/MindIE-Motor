# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Render ``${VAR}`` placeholders in a Motor config file from the environment."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
QUOTED_PLACEHOLDER = re.compile(r'"\$\{([A-Za-z_][A-Za-z0-9_]*)\}"')


class RenderError(Exception):
    """Raised when a placeholder is missing or the output cannot be written."""


def _lookup(name: str, values: dict[str, str]) -> str:
    value = values.get(name)
    if value is None or value == "":
        raise RenderError(f"environment variable '{name}' is not set or empty")
    return value


def _json_number(value: str) -> bool:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, (int, float)) and not isinstance(parsed, bool)


def render_text(text: str, values: dict[str, str] | None = None) -> str:
    """Replace placeholders; a quoted numeric placeholder becomes a JSON number."""
    env = dict(os.environ) if values is None else values

    def replace_quoted(match: re.Match[str]) -> str:
        value = _lookup(match.group(1), env)
        return value if _json_number(value) else json.dumps(value, ensure_ascii=False)

    def replace_plain(match: re.Match[str]) -> str:
        return _lookup(match.group(1), env)

    text = QUOTED_PLACEHOLDER.sub(replace_quoted, text)
    return PLACEHOLDER.sub(replace_plain, text)


def render_file(source: Path, destination: Path, values: dict[str, str] | None = None) -> None:
    """Render ``source`` into ``destination`` (mode 0600, never through a symlink)."""
    rendered = render_text(source.read_text(encoding="utf-8"), values)
    try:
        json.loads(rendered)
    except json.JSONDecodeError as exc:
        raise RenderError(f"rendered config is not valid JSON: {exc}") from exc

    if destination.is_symlink():
        raise RenderError(f"refusing to write through symlink: {destination}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    fd = os.open(destination, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, rendered.encode("utf-8"))
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render ${VAR} placeholders in a Motor config file.")
    parser.add_argument("source", help="Config template with ${VAR} placeholders.")
    parser.add_argument("destination", help="Rendered config path (created with mode 0600).")
    args = parser.parse_args(argv)
    try:
        render_file(Path(args.source), Path(args.destination))
    except (OSError, RenderError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
