// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Byte layout for the workload shared-memory segment.
//!
//! Schema 7: 128-byte header followed by 64-byte, cache-line aligned slots.
pub const MAGIC: u32 = 0x574B_4C44;
pub const SCHEMA_VERSION: u16 = 7;
pub const HEADER_SIZE: usize = 128;
pub const ENTRY_SIZE: usize = 64;
pub const OFF_EPOCH: usize = 64;
pub const OFF_STRIDES: usize = 80;
pub const OFF_MODE: usize = 88;
pub const STRIDES: u64 = HEADER_SIZE as u64 | ((ENTRY_SIZE as u64) << 32);
pub const F128: u64 = 128;
pub const DEFAULT_MAX_ENTRIES: u32 = 10240;

// Header field byte offsets.
pub const OFF_MAGIC: usize = 0; // u32
pub const OFF_SCHEMA: usize = 4; // u16
pub const OFF_SEQUENCE: usize = 8; // i64 (seqlock; odd = write in progress)
pub const OFF_ENTRY_COUNT: usize = 16; // u32
pub const OFF_MAX_ENTRIES: usize = 20; // u32
pub const OFF_INSTANCE_VERSION: usize = 24; // u64
pub const OFF_HEARTBEAT: usize = 32; // u64
pub const OFF_PREFILL_SEQ: usize = 40; // u64
pub const OFF_DECODE_SEQ: usize = 48; // u64
pub const OFF_HYBRID_SEQ: usize = 56; // u64

// shm role bytes (layout.py: prefill=0, decode=1, hybrid=2, encode=3).
pub const ROLE_PREFILL: u8 = 0;
pub const ROLE_DECODE: u8 = 1;
pub const ROLE_HYBRID: u8 = 2;
pub const ROLE_ENCODE: u8 = 3;

pub const FLAG_BLOCKED: u8 = 1;
pub const FLAG_VALID: u8 = 2;

pub fn total_size(max_entries: u32) -> usize {
    entry_offset(max_entries)
}

pub fn entry_offset(slot: u32) -> usize {
    HEADER_SIZE + slot as usize * ENTRY_SIZE
}
