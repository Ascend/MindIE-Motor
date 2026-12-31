# Coordinator Scheduling Hot Path Rust Design Document

## Architecture Overview

```text
Controller -- POST /instances/refresh --> Mgmt process (control-plane SoT)
                                             +-- InstanceManager master / KV registry
                                             +-- CircuitBreaker + /health probe / Precision
                                             +-- ZMQ PUB (instances_changed / circuit_breaker)
                                             +-- ZMQ ROUTER (cold-start GET / CB reports / precision RPC)
                                             +-- Rust SHM writer (snapshot / heartbeat / set_blocked)
                                                            |
                                                    POSIX SHM (Schema 7)
                                                            |
Inference Worker x N <-- Rust atomic load / CAS -------------+
  +-- Python policy (LB / KVA / RR / plugin) + allocate_arbitration
  +-- RequestManager (holds AllocationTicket)
  +-- ZMQ SUB (incremental cache updates) + DEALER (control-plane reports and cold-start GET only)

Obs process <-- ZMQ SUB / GET (Mgmt) --> /metrics
```

The Coordinator no longer runs a separate Scheduler subprocess: control-plane capabilities are unified into the Mgmt process, and the hot-path load accounting is done by each Inference Worker through same-host POSIX shared memory and an in-process Rust `cdylib` atomic CAS; load balancing, KV affinity, round-robin, and plugin scoring logic stays on the Python side.

**Core boundaries**:

- **Zero ZMQ on the data plane**: after local scoring, the Worker executes CAS allocation and release directly on SHM slots, no longer going through `ALLOCATE_ONLY` / `UPDATE_WORKLOAD` / `REFRESH_INSTANCES` RPCs.
- **Single writer on the control plane**: only the Mgmt process modifies the membership table, circuit-breaker flags, and heartbeats; Workers only perform load additions and subtractions on known valid slots.
- **Algorithms stay in Python**: Rust provides only conditional-commit and identity-validation primitives, without rewriting the scoring formulas; on a CAS conflict, the same set of Python arbitration functions reselect.
- **In-process `cdylib`**: no new standalone scheduling process, no `pyo3`, reusing the same packaging approach as [KV Conductor](kv_conductor.md). For the circuit breaker and precision state machines, see the [circuit breaker design](circuit_breaker_design.md), [precision detection](fault_tolerance/precision_detection.md), and the [Coordinator developer guide](../developer_guide/components/coordinator.md).

**Module responsibilities**:

| Module | File | Responsibility |
|------|------|------|
| Slot atomic ledger | `motor/coordinator/workload_shm_rs/src/ledger.rs` | 64 B dual `AtomicU128` slots, `slot_tag` validation, and saturation statistics |
| Shared segment and FFI | `motor/coordinator/workload_shm_rs/src/lib.rs` | POSIX `shm_open`/`mmap`, deferred seqlock snapshots, and ABI 6 exports |
| Layout and status codes | `motor/coordinator/workload_shm_rs/src/{layout,error}.rs` | Schema 7 offsets, flag bits, and status code definitions |
| Native bindings | `motor/coordinator/scheduler/runtime/workload_shm/native.py` | `ctypes` bindings, ABI/Schema strong validation, and the `WorkloadShm` wrapper |
| Mgmt writer | `motor/coordinator/scheduler/runtime/workload_shm/writer.py` | Snapshot orchestration, fixed-slot maintenance, in-place readdress detection, and hot takeover |
| Worker reader | `motor/coordinator/scheduler/runtime/workload_shm/reader.py` | Seqlock batch reads, cache write-back, and heartbeat staleness detection |
| Scheduler client | `motor/coordinator/scheduler/runtime/scheduler_client.py` | Local selection, CAS commit/reselect, Decode contention backoff, and ticket release |
| Shared arbitration | `motor/coordinator/scheduler/allocate_arbitration.py` | Candidate validation and global LB / KVA conflict reselection |
| Ticket model | `motor/coordinator/domain/scheduling.py` | `AllocationTicket`, `AllocatedWorkload`, `DecodeAllocationContention` |

## Shared Memory Layout

**Why dual 128-bit CAS and `slot_tag`**:

If the Worker validated identity first and then did CAS only on the 64-bit floating-point load, when Mgmt replaced slot A with slot B (also load 0) between the two steps, the old CAS could still write the load through to B; if an old request's deferred release re-looked up the slot by current identity, it could also cross-generation mis-deduct a new endpoint.

Schema 7 maintains an independently monotonically increasing 30-bit `slot_tag` for each physical slot (`1..2^30-1`, 0 reserved). When a slot is deleted, a `VALID=0` tombstone is written and the original tag kept; the tag increments only on the next publish. Even with A -> B -> A and the load back to zero, old allocations and old release tickets immediately become invalid due to tag mismatch:

```text
Time   slot 0         slot 1                       slot 2
t0     C - tag 3      A - tag 100 - tokens 0       D - tag 8
                        +- Worker reads tag 100, plans to add 40
t1     C - tag 3      empty - tag 100 - VALID 0    D - tag 8
t2     C - tag 3      B - tag 101 - tokens 0       D - tag 8
                        +- old CAS fails on tag mismatch, B stays 0
t3     C - tag 3      A - tag 102 - tokens 0       D - tag 8
                        +- old A's release ticket invalid, no cross-generation deduction
```

**Header (128 B, little-endian)**: the shared segment's total length is `128 + 64 x max_entries` bytes; the product's fixed cap is `10240` slots, and both the creating side and the Python binding side reject a capacity of `0` or over the cap before allocation.

| Byte offset | Size | Field | Description |
|---|---|---|---|
| `0-7` | 8 B | `magic` / `schema_version` / pad | `0x574B4C44` (`"WKLD"`), Schema `7` |
| `8-23` | 16 B | `sequence` / `entry_count` / `max_entries` | Membership table seqlock (even stable, odd writing; normal CAS does not increment) |
| `24-63` | 40 B | `instance_version` / `heartbeat` / three role seqs | Instance version, 1 s heartbeat, `prefill` / `decode` / `hybrid` change counters |
| `64-79` | 16 B | `epoch` | A non-zero 128-bit random identifier from `/dev/urandom`, distinguishing same-name rebuilt segments |
| `80-95` | 16 B | `strides` / `mode` | Header length and stride encoding, plus the `F128 = 128` mode flag |
| `96-127` | 32 B | Reserved | Ensures the slot array starts at a 64 B boundary |

**Slot (64 B, 64-byte aligned)**:

| In-slot offset | Storage type | Content |
|---|---|---|
| `0-7` | `AtomicU64` | `instance_id` (low 32 bits) and `endpoint_id` (high 32 bits) |
| `8-15` | `AtomicU64` | `role` (low 8 bits), reserved bits, and 32-bit logical `generation` (high 32 bits) |
| `16-31` | `AtomicU128` (`ledger`) | Main ledger, 16 B aligned, single CAS jointly commits identity and load |
| `32-47` | `AtomicU128` (`stats`) | Cumulative metrics; high 64 bits are the same-generation `slot_tag`, low 64 bits are `total_requests` |
| `48-63` | Reserved padding | Pads to 64 B cache line, isolating false sharing between adjacent slots |

Main ledger `ledger` bit layout:

```text
[127] VALID (1b) | [126] BLOCKED (1b) | [125..96] slot_tag (30b) | [95..64] request_count (32b) | [63..0] active_tokens (f64 bits)
```

**Concurrent read order and dual-word semantics**:

```text
Slot::publish():  invalidate(VALID=0) -> stats(tag) -> ids -> role_generation -> ledger(VALID=1, tag) [Release]
Slot::score():    ledger [Acquire] -> ids -> role_generation -> ledger(verify VALID and tag) [Acquire]
Slot::read():     score() -> stats(verify tag) [Acquire]
```

- **Identity consistency**: `Slot::score()` re-reads the main ledger after reading the identity fields. If the second read finds the slot invalid or the tag changed, an invalid row is returned. A same-generation CAS may update the load and in-flight count, and the read may still use the first ledger read. `Slot::read()` additionally validates the cumulative statistics' tag.
- **Dual-word separation**: the main ledger determines allocation success; `total_requests` is independently CAS-incremented by the original `slot_tag` only after a successful allocation, stopping on generation change and staying saturated at `u64::MAX`. The scoring path reads only the 32 B `ScoreEntry` (skipping `stats`), and the release path updates only the main ledger; the two atomic words provide no joint transaction.

## Membership Snapshot and Control Plane

**Deferred seqlock snapshot publishing**:

Handles within the same process maintain the writer staging and header counts through a mutex, with Mgmt serially orchestrating the complete snapshot transaction. Slot reads and CAS go through shared atomic fields.

```text
snapshot_begin()       -> clear the process-private pending, set staging=true (does not touch the shared seqlock)
snapshot_write_entry() -> write pending in slot order (slots must be contiguous; over-capacity clears staging and returns NO_SPACE)
snapshot_commit()      -> 1) validate_plan() checks capacity, staged entry count, duplicate identities, live slot positions, and tag headroom
                          2) a pre-check failure clears staging and returns the error, with the seqlock left even and undisturbed
                          3) after the pre-check passes, begin_write() sets odd -> per-slot publish/invalidate -> update version and sequence -> end_write() sets even
```

Deferring `begin_write()` until after `validate_plan()` passes both shortens the seqlock's odd window and avoids the seqlock staying odd (blocking Worker reads) due to non-contiguous writes or Python exceptions.
Before allocating the ctypes row array, the Worker re-checks that the header `entry_count` does not exceed `10240`, and requires the rows returned between two stable-seqlock samples to match the header count; a read failure or count mismatch triggers a retry, and after exhaustion the last valid slot metadata, workload, and heartbeat staleness are kept, without treating the failure as a legitimate empty snapshot.

**Fixed slots, in-place readdressing, and hot takeover**:

- **Live slots do not move**: surviving `(instance_id, endpoint_id)` pairs keep their original slot and in-flight counts; new members prefer the lowest free slot, initialized with `InstanceManager`'s finite positive load (the rest zeroed); off-pool slots and the shrunk table tail get `VALID=0` tombstones. When a slot's `slot_tag` reaches `2^30 - 1`, `OVERFLOW` is returned and the shared segment must be rebuilt.
- **In-place readdress detection**: `writer.py` tracks the immutable routing quadruple `(job_name, role, ip, business_port)`. On a `SET` in-place readdress without a prior `DEL`, the logical `generation` advances, driving Rust to publish a new `slot_tag`.
- **External `native` takeover**: when constructing `WorkloadSharedMemoryOwner` from an existing `native` handle, `_load_existing_pairs()` also reads out the existing slot numbers and `generation`; the first snapshot keeps the existing physical slots, and the quadruple change is compared only for slots whose identities are already recorded in `self._identities`, avoiding a hot takeover misjudging existing endpoints as readdressed and zeroing the load; subsequent `SET` readdressing after the takeover still advances the generation normally.

**Circuit breaking, precision, and the slimmed ZMQ control plane**:

- **Circuit-breaking final gate**: `CircuitBreakerManager` and `/health` probing stay in Mgmt (3 consecutive failures trigger OPEN, exponential backoff `30s..300s`, `SET` clears the whole table, `DEL` clears the single instance). On a state change, a `circuit_breaker` PUB is sent, and `BLOCKED` is set/cleared on the main ledger through `set_blocked`'s atomic `fetch_or` / `fetch_and`; a broken slot rejects new allocations while still allowing in-flight request releases.
- **Precision and observability**: the precision alarm state and clear counts are kept in Mgmt; `ObservabilityServer` gets the instance view through Mgmt's PUB/GET.

| ZMQ RPC (`scheduler_frontend`) | Status / owner | Description |
|---|---|---|
| `ALLOCATE_ONLY` / `UPDATE_WORKLOAD` / `REFRESH_INSTANCES` | Removed | Allocation/release moved to SHM CAS; instance refresh lands locally in Mgmt |
| `GET_AVAILABLE_INSTANCES` | Mgmt | Full sync on cold start, PUB message loss, or heartbeat staleness; returns `workload_shm_name` and `workload_shm_epoch` |
| `CIRCUIT_BREAKER_REPORT` | Mgmt | Worker fire-and-forget reports of request success/failure |
| Precision control-plane RPC | Mgmt | `RECORD_PRECISION_RESULT` / `FINISH_PRECISION_ACTION` / `DISMISS_PRECISION_ALARM_STATE` |

## Hot-Path Scheduling and Release

```text
select_and_allocate (Worker-local, no ZMQ):
  1. Batch-read this role's ScoreEntry via seqlock (membership cached by instance_version; load atomically loaded each time)
  2. Python policy scores, recording candidates' (slot, slot_tag, expected)
  3. native.cas_add(iid, eid, slot_tag, expected, delta, slot=slot)
        Ok                               -> generate AllocationTicket + AllocatedWorkload; try/except writes back the local state
        Changed                          -> refresh the load and call allocate_arbitration.py to reselect (at most 64 rounds)
        Blocked / SlotInvalid / Overflow -> exclude that candidate and reselect (pinned scenarios fall back per the affinity rules)

release (normal end / PD phased release / rollback / residual cleanup):
  verify ticket.shm_epoch consistency -> native.cas_sub_floor0(iid, eid, slot_tag, tokens, slot=slot)
```

**Policy arbitration and conflict reselection**:

| Policy | Initial selection criteria | Reselection on conflict or invalidation |
|---|---|---|
| `load_balance` | `endpoint_load + w x (instance_load / n_ep)` (default `w = 0.05`), ties broken by `client_index` | After refreshing the load, goes through `allocate_arbitration.py` for global reselection |
| `kv_cache_affinity` (`unified`) | `prefill_load_scale x prefill_cost + load_weight x load_cost`, committing `ISL - matched_tokens` | Recomputes the composite score with the cached `prefill_cost` and fresh load |
| `kv_cache_affinity` (`load_gated`) | First takes topN by load, then prefers by hit prefix | Reselected only within the original candidate set by the latest load |
| `round_robin` | In-process round-robin, committing 0 (still increments the in-flight and cumulative counts) | Accepts the proposal or reselects after excluding unavailable slots |
| External policy plugin (v2 / v3) | After the async return, re-verifies that the `reader` mapping has not switched and `(slot, slot_tag)` unchanged; otherwise records `membership_changed` and falls back | v2 retries the plugin for the first 3 rounds then falls back; v3 falls back to the built-in policy on conflict |

**Contention retry and Decode backoff**:

- **Count guard**: `mindie_wl_cas_add_v7` supports an optional `expected_count` (`-1` disables, `0..=u32::MAX` enables); when disabled, only count contention may be retried inside Rust up to 8 times, returning `Changed` beyond that. A zero-delta request normally increments `request_count` and `total_requests`; a non-finite load or `request_count == u32::MAX` returns `OVERFLOW`.
- **Log noise reduction**: `select_and_allocate` tries at most 64 rounds; the authoritative reselection's per-round candidate logs are demoted to `DEBUG`, with an `INFO` summary only on a successful commit.
- **Decode last-round backoff**: for Decode requests with engine or dispatch capability constraints, a non-migration fallback path throws `DecodeAllocationContention` when the last-round CAS still encounters `Changed`; `UnifiedPDRouter` backs off 1 ms, keeping the existing Prefill reservation and constraints, retrying the Decode allocation only once, and on another exhaustion records the exception state and the corresponding trace before returning 503. With no matching engine, 503 is returned directly.

**Allocation tickets and safe release**:

- **Zero-intrusion passthrough**: on a successful allocation, an immutable `AllocationTicket(shm_epoch, instance_id, endpoint_id, slot_tag, slot, active_tokens)` is generated and hung on `AllocatedWorkload(ticket=Field(exclude=True))`, without changing the `RequestManager` structure or the external serialization protocol; `BaseRouter` and `WorkloadActionHandler` uniformly pass the original ticket through with `model_copy`.
- **Post-commit fault tolerance**: after the main ledger CAS accepts the deduction, the local cache write-back, session affinity recording, and observability logging are wrapped in `try/except`, preventing a local exception from causing a double allocation or a lost ticket.
- **Cross-generation mis-deduction rejected**: `update_workload` accepts only `RELEASE_TOKENS` and a valid `AllocatedWorkload` (missing ticket or endpoint mismatch rejected directly). Release first validates `epoch`; a cross-segment or `SLOT_INVALID` return is treated as an already-retired finalization, without re-querying the current cache; a valid slot executes `cas_sub_floor0` (load floor 0, `request_count` decremented), and an in-flight count of 0 returns `BAD_ARG`.

## C ABI and Status Codes

**Why in-process `cdylib` + `ctypes`**:

| Dimension | `kv_conductor` | `workload_shm_rs` (this design) |
|---|---|---|
| Problem domain | Cluster-level KV prefix index | Same-host multiprocess scheduling ledger |
| Runtime form | Standalone process + HTTP | In-process `cdylib` + POSIX SHM |
| Python calls | HTTP API | `ctypes` + stable C ABI (no `pyo3`/`maturin`) |
| Packaging | `build.sh` copies the binary into `package_data` | `build.sh` copies the `.so` into `package_data` |

`pyo3` is not introduced to avoid conflicts with the repository's existing `setup.py` packaging system and the multi-version CPython ABI matrix.

**ABI 6 exported interfaces**: before mounting, Python strongly validates `mindie_wl_abi_version() == 6` and `mindie_wl_schema_version() == 7`; `u128` atomic words do not cross the C ABI boundary.

- **Segment and control plane**: `mindie_wl_create_v7`, `mindie_wl_attach`, `mindie_wl_epoch`, `mindie_wl_close`, `mindie_wl_read_header`, `mindie_wl_heartbeat`, `mindie_wl_snapshot_begin`, `mindie_wl_snapshot_write_entry_v4`, `mindie_wl_snapshot_commit`, `mindie_wl_set_blocked`.
- **Data plane and read path**: `mindie_wl_cas_add_v7`, `mindie_wl_cas_sub_floor0`, `mindie_wl_load_scores_v7` (32 B `ScoreEntry`), `mindie_wl_load_metrics_v7` / `mindie_wl_load_entry_v7` (40 B `LoadedEntry`). A single-slot read beyond the published slot range returns `SLOT_INVALID`; in-range holes return invalid rows.
- **Epoch reading**: `mindie_wl_epoch` accepts an `int` select parameter; passing 0 reads the low 64 bits, and a non-zero value reads the high 64 bits.

**Status code definitions**:

| Status code | Constant | Meaning |
|---|---|---|
| `0` | `OK` | Success |
| `1` | `CHANGED` | `expected` / `expected_count` mismatch, or count-contention retry limit exceeded |
| `2` | `BLOCKED` | The slot is broken; allocation rejected (release allowed) |
| `3` | `SLOT_INVALID` | Slot out of range, invalid, identity mismatch, or `slot_tag` re-generationed |
| `4` | `SCHEMA_MISMATCH` | Incompatible `magic` / `schema` / stride / alignment / `epoch` |
| `5` | `NOT_ATTACHED` | Handle is null or not attached |
| `6` | `NO_SPACE` | Exceeds `max_entries` or the output buffer is insufficient |
| `7` | `SYSCALL` | `shm_open` / `ftruncate` / `mmap` / `/dev/urandom` call failure |
| `8` | `BAD_ARG` | Invalid arguments (non-finite/negative delta, non-contiguous write, staged entry count mismatch, empty-slot deduction, live-slot move, etc.) |
| `9` | `OVERFLOW` | Non-finite load, `request_count` at `u32::MAX`, or `slot_tag` exhausted |
| `10` | `UNSUPPORTED_ATOMICS` | The current platform does not support lock-free `AtomicU128` |

## Build and Runtime Constraints

**Runtime prerequisites and segment lifecycle**:

- **Platform gate**: only 64-bit little-endian targets are supported; both create and attach require `portable_atomic::AtomicU128::is_lock_free()` to be true, with fallback to process-private locks forbidden.
- **Naming and resource reclamation**: the segment name `mindie_workload_<mgmt_pid>` is obtained by Workers from `GET_AVAILABLE_INSTANCES`. Creation cleans an orphan segment only on `EEXIST`; both Mgmt and Workers do `shm_open` + `mmap` directly from Rust, avoiding CPython `resource_tracker`'s mistaken unlink, with unlink only when the creator exits.
- **Heartbeat recovery**: Mgmt increments `heartbeat_sequence` every 1 s (independent of the seqlock); a Worker that has not seen an update for over 5 s judges the SHM stale and triggers a full `GET_AVAILABLE_INSTANCES` recovery.

**Build, packaging, and upgrade**:

- **Build priority**: `build.sh` probes or installs Cargo through `scripts/ensure_rust.sh`, preparing the dynamic library per `WORKLOAD_SHM_PREBUILT` -> existing `motor/coordinator/workload_shm_rs/lib/libmindie_workload_shm.so` -> `cargo build --release`; a missing library fails directly and refuses to produce the wheel, with a post-packaging wheel-member check.
- **Source development**: after changing `.rs`, run `SKIP_WORKLOAD_SHM_BUILD=0 bash build.sh` or `cargo build --release` inside the crate; `native.py` loads `lib/*.so` first, falling back to `target/release/*.so`, and raises `NativeWorkloadShmUnavailable` when missing. `target/`, `lib/`, and `Cargo.lock` are all ignored by `.gitignore`.
- **Companion upgrade**: Schema 7 / ABI 6 is incompatible with older versions; an upgrade must rebuild the `.so` and synchronously restart Mgmt and all Inference Workers, with no mixing of old mappings or old native libraries.

## Related File Index

| File | Description |
|------|------|
| `motor/coordinator/workload_shm_rs/Cargo.toml` | Rust crate configuration (depends on `libc`, `portable-atomic`) |
| `motor/coordinator/workload_shm_rs/src/ledger.rs` | Dual `AtomicU128` slot ledger, concurrent read order, and `slot_tag` guard |
| `motor/coordinator/workload_shm_rs/src/lib.rs` | POSIX SHM management, deferred seqlock snapshots, and C ABI exports |
| `motor/coordinator/workload_shm_rs/src/layout.rs` | Schema 7 Header/Slot offsets, alignment, and flag constants |
| `motor/coordinator/workload_shm_rs/src/error.rs` | C ABI status code definitions |
| `motor/coordinator/scheduler/runtime/workload_shm/layout.py` | Python-side Schema 7 header/slot constants and capacity helpers |
| `motor/coordinator/scheduler/runtime/workload_shm/native.py` | `ctypes` bindings and the `WorkloadShm` class |
| `motor/coordinator/scheduler/runtime/workload_shm/writer.py` | Mgmt writer, routing quadruple readdress detection, and external `native` takeover |
| `motor/coordinator/scheduler/runtime/workload_shm/reader.py` | Worker reader and heartbeat staleness detection |
| `motor/coordinator/scheduler/runtime/scheduler_client.py` | Hot-path selection, CAS allocation/reselect, Decode contention backoff, and release |
| `motor/coordinator/scheduler/allocate_arbitration.py` | Shared candidate validation and conflict reselection functions |
| `motor/coordinator/domain/scheduling.py` | `AllocationTicket`, `AllocatedWorkload`, `DecodeAllocationContention` |
| `motor/coordinator/router/strategies/unified_pd.py` | Unified PD Decode contention 1 ms single backoff reselect |
| `motor/coordinator/router/strategies/base.py` | Release and rollback paths passing through the `AllocatedWorkload` ticket |
| `motor/coordinator/router/workload.py` | `WorkloadActionHandler` passing through the original allocation ticket |
| `build.sh` / `setup.py` | Native `.so` compilation and wheel strong-validation packaging |
| `tests/coordinator/scheduler/test_workload_shm_native.py` | Rust SHM FFI, seqlock, and multiprocess CAS conservation unit tests |
| `tests/coordinator/scheduler/test_workload_shm_writer.py` | Mgmt writer, generation change, and hot takeover unit tests |
| `tests/coordinator/scheduler/test_scheduler_client.py` | Scheduler client hot-path CAS, deferred release, and Decode contention unit tests |
