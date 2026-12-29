# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Shared memory layout constants for workload data.

Schema 7, little-endian. The seqlock protects membership snapshots. Live words require native
atomic access; the Rust library owns all live header and slot serialization.
"""

# Schema version for layout compatibility.
# Schema 4: per-slot CAS, tokens 8-aligned at offset 16.
# Schema 5: entry widened 24B -> 32B, total_requests (cumulative allocations) at offset 24.
# Incompatible: Mgmt and every Infer Worker must run the same schema; the Rust attach and the
# Python reader hard-reject foreign schemas instead of misreading a different entry stride.
# Schema 7 adds a 128-bit epoch and tagged 128-bit ledger and metrics words.
SCHEMA_VERSION = 7

# Role mapping: prefill=0, decode=1, hybrid=2, encode=3
ROLE_PREFILL = 0
ROLE_DECODE = 1
ROLE_HYBRID = 2
ROLE_ENCODE = 3

# Preserve offsets 0..63. Epoch, header and slot sizes, mode and reserved bytes follow.
HEADER_SIZE = 128
HEARTBEAT_STALE_SEC = 5.0  # If heartbeat unchanged for this long, Infer treats shm as stale

# Metadata, tagged ledger, tagged stats and 16 bytes of padding.
ENTRY_SIZE = 64

# Entry flag bits (must match workload_shm_rs/src/layout.rs).
FLAG_BLOCKED = 0b0000_0001
FLAG_VALID = 0b0000_0010

# Max number of (instance, endpoint) workload entries in shared memory. Not user-configurable.
DEFAULT_WORKLOAD_SHM_MAX_ENTRIES = 10240


def total_size(max_entries: int) -> int:
    """Return the total shared-memory size for ``max_entries`` physical slots."""
    return HEADER_SIZE + max_entries * ENTRY_SIZE
