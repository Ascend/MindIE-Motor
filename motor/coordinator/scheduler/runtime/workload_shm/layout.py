# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""
Shared memory layout for workload data.
Header 64B + Entry 32B × N. Little-endian. SCHEMA_VERSION=5.
Control-plane membership uses header seqlock; per-slot active_tokens / total_requests are
AtomicU64 CAS at offsets 16/24 (8-aligned). Sequence odd means writer in progress
(membership snapshot).
"""

import struct
from dataclasses import dataclass

# Magic: 4-byte format signature at start of shared memory header.
# "WKLD" (WorkLoad) as ASCII -> 0x57 0x4B 0x4C 0x44 = 0x574B4C44 (little-endian).
# Readers check this to ensure the buffer is our workload shm layout, not other data or corruption.
MAGIC = 0x574B4C44

# Schema version for layout compatibility.
# Schema 4: per-slot CAS, tokens 8-aligned at offset 16.
# Schema 5: entry widened 24B -> 32B, total_requests (cumulative allocations) at offset 24.
# Incompatible: Mgmt and every Infer Worker must run the same schema; the Rust attach and the
# Python reader hard-reject foreign schemas instead of misreading a different entry stride.
SCHEMA_VERSION = 5

# Role mapping: prefill=0, decode=1, hybrid=2, encode=3
ROLE_PREFILL = 0
ROLE_DECODE = 1
ROLE_HYBRID = 2
ROLE_ENCODE = 3

# Header: 64 bytes
# magic 4B, schema 2B, padding 2B, sequence 8B (seqlock), entry_count 4B, max_entries 4B,
# instance_version 8B (bumped when instance/endpoint set changes),
# heartbeat_sequence 8B (Scheduler bumps ~1/s),
# prefill_sequence 8B, decode_sequence 8B, hybrid_sequence 8B
HEADER_SIZE = 64
HEADER_FMT = "<I H H q I I Q Q Q Q Q"  # little-endian
HEARTBEAT_OFFSET = 32  # bytes 32-40: heartbeat_sequence (Q)
HEARTBEAT_STALE_SEC = 5.0  # If heartbeat unchanged for this long, Infer treats shm as stale

# Entry: 32 bytes (schema 5)
# instance_id 4B, endpoint_id 4B, role 1B, flags 1B, generation 2B, request_count 4B,
# active_tokens 8B at offset 16, total_requests 8B at offset 24 (both 8-byte aligned
# for AtomicU64 CAS on aarch64). The first 24 bytes are byte-compatible with schema 4.
ENTRY_SIZE = 32
ENTRY_FMT = "<i i B B H I d Q"

# Entry flag bits (must match workload_shm_rs/src/layout.rs).
FLAG_BLOCKED = 0b0000_0001
FLAG_VALID = 0b0000_0010

# Max number of (instance, endpoint) workload entries in shared memory. Not user-configurable.
DEFAULT_WORKLOAD_SHM_MAX_ENTRIES = 10240


@dataclass(frozen=True)
class WorkloadShmEntry:
    """Single workload entry (32 bytes). Used by pack_entry/unpack_entry and writer."""

    instance_id: int
    endpoint_id: int
    role: int
    active_tokens: float
    flags: int = 0
    generation: int = 0
    request_count: int = 0
    total_requests: int = 0


@dataclass(frozen=True)
class WorkloadShmHeader:
    """Header fields for workload shared memory (64 bytes). Used by pack_header/unpack_header."""

    magic: int
    schema_version: int
    sequence: int
    entry_count: int
    max_entries: int
    instance_version: int = 0
    heartbeat_sequence: int = 0
    prefill_sequence: int = 0
    decode_sequence: int = 0
    hybrid_sequence: int = 0


def pack_header(header: WorkloadShmHeader) -> bytes:
    """Pack header into 64 bytes. Unsigned sequence fields are normalized to uint64."""
    instance_version = header.instance_version
    heartbeat_sequence = header.heartbeat_sequence
    prefill_sequence = header.prefill_sequence
    decode_sequence = header.decode_sequence
    hybrid_sequence = header.hybrid_sequence
    if instance_version < 0 or instance_version > (1 << 64) - 1:
        instance_version = instance_version % (1 << 64)
    if heartbeat_sequence < 0 or heartbeat_sequence > (1 << 64) - 1:
        heartbeat_sequence = heartbeat_sequence % (1 << 64)
    if prefill_sequence < 0 or prefill_sequence > (1 << 64) - 1:
        prefill_sequence = prefill_sequence % (1 << 64)
    if decode_sequence < 0 or decode_sequence > (1 << 64) - 1:
        decode_sequence = decode_sequence % (1 << 64)
    if hybrid_sequence < 0 or hybrid_sequence > (1 << 64) - 1:
        hybrid_sequence = hybrid_sequence % (1 << 64)
    return struct.pack(
        HEADER_FMT,
        header.magic,
        header.schema_version,
        0,  # padding
        header.sequence,
        header.entry_count,
        header.max_entries,
        instance_version,
        heartbeat_sequence,
        prefill_sequence,
        decode_sequence,
        hybrid_sequence,
    )


def unpack_header(buf: memoryview) -> WorkloadShmHeader:
    """Parse 64-byte header from buffer. Returns WorkloadShmHeader."""
    if len(buf) < HEADER_SIZE:
        raise ValueError(f"Buffer too small for header: {len(buf)} < {HEADER_SIZE}")
    t = struct.unpack(HEADER_FMT, buf[:HEADER_SIZE])
    return WorkloadShmHeader(
        magic=t[0],
        schema_version=t[1],
        sequence=t[3],
        entry_count=t[4],
        max_entries=t[5],
        instance_version=t[6],
        heartbeat_sequence=t[7],
        prefill_sequence=t[8],
        decode_sequence=t[9],
        hybrid_sequence=t[10],
    )


def pack_entry(entry: WorkloadShmEntry) -> bytes:
    """Pack single entry into 32 bytes."""
    return struct.pack(
        ENTRY_FMT,
        entry.instance_id,
        entry.endpoint_id,
        entry.role,
        entry.flags,
        entry.generation,
        entry.request_count,
        entry.active_tokens,
        entry.total_requests,
    )


def unpack_entry(buf: memoryview, slot: int) -> WorkloadShmEntry:
    """Unpack entry at slot. Returns WorkloadShmEntry."""
    offset = HEADER_SIZE + slot * ENTRY_SIZE
    if offset + ENTRY_SIZE > len(buf):
        raise ValueError(f"Entry slot {slot} out of range")
    t = struct.unpack(ENTRY_FMT, buf[offset : offset + ENTRY_SIZE])
    return WorkloadShmEntry(
        instance_id=t[0],
        endpoint_id=t[1],
        role=t[2],
        flags=t[3],
        generation=t[4],
        request_count=t[5],
        active_tokens=t[6],
        total_requests=t[7],
    )


def total_size(max_entries: int) -> int:
    """Total shared memory size in bytes."""
    return HEADER_SIZE + max_entries * ENTRY_SIZE
