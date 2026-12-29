// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! In-process POSIX shared-memory workload ledger for the MindIE-PyMotor coordinator.
//!
//! Schema 7: Mgmt is the sole membership writer (seqlock snapshot + heartbeat + BLOCKED flags).
//! Worker updates commit load, in-flight count and physical slot identity with one CAS.
//! The C ABI is loaded from Python via ctypes (`native.py`).

use std::ffi::CStr;
use std::os::raw::{c_char, c_int};
use std::ptr;
use std::sync::atomic::{fence, AtomicI64, AtomicU32, AtomicU64, Ordering};
use std::sync::Mutex;

pub mod error;
pub mod layout;
mod ledger;
use ledger::{Member, Slot};
use portable_atomic::AtomicU128;

#[cfg(not(all(target_pointer_width = "64", target_endian = "little")))]
compile_error!("F128 requires a little-endian 64-bit target");

use error::ShmStatus;
use layout::{MAGIC, SCHEMA_VERSION};

/// ABI version, independent of the on-wire SCHEMA_VERSION (the ABI may evolve without the layout).
/// v2: `cas_add`/`cas_sub_floor0` take a slot hint; `load_entries` batches a snapshot read.
/// v3: `load_entry` gains a `total_requests` out-param; Python `MIN_ABI_VERSION=3` refuses
/// older `.so` builds (their `load_entry` signature has one fewer argument — mixing old and
/// new would be UB via ctypes, so the mismatch must fail loudly).
/// v5 requires the original physical slot and tag on every write. Old loaders
/// cannot bind the new create symbol. No u128 values cross the C ABI.
/// v6 takes a C int as the epoch half selector.
pub const ABI_VERSION: u32 = 6;

/// Decoded snapshot, never an overlay on shared memory.
#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct ScoreEntry {
    pub instance_id: i32,
    pub endpoint_id: i32,
    pub role: u8,
    pub flags: u8,
    pub generation: u32,
    pub slot_tag: u32,
    pub request_count: u32,
    pub active_tokens: f64,
}
const _: () = assert!(std::mem::size_of::<ScoreEntry>() == 32);

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct LoadedEntry {
    pub score: ScoreEntry,
    pub total_requests: u64,
}
const _: () = assert!(std::mem::size_of::<LoadedEntry>() == 40);

#[cfg(test)]
struct TestCommitSync {
    reached: std::sync::mpsc::Sender<()>,
    resume: std::sync::mpsc::Receiver<()>,
}

pub struct Segment {
    base: *mut u8,
    size: usize,
    max_entries: u32,
    schema: u16,   // on-wire schema_version this segment carries
    name: Vec<u8>, // NUL-terminated POSIX name, for shm_unlink on close
    created: bool,
    writer: Mutex<WriterState>,
    #[cfg(test)]
    test_commit_sync: Mutex<Option<TestCommitSync>>,
}

#[derive(Default)]
struct WriterState {
    entry_count: u32,
    instance_version: u64,
    heartbeat: u64,
    role_seq: [u64; 3], // prefill, decode, hybrid
    sequence: i64,
    staging: bool,
    pending: Vec<Member>,
}

impl Segment {
    // --- atomic accessors into the mapped bytes ---
    #[inline]
    unsafe fn atomic_u64(&self, off: usize) -> &AtomicU64 {
        &*(self.base.add(off) as *const AtomicU64)
    }
    #[inline]
    unsafe fn atomic_i64(&self, off: usize) -> &AtomicI64 {
        &*(self.base.add(off) as *const AtomicI64)
    }
    #[inline]
    unsafe fn atomic_u32(&self, off: usize) -> &AtomicU32 {
        &*(self.base.add(off) as *const AtomicU32)
    }

    fn write_static_header(&self) {
        let writer = self.writer.lock().unwrap();
        unsafe {
            // schema (u16) + padding (u16) share one aligned u32 slot at offset 4.
            let schema_word = self.schema as u32; // padding = 0 in the high half
            self.atomic_u32(layout::OFF_SCHEMA)
                .store(schema_word, Ordering::Relaxed);
            self.atomic_u32(layout::OFF_MAX_ENTRIES)
                .store(self.max_entries, Ordering::Relaxed);
            self.atomic_u32(layout::OFF_ENTRY_COUNT)
                .store(writer.entry_count, Ordering::Relaxed);
            self.atomic_u64(layout::OFF_INSTANCE_VERSION)
                .store(writer.instance_version, Ordering::Relaxed);
            self.atomic_u64(layout::OFF_HEARTBEAT)
                .store(writer.heartbeat, Ordering::Relaxed);
            self.atomic_u64(layout::OFF_PREFILL_SEQ)
                .store(writer.role_seq[0], Ordering::Relaxed);
            self.atomic_u64(layout::OFF_DECODE_SEQ)
                .store(writer.role_seq[1], Ordering::Relaxed);
            self.atomic_u64(layout::OFF_HYBRID_SEQ)
                .store(writer.role_seq[2], Ordering::Relaxed);
            self.store_sequence(writer.sequence, Ordering::Release);
            self.atomic_u32(layout::OFF_MAGIC)
                .store(MAGIC, Ordering::Release);
        }
    }

    #[inline]
    unsafe fn store_sequence(&self, seq: i64, ordering: Ordering) {
        self.atomic_i64(layout::OFF_SEQUENCE).store(seq, ordering);
    }

    fn begin_write(&self, writer: &mut WriterState) {
        // Move to an odd sequence (writer in progress), publish it before touching entries.
        writer.sequence = if writer.sequence % 2 == 0 {
            writer.sequence + 1
        } else {
            writer.sequence + 2
        };
        unsafe { self.store_sequence(writer.sequence, Ordering::Release) };
        fence(Ordering::Release);
    }

    fn end_write(&self, writer: &mut WriterState) {
        // Publish all entry bytes before flipping the sequence back to even (stable).
        fence(Ordering::Release);
        writer.sequence = if writer.sequence % 2 == 1 {
            writer.sequence + 1
        } else {
            writer.sequence + 2
        };
        unsafe {
            self.atomic_u32(layout::OFF_ENTRY_COUNT)
                .store(writer.entry_count, Ordering::Release);
            self.atomic_u64(layout::OFF_INSTANCE_VERSION)
                .store(writer.instance_version, Ordering::Release);
            self.atomic_u64(layout::OFF_PREFILL_SEQ)
                .store(writer.role_seq[0], Ordering::Release);
            self.atomic_u64(layout::OFF_DECODE_SEQ)
                .store(writer.role_seq[1], Ordering::Release);
            self.atomic_u64(layout::OFF_HYBRID_SEQ)
                .store(writer.role_seq[2], Ordering::Release);
            self.store_sequence(writer.sequence, Ordering::Release);
        }
    }

    #[cfg(test)]
    fn set_test_commit_sync(&self, sync: TestCommitSync) {
        *self.test_commit_sync.lock().unwrap() = Some(sync);
    }

    #[cfg(test)]
    fn take_test_commit_sync(&self) -> Option<TestCommitSync> {
        self.test_commit_sync.lock().unwrap().take()
    }

    fn snapshot_commit(&self, entry_count: u32, bump_instance_version: bool) -> ShmStatus {
        let mut writer = self.writer.lock().unwrap();
        if !writer.staging {
            return error::BAD_ARG;
        }
        // Validate the complete plan before raising the seqlock or mutating even the first slot.
        // A failed publish leaves the previous membership, seqlock and all receipts intact.
        if let Err(status) = self.validate_plan(&writer, entry_count) {
            writer.pending.clear();
            writer.staging = false;
            return status;
        }
        self.begin_write(&mut writer);
        #[cfg(test)]
        if let Some(sync) = self.take_test_commit_sync() {
            let _ = sync.reached.send(());
            let _ = sync.resume.recv_timeout(std::time::Duration::from_secs(5));
        }
        for (index, member) in writer.pending.iter().enumerate() {
            self.slot(index as u32).publish(*member);
        }
        for index in entry_count..writer.entry_count {
            self.slot(index).invalidate();
        }
        writer.entry_count = entry_count;
        if bump_instance_version {
            writer.instance_version = writer.instance_version.wrapping_add(1);
        }
        // Membership snapshot: bump all role change counters so a role-scoped reader re-scans.
        for s in writer.role_seq.iter_mut() {
            *s = s.wrapping_add(1);
        }
        self.end_write(&mut writer);
        writer.pending.clear();
        writer.staging = false;
        error::OK
    }

    fn slot(&self, index: u32) -> &Slot {
        assert!(index < self.max_entries);
        // Both create and attach validate alignment, dimensions and mapping length.
        unsafe { &*self.base.add(layout::entry_offset(index)).cast::<Slot>() }
    }

    fn current_entry_count(&self) -> u32 {
        unsafe {
            self.atomic_u32(layout::OFF_ENTRY_COUNT)
                .load(Ordering::Acquire)
        }
        .min(self.max_entries)
    }

    fn validate_plan(&self, writer: &WriterState, count: u32) -> Result<(), ShmStatus> {
        if count > self.max_entries {
            return Err(error::NO_SPACE);
        }
        if count as usize != writer.pending.len() {
            return Err(error::BAD_ARG);
        }
        let mut seen = std::collections::HashSet::with_capacity(writer.pending.len());
        let previous: std::collections::HashMap<_, _> = (0..writer.entry_count)
            .filter_map(|i| self.slot(i).live_ids().map(|ids| (ids, i)))
            .collect();
        for (i, &member) in writer.pending.iter().enumerate() {
            if member.hole() {
                continue;
            }
            // Live endpoints must keep their slot. Copying a changing ledger would
            // lose updates and make original release tickets address the wrong slot.
            if !seen.insert(member.ids())
                || previous
                    .get(&member.ids())
                    .is_some_and(|&old| old != i as u32)
            {
                return Err(error::BAD_ARG);
            }
            if !self.slot(i as u32).can_publish(member) {
                return Err(error::OVERFLOW);
            }
        }
        Ok(())
    }

    fn update_slot(
        &self,
        index: u32,
        pair: (i32, i32),
        tag: u32,
        expected: Option<f64>,
        expected_count: Option<u32>,
        delta: f64,
    ) -> (ShmStatus, u64) {
        if !finite_nonneg(delta) || expected.is_some_and(|v| !finite_nonneg(v)) {
            return (error::BAD_ARG, 0);
        }
        if index >= self.current_entry_count() {
            return (error::SLOT_INVALID, 0);
        }
        let slot = self.slot(index);
        let ids = pair.0 as u32 as u64 | ((pair.1 as u32 as u64) << 32);
        if !slot.matches_ids(ids) {
            return (error::SLOT_INVALID, 0);
        }
        slot.update(tag, expected, expected_count, delta)
    }

    fn set_blocked(&self, instance_id: i32, blocked: bool) -> Result<u32, ShmStatus> {
        if !self.created {
            return Err(error::BAD_ARG);
        }
        let mut touched = 0;
        for i in 0..self.current_entry_count() {
            let slot = self.slot(i);
            if slot.live_ids().is_some_and(|ids| ids as i32 == instance_id) {
                slot.set_blocked(blocked);
                touched += 1;
            }
        }
        Ok(touched)
    }
}

impl Drop for Segment {
    fn drop(&mut self) {
        unsafe {
            if !self.base.is_null() {
                libc::munmap(self.base as *mut libc::c_void, self.size);
                self.base = ptr::null_mut();
            }
        }
    }
}

// ---------------------------------------------------------------------------
// POSIX shm helpers
// ---------------------------------------------------------------------------

/// Build a NUL-terminated POSIX shm name. glibc `shm_open` strips a leading '/'
/// and maps to `/dev/shm/<name>`, matching CPython's `multiprocessing.shared_memory`.
fn cname(name: &str) -> Vec<u8> {
    let mut v = Vec::with_capacity(name.len() + 2);
    if !name.starts_with('/') {
        v.push(b'/');
    }
    v.extend_from_slice(name.as_bytes());
    v.push(0);
    v
}

fn finite_nonneg(delta: f64) -> bool {
    delta.is_finite() && delta >= 0.0
}

unsafe fn map_fd(fd: c_int, size: usize) -> *mut u8 {
    let p = libc::mmap(
        ptr::null_mut(),
        size,
        libc::PROT_READ | libc::PROT_WRITE,
        libc::MAP_SHARED,
        fd,
        0,
    );
    if p == libc::MAP_FAILED {
        ptr::null_mut()
    } else {
        p as *mut u8
    }
}

fn boxed_handle(seg: Segment) -> u64 {
    Box::into_raw(Box::new(seg)) as u64
}

/// # Safety
/// `handle` must be a live handle from create/attach and must stay alive during the call.
/// The writer lock protects process-local staging; mapped slot and header accesses use atomics.
unsafe fn seg<'a>(handle: u64) -> Option<&'a Segment> {
    if handle == 0 {
        None
    } else {
        Some(&*(handle as *const Segment))
    }
}

// ---------------------------------------------------------------------------
// C ABI
// ---------------------------------------------------------------------------

/// ABI version (decoupled from the on-wire schema version).
#[no_mangle]
pub extern "C" fn mindie_wl_abi_version() -> u32 {
    ABI_VERSION
}

/// On-wire schema version this build writes.
#[no_mangle]
pub extern "C" fn mindie_wl_schema_version() -> u32 {
    SCHEMA_VERSION as u32
}

/// Shared create implementation. Always writes SCHEMA_VERSION (7).
///
/// Orphan recovery: unlink and recreate only when `shm_open(O_EXCL)` fails with `EEXIST`.
/// Other errno values (EACCES, EMFILE, …) must not unlink a segment another process still holds.
///
/// # Safety
/// `name` must be a valid NUL-terminated C string; `out_handle` a valid, writable pointer.
unsafe fn create_segment(name: *const c_char, max_entries: u32, out_handle: *mut u64) -> ShmStatus {
    if name.is_null()
        || out_handle.is_null()
        || max_entries == 0
        || max_entries > layout::DEFAULT_MAX_ENTRIES
    {
        return error::BAD_ARG;
    }
    if !AtomicU128::is_lock_free() {
        return error::UNSUPPORTED_ATOMICS;
    }
    let name_str = match CStr::from_ptr(name).to_str() {
        Ok(s) => s,
        Err(_) => return error::BAD_ARG,
    };
    let cn = cname(name_str);
    let size = layout::total_size(max_entries);
    let mode: libc::mode_t = 0o600;
    let mut fd = libc::shm_open(
        cn.as_ptr() as *const c_char,
        libc::O_CREAT | libc::O_EXCL | libc::O_RDWR,
        mode as libc::c_uint,
    );
    if fd < 0 {
        let errno = std::io::Error::last_os_error().raw_os_error().unwrap_or(0);
        if errno != libc::EEXIST {
            return error::SYSCALL;
        }
        libc::shm_unlink(cn.as_ptr() as *const c_char);
        fd = libc::shm_open(
            cn.as_ptr() as *const c_char,
            libc::O_CREAT | libc::O_EXCL | libc::O_RDWR,
            mode as libc::c_uint,
        );
    }
    if fd < 0 {
        return error::SYSCALL;
    }
    if libc::ftruncate(fd, size as libc::off_t) != 0 {
        libc::close(fd);
        libc::shm_unlink(cn.as_ptr() as *const c_char);
        return error::SYSCALL;
    }
    let base = map_fd(fd, size);
    libc::close(fd);
    if base.is_null() {
        libc::shm_unlink(cn.as_ptr() as *const c_char);
        return error::SYSCALL;
    }
    let seg = Segment {
        base,
        size,
        max_entries,
        schema: SCHEMA_VERSION,
        name: cn,
        created: true,
        writer: Mutex::default(),
        #[cfg(test)]
        test_commit_sync: Mutex::new(None),
    };
    use std::io::Read;
    let mut epoch = [0u8; 16];
    if std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut epoch))
        .is_err()
        || epoch == [0; 16]
        || base as usize & 63 != 0
    {
        libc::shm_unlink(seg.name.as_ptr().cast());
        return error::SYSCALL;
    }
    for (i, chunk) in [&epoch[..8], &epoch[8..]].into_iter().enumerate() {
        seg.atomic_u64(layout::OFF_EPOCH + 8 * i).store(
            u64::from_le_bytes(chunk.try_into().unwrap()),
            Ordering::Relaxed,
        );
    }
    seg.atomic_u64(layout::OFF_STRIDES)
        .store(layout::STRIDES, Ordering::Relaxed);
    seg.atomic_u64(layout::OFF_MODE)
        .store(layout::F128, Ordering::Relaxed);
    seg.write_static_header();
    *out_handle = boxed_handle(seg);
    error::OK
}

/// Create (and own) a schema-7 (F128) segment.
///
/// # Safety
/// `name` must be a valid NUL-terminated C string; `out_handle` a valid, writable pointer.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_create_v7(
    name: *const c_char,
    max_entries: u32,
    out_handle: *mut u64,
) -> ShmStatus {
    create_segment(name, max_entries, out_handle)
}

/// Attach to an existing segment (read/write mapping; does not own unlink).
///
/// # Safety
/// `name` must be a valid NUL-terminated C string; `out_handle` a valid, writable pointer.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_attach(name: *const c_char, out_handle: *mut u64) -> ShmStatus {
    if name.is_null() || out_handle.is_null() {
        return error::BAD_ARG;
    }
    if !AtomicU128::is_lock_free() {
        return error::UNSUPPORTED_ATOMICS;
    }
    let name_str = match CStr::from_ptr(name).to_str() {
        Ok(s) => s,
        Err(_) => return error::BAD_ARG,
    };
    let cn = cname(name_str);
    let fd = libc::shm_open(cn.as_ptr() as *const c_char, libc::O_RDWR, 0);
    if fd < 0 {
        return error::SYSCALL;
    }
    let mut st: libc::stat = std::mem::zeroed();
    if libc::fstat(fd, &mut st) != 0 || (st.st_size as usize) < layout::HEADER_SIZE {
        libc::close(fd);
        return error::SYSCALL;
    }
    let size = st.st_size as usize;
    if size > layout::total_size(layout::DEFAULT_MAX_ENTRIES) {
        libc::close(fd);
        return error::SCHEMA_MISMATCH;
    }
    let base = map_fd(fd, size);
    libc::close(fd);
    if base.is_null() {
        return error::SYSCALL;
    }
    let magic = (*(base.add(layout::OFF_MAGIC) as *const AtomicU32)).load(Ordering::Acquire);
    if magic != MAGIC {
        libc::munmap(base as *mut libc::c_void, size);
        return error::SCHEMA_MISMATCH;
    }
    // Schema gate: an old (smaller-entry) writer and a new reader disagree on the entry
    // stride, so any cross-version attach would corrupt counters. Fail loudly instead.
    let schema = ((*(base.add(layout::OFF_SCHEMA) as *const AtomicU32)).load(Ordering::Acquire)
        & 0xFFFF) as u16;
    if schema != SCHEMA_VERSION {
        libc::munmap(base as *mut libc::c_void, size);
        return error::SCHEMA_MISMATCH;
    }
    let max_entries =
        (*(base.add(layout::OFF_MAX_ENTRIES) as *const AtomicU32)).load(Ordering::Acquire);
    let word = |offset: usize| (&*base.add(offset).cast::<AtomicU64>()).load(Ordering::Acquire);
    if max_entries == 0
        || max_entries > layout::DEFAULT_MAX_ENTRIES
        || layout::total_size(max_entries) > size
        || base as usize & 63 != 0
        || word(layout::OFF_STRIDES) != layout::STRIDES
        || word(layout::OFF_MODE) != layout::F128
        || (word(layout::OFF_EPOCH) | word(layout::OFF_EPOCH + 8)) == 0
    {
        libc::munmap(base.cast(), size);
        return error::SCHEMA_MISMATCH;
    }
    let seg = Segment {
        base,
        size,
        max_entries,
        schema,
        name: cn,
        created: false,
        writer: Mutex::new(WriterState {
            heartbeat: word(layout::OFF_HEARTBEAT),
            ..WriterState::default()
        }),
        #[cfg(test)]
        test_commit_sync: Mutex::new(None),
    };
    *out_handle = boxed_handle(seg);
    error::OK
}

/// Immutable random identity of this mapping, even if its POSIX name is reused.
/// `high != 0` selects the high half.
///
/// # Safety
/// `handle` must be a live handle from create/attach.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_epoch(handle: u64, high: c_int) -> u64 {
    seg(handle).map_or(0, |s| {
        s.atomic_u64(layout::OFF_EPOCH + 8 * usize::from(high != 0))
            .load(Ordering::Acquire)
    })
}

/// Close a handle. `unlink != 0` also removes the shm object (only the creator should unlink).
///
/// # Safety
/// `handle` must be live and have no in-flight calls. It must not be used afterwards.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_close(handle: u64, unlink: c_int) -> ShmStatus {
    if handle == 0 {
        return error::NOT_ATTACHED;
    }
    let seg = Box::from_raw(handle as *mut Segment);
    if unlink != 0 && seg.created {
        libc::shm_unlink(seg.name.as_ptr() as *const c_char);
    }
    drop(seg); // munmap via Drop
    error::OK
}

/// Start a snapshot. The owner serializes complete begin/write/commit transactions.
///
/// # Safety
/// `handle` must be a live handle from create/attach.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_snapshot_begin(handle: u64) -> ShmStatus {
    match seg(handle) {
        Some(seg) if !seg.created => error::BAD_ARG,
        Some(seg) => {
            let mut writer = seg.writer.lock().unwrap();
            writer.pending.clear();
            writer.staging = true;
            error::OK
        }
        None => error::NOT_ATTACHED,
    }
}

/// # Safety
/// `handle` must be a live handle from create/attach.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_snapshot_commit(
    handle: u64,
    entry_count: u32,
    bump_instance_version: c_int,
) -> ShmStatus {
    match seg(handle) {
        Some(seg) if !seg.created => error::BAD_ARG,
        Some(seg) => seg.snapshot_commit(entry_count, bump_instance_version != 0),
        None => error::NOT_ATTACHED,
    }
}

/// # Safety
/// `handle` must be a live handle from create/attach.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_heartbeat(handle: u64) -> ShmStatus {
    match seg(handle) {
        Some(seg) => {
            let mut writer = seg.writer.lock().unwrap();
            writer.heartbeat = writer.heartbeat.wrapping_add(1);
            seg.atomic_u64(layout::OFF_HEARTBEAT)
                .store(writer.heartbeat, Ordering::Release);
            error::OK
        }
        None => error::NOT_ATTACHED,
    }
}

/// Read the header scalar fields (for a native reader / diagnostics). Any out-pointer may be null.
///
/// # Safety
/// `handle` must be a live handle from create/attach; non-null out-pointers must be writable.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_read_header(
    handle: u64,
    out_schema: *mut u32,
    out_sequence: *mut i64,
    out_entry_count: *mut u32,
    out_instance_version: *mut u64,
    out_heartbeat: *mut u64,
) -> ShmStatus {
    let seg = match seg(handle) {
        Some(seg) => seg,
        None => return error::NOT_ATTACHED,
    };
    if !out_schema.is_null() {
        *out_schema = seg.atomic_u32(layout::OFF_SCHEMA).load(Ordering::Acquire) & 0xFFFF;
    }
    fence(Ordering::Acquire);
    if !out_sequence.is_null() {
        *out_sequence = seg.atomic_i64(layout::OFF_SEQUENCE).load(Ordering::Acquire);
    }
    if !out_entry_count.is_null() {
        *out_entry_count = seg
            .atomic_u32(layout::OFF_ENTRY_COUNT)
            .load(Ordering::Acquire);
    }
    if !out_instance_version.is_null() {
        *out_instance_version = seg
            .atomic_u64(layout::OFF_INSTANCE_VERSION)
            .load(Ordering::Acquire);
    }
    if !out_heartbeat.is_null() {
        *out_heartbeat = seg
            .atomic_u64(layout::OFF_HEARTBEAT)
            .load(Ordering::Acquire);
    }
    error::OK
}

// ---------------------------------------------------------------------------
// C ABI: schema 7 per-slot data plane
// ---------------------------------------------------------------------------

/// Snapshot-write one schema-7 entry (call between snapshot_begin/commit); sets VALID.
///
/// # Safety
/// `handle` must be a live handle from create_v7/attach.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn mindie_wl_snapshot_write_entry_v4(
    handle: u64,
    slot: u32,
    instance_id: i32,
    endpoint_id: i32,
    role: u8,
    generation: u32,
    flags: u8,
    active_tokens: f64,
) -> ShmStatus {
    let Some(seg) = seg(handle) else {
        return error::NOT_ATTACHED;
    };
    if !seg.created {
        return error::BAD_ARG;
    }
    let mut writer = seg.writer.lock().unwrap();
    if !writer.staging || writer.pending.len() != slot as usize {
        return error::BAD_ARG;
    }
    if slot >= seg.max_entries {
        writer.pending.clear();
        writer.staging = false;
        return error::NO_SPACE;
    }
    writer.pending.push(Member {
        iid: instance_id,
        eid: endpoint_id,
        role,
        generation,
        flags,
        seed: active_tokens,
    });
    error::OK
}

/// Commit a tagged allocation. expected_count = -1 disables the scoring guard.
/// # Safety
/// The handle must be live. A non-null output must be writable.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn mindie_wl_cas_add_v7(
    handle: u64,
    slot: u32,
    iid: i32,
    eid: i32,
    tag: u32,
    expected: f64,
    delta: f64,
    expected_count: i64,
    out_actual: *mut f64,
) -> ShmStatus {
    let Some(seg) = seg(handle) else {
        return error::NOT_ATTACHED;
    };
    let count = match expected_count {
        -1 => None,
        n if u32::try_from(n).is_ok() => Some(n as u32),
        _ => return error::BAD_ARG,
    };
    let (status, bits) = seg.update_slot(slot, (iid, eid), tag, Some(expected), count, delta);
    if !out_actual.is_null() {
        *out_actual = f64::from_bits(bits);
    }
    status
}

/// Release only from the original slot lifetime. BLOCKED still permits release.
/// # Safety
/// The handle must be live. A non-null output must be writable.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_cas_sub_floor0(
    handle: u64,
    slot: u32,
    iid: i32,
    eid: i32,
    tag: u32,
    delta: f64,
    out_actual: *mut f64,
) -> ShmStatus {
    let Some(seg) = seg(handle) else {
        return error::NOT_ATTACHED;
    };
    let (status, bits) = seg.update_slot(slot, (iid, eid), tag, None, None, delta);
    if !out_actual.is_null() {
        *out_actual = f64::from_bits(bits);
    }
    status
}

/// Set/clear the BLOCKED flag on all VALID slots of an instance. `out_touched` gets the slot count.
///
/// # Safety
/// `handle` must be a live handle from create_v7/attach; `out_touched` may be null.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_set_blocked(
    handle: u64,
    instance_id: i32,
    blocked: c_int,
    out_touched: *mut u32,
) -> ShmStatus {
    let seg = match seg(handle) {
        Some(seg) => seg,
        None => return error::NOT_ATTACHED,
    };
    let touched = match seg.set_blocked(instance_id, blocked != 0) {
        Ok(n) => n,
        Err(status) => return status,
    };
    if !out_touched.is_null() {
        *out_touched = touched;
    }
    error::OK
}

/// Decode in physical slot order. Never let a short buffer silently truncate the pool.
unsafe fn load_rows<T>(
    handle: u64,
    out: *mut T,
    cap: u32,
    out_n: *mut u32,
    read: impl Fn(&Slot) -> T,
) -> ShmStatus {
    let Some(s) = seg(handle) else {
        return error::NOT_ATTACHED;
    };
    let n = s.current_entry_count();
    if n > cap {
        return error::NO_SPACE;
    }
    if n > 0 && out.is_null() {
        return error::BAD_ARG;
    }
    for i in 0..n {
        out.add(i as usize).write(read(s.slot(i)));
    }
    if !out_n.is_null() {
        *out_n = n;
    }
    error::OK
}

/// # Safety
/// The handle must be live, out must hold cap writable rows, and out_n must be null or writable.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_load_scores_v7(
    handle: u64,
    out: *mut ScoreEntry,
    cap: u32,
    out_n: *mut u32,
) -> ShmStatus {
    load_rows(handle, out, cap, out_n, Slot::score)
}

/// # Safety
/// The handle must be live, out must hold cap writable rows, and out_n must be null or writable.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_load_metrics_v7(
    handle: u64,
    out: *mut LoadedEntry,
    cap: u32,
    out_n: *mut u32,
) -> ShmStatus {
    load_rows(handle, out, cap, out_n, Slot::read)
}

/// # Safety
/// The handle must be live and out must point to a writable row.
#[no_mangle]
pub unsafe extern "C" fn mindie_wl_load_entry_v7(
    handle: u64,
    slot: u32,
    out: *mut LoadedEntry,
) -> ShmStatus {
    let Some(s) = seg(handle) else {
        return error::NOT_ATTACHED;
    };
    if slot >= s.current_entry_count() {
        return error::SLOT_INVALID;
    }
    if out.is_null() {
        return error::BAD_ARG;
    }
    out.write(s.slot(slot).read());
    error::OK
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::CString;

    fn unique_name(tag: &str) -> String {
        // Darwin PSHMNAMLEN is 31 including the leading '/'; keep this short.
        format!("mw{}_{}", std::process::id(), tag)
    }

    #[test]
    fn create_write_reattach_roundtrip() {
        let name = unique_name("rt");
        let cn = CString::new(name.clone()).unwrap();
        unsafe {
            let mut h: u64 = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 16, &mut h), error::OK);
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    0,
                    1,
                    10,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    7.0
                ),
                error::OK
            );
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    1,
                    2,
                    20,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    9.0
                ),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_commit(h, 2, 1), error::OK);
            assert_eq!(mindie_wl_heartbeat(h), error::OK);

            // Independent attach observes the committed, stable (even) snapshot.
            let mut h2: u64 = 0;
            assert_eq!(mindie_wl_attach(cn.as_ptr(), &mut h2), error::OK);
            let mut schema = 0u32;
            let mut seq = 0i64;
            let mut count = 0u32;
            let mut ver = 0u64;
            let mut hb = 0u64;
            assert_eq!(
                mindie_wl_read_header(h2, &mut schema, &mut seq, &mut count, &mut ver, &mut hb),
                error::OK
            );
            assert_eq!(schema, SCHEMA_VERSION as u32);
            assert_eq!(seq % 2, 0);
            assert_eq!(count, 2);
            assert_eq!(ver, 1);
            assert_eq!(hb, 1);

            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h2, 0, &mut row), error::OK);
            assert_eq!(row.score.instance_id, 1);
            assert_eq!(row.score.active_tokens, 7.0);

            assert_eq!(mindie_wl_close(h2, 0), error::OK);
            assert_eq!(mindie_wl_close(h, 1), error::OK); // creator unlinks
        }
    }

    #[test]
    fn snapshot_commit_exposes_odd_sequence_then_even() {
        use std::sync::mpsc::channel;

        let name = unique_name("odd");
        let cn = CString::new(name).unwrap();
        unsafe {
            let mut h: u64 = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 4, &mut h), error::OK);
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    0,
                    1,
                    10,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    0.0
                ),
                error::OK
            );
            let (reached_tx, reached_rx) = channel();
            let (resume_tx, resume_rx) = channel();
            seg(h).unwrap().set_test_commit_sync(TestCommitSync {
                reached: reached_tx,
                resume: resume_rx,
            });
            let commit = std::thread::spawn(move || mindie_wl_snapshot_commit(h, 1, 1));
            if reached_rx
                .recv_timeout(std::time::Duration::from_secs(5))
                .is_err()
            {
                let _ = resume_tx.send(());
                let _ = commit.join();
                panic!("snapshot_commit did not expose its odd sequence");
            }
            assert_eq!(
                seg(h)
                    .unwrap()
                    .atomic_i64(layout::OFF_SEQUENCE)
                    .load(Ordering::Acquire)
                    % 2,
                1,
                "snapshot_commit must expose an odd sequence while publishing"
            );
            resume_tx.send(()).unwrap();
            assert_eq!(commit.join().unwrap(), error::OK);
            assert_eq!(
                seg(h)
                    .unwrap()
                    .atomic_i64(layout::OFF_SEQUENCE)
                    .load(Ordering::Acquire)
                    % 2,
                0,
                "snapshot_commit must publish an even sequence after commit"
            );
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn create_rejects_zero_and_over_capacity() {
        let name = unique_name("bound");
        let cn = CString::new(name).unwrap();
        unsafe {
            let mut h = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 0, &mut h), error::BAD_ARG);
            assert_eq!(
                mindie_wl_create_v7(cn.as_ptr(), layout::DEFAULT_MAX_ENTRIES + 1, &mut h),
                error::BAD_ARG
            );
            assert_eq!(h, 0);
        }
    }

    #[test]
    fn staging_and_failed_snapshot_do_not_perturb_seqlock() {
        unsafe {
            let (h, _cn) = v4_single_entry("stage_seq");
            let before = seg(h)
                .unwrap()
                .atomic_i64(layout::OFF_SEQUENCE)
                .load(Ordering::Acquire);
            assert_eq!(before % 2, 0);

            // Staging alone (or a Python exception before commit) must never leave sequence odd.
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                seg(h)
                    .unwrap()
                    .atomic_i64(layout::OFF_SEQUENCE)
                    .load(Ordering::Acquire),
                before
            );

            // Non-contiguous slot fails with BAD_ARG without perturbing the seqlock.
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    2,
                    1,
                    10,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    0.0
                ),
                error::BAD_ARG
            );
            assert_eq!(
                seg(h)
                    .unwrap()
                    .atomic_i64(layout::OFF_SEQUENCE)
                    .load(Ordering::Acquire),
                before
            );

            // A failing validate_plan (live migration) must also leave the seqlock untouched.
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(h, 0, 0, 0, 0, 0, 0, 0.0),
                error::OK
            );
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    1,
                    1,
                    10,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    0.0
                ),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_commit(h, 2, 1), error::BAD_ARG);
            assert_eq!(
                seg(h)
                    .unwrap()
                    .atomic_i64(layout::OFF_SEQUENCE)
                    .load(Ordering::Acquire),
                before
            );

            // A valid commit advances the seqlock by 2 (odd during publish, even after).
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    0,
                    1,
                    10,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    0.0
                ),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_commit(h, 1, 1), error::OK);
            assert_eq!(
                seg(h)
                    .unwrap()
                    .atomic_i64(layout::OFF_SEQUENCE)
                    .load(Ordering::Acquire),
                before + 2
            );
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn create_recovers_from_orphan() {
        let name = unique_name("orphan");
        let cn = CString::new(name).unwrap();
        unsafe {
            let mut h1: u64 = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 4, &mut h1), error::OK);
            // Leak the mapping (simulate a crashed writer that never unlinked).
            std::mem::forget(Box::from_raw(h1 as *mut Segment));
            // A fresh create over the orphan must succeed (unlink + recreate).
            let mut h2: u64 = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 4, &mut h2), error::OK);
            assert_eq!(mindie_wl_close(h2, 1), error::OK);
        }
    }

    // --- schema 7 ledger ---

    unsafe fn v4_single_entry(tag: &str) -> (u64, CString) {
        let cn = CString::new(unique_name(tag)).unwrap();
        let mut h: u64 = 0;
        assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 8, &mut h), error::OK);
        assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
        // slot 0: instance 1, endpoint 10, generation 0, tokens 0.0
        assert_eq!(
            mindie_wl_snapshot_write_entry_v4(h, 0, 1, 10, layout::ROLE_PREFILL, 0, 0, 0.0),
            error::OK
        );
        assert_eq!(mindie_wl_snapshot_commit(h, 1, 1), error::OK);
        (h, cn)
    }

    #[test]
    fn cas_add_ok_and_stale_changed() {
        unsafe {
            let (h, _cn) = v4_single_entry("cas_ok");
            let mut actual = -1.0f64;
            // expected matches current (0.0) -> Ok, tokens become 3.0
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 3.0, -1, &mut actual),
                error::OK
            );
            assert_eq!(actual, 3.0);
            // stale expected (0.0 != 3.0) -> Changed, returns current 3.0, no add
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 100.0, -1, &mut actual),
                error::CHANGED
            );
            assert_eq!(actual, 3.0);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn cas_sub_floor0_never_negative() {
        unsafe {
            let (h, _cn) = v4_single_entry("floor0");
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 5.0, -1, &mut actual),
                error::OK
            );
            // subtract more than present -> floors at 0
            assert_eq!(
                mindie_wl_cas_sub_floor0(h, 0, 1, 10, 1, 9.0, &mut actual),
                error::OK
            );
            assert_eq!(actual, 0.0);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn total_requests_counts_allocations_not_releases() {
        // stat="total_cnt" source: cumulative allocation counter, monotonic while the
        // endpoint's slot lives; release must not decrement it.
        unsafe {
            let (h, _cn) = v4_single_entry("total");
            let mut actual = -1.0f64;
            for _ in 0..3 {
                assert_eq!(
                    mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 1.0, -1, &mut actual),
                    error::OK
                );
                // Reset tokens so the next allocation's expected matches again.
                assert_eq!(
                    mindie_wl_cas_sub_floor0(h, 0, 1, 10, 1, 1.0, &mut actual),
                    error::OK
                );
            }
            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h, 0, &mut row), error::OK);
            assert_eq!(row.total_requests, 3);
            // One more release: total must stay 3 (in-flight hits 0, cumulative untouched).
            assert_eq!(
                mindie_wl_cas_sub_floor0(h, 0, 1, 10, 1, 1.0, &mut actual),
                error::BAD_ARG
            );
            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h, 0, &mut row), error::OK);
            assert_eq!(row.total_requests, 3);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn attach_refuses_foreign_schema() {
        // A segment written by a different schema version must be refused at attach:
        // mixed old/new processes over one segment would corrupt the wider schema-7 stride.
        unsafe {
            let name = unique_name("schemagate");
            let cn = CString::new(name).unwrap();
            let mut h: u64 = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 4, &mut h), error::OK);
            // Overwrite the on-wire schema_version (offset 4, u16) to a foreign value.
            let seg = seg(h).unwrap();
            let schema_word = 4u32; // schema 4 low half, padding 0
            seg.atomic_u32(layout::OFF_SCHEMA)
                .store(schema_word, Ordering::Relaxed);
            let mut h2: u64 = 0;
            assert_eq!(
                mindie_wl_attach(cn.as_ptr(), &mut h2),
                error::SCHEMA_MISMATCH
            );
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn blocked_flag_gates_cas_add() {
        unsafe {
            let (h, _cn) = v4_single_entry("blocked");
            let mut touched = 0u32;
            assert_eq!(mindie_wl_set_blocked(h, 1, 1, &mut touched), error::OK);
            assert_eq!(touched, 1);
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 1.0, -1, &mut actual),
                error::BLOCKED
            );
            assert_eq!(actual, 0.0); // unchanged
                                     // clearing the flag re-enables allocation
            assert_eq!(mindie_wl_set_blocked(h, 1, 0, &mut touched), error::OK);
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 1.0, -1, &mut actual),
                error::OK
            );
            assert_eq!(actual, 1.0);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn tag_mismatch_is_slot_invalid() {
        unsafe {
            let (h, _cn) = v4_single_entry("gen");
            let mut actual = -1.0f64;
            // slot tag is 1; caller remembers 2 -> SlotInvalid (ABA guard)
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 2, 0.0, 1.0, -1, &mut actual),
                error::SLOT_INVALID
            );
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn missing_slot_is_slot_invalid() {
        unsafe {
            let (h, _cn) = v4_single_entry("missing");
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 999, 999, 1, 0.0, 1.0, -1, &mut actual),
                error::SLOT_INVALID
            );
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn concurrent_snapshot_and_cas_on_same_handle_conserve_total() {
        use std::sync::{Arc, Barrier};

        // Publishing the unchanged slot must preserve concurrent allocations on the same handle.
        unsafe {
            let cn = CString::new(unique_name("conserve")).unwrap();
            let mut h: u64 = 0;
            assert_eq!(mindie_wl_create_v7(cn.as_ptr(), 8, &mut h), error::OK);
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(h, 0, 1, 10, layout::ROLE_PREFILL, 0, 0, 0.0),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_commit(h, 1, 1), error::OK);

            let n_threads = 8usize;
            let per_thread = 2000usize;
            let start = Arc::new(Barrier::new(n_threads + 1));
            let mut joins = Vec::new();
            for _ in 0..n_threads {
                let start = Arc::clone(&start);
                joins.push(std::thread::spawn(move || {
                    start.wait();
                    for _ in 0..per_thread {
                        loop {
                            let mut actual = 0.0f64;
                            let mut row = ScoreEntry::default();
                            let mut count = 0;
                            assert_eq!(
                                mindie_wl_load_scores_v7(h, &mut row, 1, &mut count),
                                error::OK
                            );
                            assert_eq!(count, 1);
                            assert_eq!(row.flags, layout::FLAG_VALID);
                            let status = mindie_wl_cas_add_v7(
                                h,
                                0,
                                1,
                                10,
                                row.slot_tag,
                                row.active_tokens,
                                1.0,
                                -1,
                                &mut actual,
                            );
                            if status == error::OK {
                                break;
                            }
                            assert_eq!(status, error::CHANGED);
                        }
                    }
                }));
            }
            start.wait();
            for _ in 0..1_000 {
                assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
                assert_eq!(
                    mindie_wl_snapshot_write_entry_v4(h, 0, 1, 10, layout::ROLE_PREFILL, 0, 0, 0.0),
                    error::OK
                );
                assert_eq!(mindie_wl_snapshot_commit(h, 1, 1), error::OK);
            }
            for j in joins {
                j.join().unwrap();
            }
            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h, 0, &mut row), error::OK);
            assert_eq!(row.score.active_tokens, (n_threads * per_thread) as f64);
            assert_eq!(row.total_requests, (n_threads * per_thread) as u64);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn cas_add_rejects_nan_and_negative_delta() {
        unsafe {
            let (h, _cn) = v4_single_entry("bad_add");
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, f64::NAN, -1, &mut actual),
                error::BAD_ARG
            );
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, -1.0, -1, &mut actual),
                error::BAD_ARG
            );
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, f64::INFINITY, -1, &mut actual),
                error::BAD_ARG
            );
            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h, 0, &mut row), error::OK);
            assert_eq!(row.score.active_tokens, 0.0);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn cas_sub_floor0_rejects_nan_and_negative_delta() {
        unsafe {
            let (h, _cn) = v4_single_entry("bad_sub");
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 5.0, -1, &mut actual),
                error::OK
            );
            assert_eq!(
                mindie_wl_cas_sub_floor0(h, 0, 1, 10, 1, f64::NAN, &mut actual),
                error::BAD_ARG
            );
            assert_eq!(
                mindie_wl_cas_sub_floor0(h, 0, 1, 10, 1, -1.0, &mut actual),
                error::BAD_ARG
            );
            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h, 0, &mut row), error::OK);
            assert_eq!(row.score.active_tokens, 5.0);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn snapshot_does_not_clobber_in_flight_tokens() {
        unsafe {
            let (h, _cn) = v4_single_entry("noclobber");
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 11.0, -1, &mut actual),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            // Same pair, stale caller tokens=0 must not store over the CAS result.
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(
                    h,
                    0,
                    1,
                    10,
                    layout::ROLE_PREFILL,
                    0,
                    layout::FLAG_VALID,
                    0.0
                ),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_commit(h, 1, 1), error::OK);
            let mut row = LoadedEntry::default();
            assert_eq!(mindie_wl_load_entry_v7(h, 0, &mut row), error::OK);
            assert_eq!(row.score.active_tokens, 11.0);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn snapshot_refuses_live_migration_without_clobbering_receipts() {
        unsafe {
            let (h, _cn) = v4_single_entry("move");
            assert_eq!(mindie_wl_snapshot_begin(h), error::OK);
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(h, 0, 0, 0, 0, 0, 0, 0.0),
                error::OK
            );
            assert_eq!(
                mindie_wl_snapshot_write_entry_v4(h, 1, 1, 10, 0, 0, layout::FLAG_VALID, 0.0),
                error::OK
            );
            assert_eq!(mindie_wl_snapshot_commit(h, 2, 1), error::BAD_ARG);
            assert_eq!(seg(h).unwrap().slot(0).score().slot_tag, 1);
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }

    #[test]
    fn load_entries_batches_and_slot_hint_cas_is_o1() {
        unsafe {
            let (h, _cn) = v4_single_entry("batch");
            let mut buf = [ScoreEntry::default(); 4];
            let mut n = 0u32;
            assert_eq!(
                mindie_wl_load_scores_v7(h, buf.as_mut_ptr(), 4, &mut n),
                error::OK
            );
            assert_eq!(n, 1);
            assert_eq!(buf[0].instance_id, 1);
            assert_eq!(buf[0].endpoint_id, 10);
            let mut actual = -1.0f64;
            assert_eq!(
                mindie_wl_cas_add_v7(h, 0, 1, 10, 1, 0.0, 3.0, -1, &mut actual),
                error::OK
            );
            assert_eq!(actual, 3.0);
            assert_eq!(
                mindie_wl_cas_add_v7(h, 3, 1, 10, 1, 3.0, 1.0, -1, &mut actual),
                error::SLOT_INVALID
            );
            assert_eq!(mindie_wl_close(h, 1), error::OK);
        }
    }
}
