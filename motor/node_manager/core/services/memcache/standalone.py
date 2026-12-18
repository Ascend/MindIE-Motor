# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Static configuration checks for an A5 Device UB DRAM provider."""

import hashlib
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO

LOCAL = "ock.mmc.local_service."
NODE_PROVIDER_DIR = Path("/run/mindie-motor/memcache")


def _pool_identity(endpoints: tuple[str, str]) -> bytes:
    return json.dumps((os.getenv("POD_NAMESPACE", ""), *endpoints)).encode("ascii")


def _open_prefill_lock(directory: int, identity: bytes) -> BinaryIO:
    name = f"prefill-{hashlib.sha256(identity).hexdigest()}.lock"
    # Linux node locks require open(2) flags that the Windows os module omits.
    # pylint: disable-next=no-member
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o660, dir_fd=directory)
    return os.fdopen(fd, "r+b")


def register_node_prefill(endpoints: tuple[str, str]) -> BinaryIO:
    """Each live P holds a shared lock. The kernel removes its vote on exit."""
    import fcntl

    # pylint: disable-next=no-member
    directory = os.open(NODE_PROVIDER_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH)
        presence = _open_prefill_lock(directory, _pool_identity(endpoints))
        try:
            fcntl.flock(presence, fcntl.LOCK_SH)
            return presence
        except BaseException:
            presence.close()
            raise
    finally:
        os.close(directory)


def claim_node_provider(endpoints: tuple[str, str], *, decode: bool = False) -> BinaryIO | None:
    """Claim this host for one pool. A worker inherits the lease across exec."""
    import fcntl  # Only A5 standalone on Linux uses a node-local lease.

    identity = _pool_identity(endpoints)
    # Serialize publishing the pool identity with competitors reading it. The
    # directory and lease file keep their inodes for the life of the node.
    # pylint: disable-next=no-member
    directory = os.open(NODE_PROVIDER_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        # pylint: disable-next=no-member
        fd = os.open("provider.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o660, dir_fd=directory)
        lease = os.fdopen(fd, "r+b")
        try:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if lease.read(len(identity) + 1) != identity:
                    raise RuntimeError("A different Memcache pool already owns the A5 node provider")
                lease.close()
                return None
            if decode:
                with _open_prefill_lock(directory, identity) as presence:
                    try:
                        fcntl.flock(presence, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        lease.close()
                        return None
            lease.write(identity)
            lease.truncate()
            lease.flush()
            return lease
        except BaseException:
            lease.close()
            raise
    finally:
        os.close(directory)


def _read_config(path: Path) -> dict[str, str]:
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key.startswith("ock.mmc."):
            if key in fields:
                raise ValueError(f"Duplicate {key} in {path}")
            fields[key] = value.strip()
    return fields


def _size(value: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)B?", value.upper())
    if not match:
        raise ValueError(f"Invalid Memcache pool size {value!r}")
    units = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
    return int(Decimal(match[1]) * units[match[2]])


def validate_provider_config(worker_path: Path, provider_path: Path) -> tuple[str, str]:
    """Validate the rendered pair before starting a provider or any consumers."""
    # P/D can set ASCEND_GLOBAL_RESOURCE_CONFIG independently of MemFabric's MF_DEVICE_URMA_ENABLE_UBOE.
    local_resources = json.loads(os.environ.get("ASCEND_LOCAL_COMM_RES") or "{}")
    if (
        local_resources != {"version": "1.3"}
        or os.environ.get("ASCEND_LOCAL_COMM_RES_PATH")
        or os.environ.get("MF_HYBM_RDMA_USE_HCOMM") == "1"
    ):
        raise ValueError(
            'A5 standalone requires ASCEND_LOCAL_COMM_RES={"version":"1.3"}, '
            "an empty ASCEND_LOCAL_COMM_RES_PATH and MF_HYBM_RDMA_USE_HCOMM unset or different from 1"
        )
    worker = _read_config(worker_path)
    provider = _read_config(provider_path)
    for key in ("ock.mmc.meta_service_url", LOCAL + "config_store_url"):
        if not worker.get(key) or worker[key] != provider.get(key):
            raise ValueError(f"A5 standalone configs must use the same {key}")
    worker_protocol = worker.get(LOCAL + "protocol")
    provider_protocol = provider.get(LOCAL + "protocol")
    if worker_protocol != provider_protocol or worker_protocol not in ("device_urma", "host_shm:device_urma"):
        raise ValueError(
            f"A5 standalone requires matching {LOCAL}protocol (device_urma or host_shm:device_urma): "
            f"{worker_path.name}={worker_protocol!r}, {provider_path.name}={provider_protocol!r}"
        )
    # Older device_urma configurations predate the native deployment_mode setting.
    default_mode = "standalone" if worker_protocol == "device_urma" else None
    for path, cfg in ((worker_path, worker), (provider_path, provider)):
        if cfg.get(LOCAL + "deployment_mode", default_mode) != "standalone":
            raise ValueError(
                f"A5 standalone requires {LOCAL}deployment_mode=standalone in {path.name}, "
                f"got {cfg.get(LOCAL + 'deployment_mode')!r}"
            )
        if _size(cfg.get(LOCAL + "hbm.size", "0")) or cfg.get(LOCAL + "storage.enabled", "false").lower() != "false":
            raise ValueError("A5 standalone supports DRAM-only pools")
        dram = cfg.get(LOCAL + "dram.size", "")
        try:
            budget = _size(dram)
        except ValueError as exc:
            raise ValueError(f"Invalid {LOCAL}dram.size in {path.name}: {dram!r}") from exc
        if (path == worker_path and budget != 0) or (path == provider_path and budget == 0):
            raise ValueError(
                f"A5 standalone requires zero worker DRAM and a positive provider DRAM budget: "
                f"{path.name} has {LOCAL}dram.size={dram!r}"
            )
    return provider["ock.mmc.meta_service_url"], provider[LOCAL + "config_store_url"]
