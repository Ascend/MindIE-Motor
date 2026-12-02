# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Expand compact PD endpoint specs into motor.coordinator.register groups.

Format: ``IP:PORTS[;IP:PORTS...]`` where PORTS is one port, a comma list, or
an inclusive range, e.g. ``10.0.0.1:7100-7103;10.0.0.2:7100,7101,7102``.
Each ``;``-separated node becomes one instance group (comma-joined DPs).
"""

from __future__ import annotations

import argparse
import sys


class EndpointSpecError(ValueError):
    """Raised when an endpoint spec cannot be parsed."""


def _port_range(port_spec: str) -> list[str]:
    ports: list[str] = []
    seen: set[str] = set()
    for part in port_spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, _, end_text = part.partition("-")
            if not start_text.isdigit() or not end_text.isdigit():
                raise EndpointSpecError(f"invalid port range '{part}'")
            start, end = int(start_text), int(end_text)
            if start > end:
                raise EndpointSpecError(f"port range start is greater than end: '{part}'")
            candidates = range(start, end + 1)
        else:
            if not part.isdigit():
                raise EndpointSpecError(f"invalid port '{part}'")
            candidates = (int(part),)
        for port in candidates:
            if not 1 <= port <= 65535:
                raise EndpointSpecError(f"port out of range 1-65535: {port}")
            text = str(port)
            if text not in seen:
                seen.add(text)
                ports.append(text)
    if not ports:
        raise EndpointSpecError(f"no port in '{port_spec}'")
    return ports


def _legacy_group(node: str) -> str | None:
    """Keep the old ``host:port,host:port`` form (one instance across hosts)."""
    entries = [entry.strip() for entry in node.split(",") if entry.strip()]
    if len(entries) < 2 or not all(":" in entry for entry in entries):
        return None
    for entry in entries:
        host, sep, port = entry.rpartition(":")
        if not sep or not host or not port.isdigit():
            raise EndpointSpecError(f"invalid endpoint '{entry}'")
    return ",".join(entries)


def expand_node(node: str) -> str:
    node = node.strip()
    if not node:
        raise EndpointSpecError("empty endpoint node")
    legacy = _legacy_group(node)
    if legacy is not None:
        return legacy
    host, sep, port_spec = node.rpartition(":")
    if not sep or not host or not port_spec:
        raise EndpointSpecError(f"expected IP:PORTS, got '{node}'")
    return ",".join(f"{host}:{port}" for port in _port_range(port_spec))


def expand_spec(spec: str) -> list[str]:
    groups = [expand_node(node) for node in spec.split(";") if node.strip()]
    if not groups:
        raise EndpointSpecError(f"empty endpoint spec '{spec}'")
    return groups


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Expand compact PD endpoint specs.")
    parser.add_argument("spec", help="IP:PORTS[;IP:PORTS...]")
    args = parser.parse_args(argv)
    try:
        for group in expand_spec(args.spec):
            print(group)
    except EndpointSpecError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
