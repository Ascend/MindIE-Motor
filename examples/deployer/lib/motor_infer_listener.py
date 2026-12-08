#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Find a reachable inference listener owned by this Linux Coordinator process tree."""

import ipaddress
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import time


def _listeners(root, port):
    bindings = {}
    for name in ("tcp", "tcp6"):
        try:
            rows = (root / "net" / name).read_text().splitlines()[1:]
        except FileNotFoundError:
            continue
        for row in rows:
            fields = row.split()
            address, port_hex = fields[1].split(":")
            if fields[3] == "0A" and int(port_hex, 16) == port:
                # Linux prints addresses in native-endian 32-bit words.
                packed = b"".join(struct.pack("=I", int(address[i : i + 8], 16)) for i in range(0, len(address), 8))
                bindings[f"socket:[{fields[9]}]"] = ipaddress.ip_address(packed)
    return bindings


def _owned_sockets(root, listeners):
    owned = set()
    pending = [root]
    seen = set()
    while pending:
        process = pending.pop()
        if process in seen:
            continue
        seen.add(process)
        for fd in process.glob("fd/*"):
            try:
                target = os.readlink(fd)
            except FileNotFoundError:
                continue
            if target in listeners:
                owned.add(target)
        for children in process.glob("task/*/children"):
            try:
                pending.extend(Path("/proc") / pid for pid in children.read_text().split())
            except FileNotFoundError:
                continue
    return owned


def _bind_rank(bound, host):
    # Linux prefers exact addresses to wildcard addresses. At equal specificity,
    # native IPv4 listeners take precedence over IPv4-mapped IPv6 listeners.
    if host.version == bound.version:
        if host == bound:
            return 0
        if bound.is_unspecified:
            return 2
    elif host.version == 4:
        if bound.ipv4_mapped == host:
            return 1
        if bound.is_unspecified:
            return 3
    return None


def _client_hosts(bound):
    if not bound.is_unspecified:
        yield getattr(bound, "ipv4_mapped", None) or bound
        return
    family = socket.AF_INET if bound.version == 4 else socket.AF_INET6
    candidates = [os.getenv("POD_IP")]
    with socket.socket(family, socket.SOCK_DGRAM) as route:
        try:
            route.connect(("192.0.2.1" if bound.version == 4 else "2001:db8::1", 9))
            candidates.append(route.getsockname()[0])
        except OSError:
            pass
    try:
        hostname = shutil.which("hostname", path=os.defpath)
        if hostname:
            candidates.extend(subprocess.check_output([hostname, "-I"], text=True, stderr=subprocess.DEVNULL).split())
    except (OSError, subprocess.SubprocessError):
        pass
    for value in filter(None, candidates):
        try:
            candidate = ipaddress.ip_address(value)
            if candidate.version == bound.version and not (candidate.is_unspecified or candidate.is_loopback):
                with socket.socket(family, socket.SOCK_DGRAM) as local:
                    local.bind((value, 0))
                yield candidate
        except (ValueError, OSError):
            continue
    yield ipaddress.ip_address("127.0.0.1" if bound.version == 4 else "::1")


def wait_for_listener(pid, host, port, timeout=120):
    root = Path("/proc") / str(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if (root / "stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                break
        except FileNotFoundError:
            break
        listeners = _listeners(root, port)
        owned = _owned_sockets(root, listeners) if listeners else set()
        if owned:
            if host is not None:
                candidates = [ipaddress.ip_address(host)]
            else:
                candidates = (candidate for inode in owned for candidate in _client_hosts(listeners[inode]))
            for candidate in candidates:
                matches = {}
                for inode, bound in listeners.items():
                    rank = _bind_rank(bound, candidate)
                    if rank is not None:
                        matches.setdefault(rank, set()).add(inode)
                # SO_REUSEPORT workers may own separate sockets at the winning rank.
                if matches and matches[min(matches)] <= owned:
                    try:
                        with socket.create_connection((str(candidate), port), timeout=1):
                            return str(candidate)
                    except OSError:
                        pass
        time.sleep(0.5)
    return None


if __name__ == "__main__":
    address = wait_for_listener(int(sys.argv[1]), sys.argv[3] if len(sys.argv) > 3 else None, int(sys.argv[2]))
    if address is None:
        sys.exit("The Coordinator exited or timed out before opening its inference listener")
    print(f"[{address}]" if ":" in address else address)
