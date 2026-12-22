# KV Conductor — Architecture, Implementation & Development

## Overview

KV Conductor is a standalone Rust HTTP service (axum + tokio) indexed per `(model_name, tenant_id)`.
It maintains HBM radix prefix trees and CPU/Disk continuation-edge indexes, returning raw coverage
to Coordinator. Coordinator applies tier weights, a hit-rate gate, and load-aware routing;
Conductor does not select the final endpoint or move KV data.

Replaces Mooncake conductor for MindIE Motor. Design priorities:

- **Low-latency queries**: O(path_length) radix tree traversal with `parking_lot::RwLock` read locks — multiple concurrent queries don't block each other.
- **Per-tenant isolation**: Each `(model, tenant)` pair gets its own indexer entry.
- **Multi-tier storage awareness**: NPU/CPU/Disk indexed separately; exclusive coverage returned.
  Weights are applied by Coordinator.
- **Push-based ingestion**: Events from vLLM engines via ZMQ SUB, HTTP `POST /events`, or Mooncake pool backends.

### References

- KV Event wire format & multi-tier storage model: [Mooncake RFC #1527](https://github.com/kvcache-ai/Mooncake/issues/1527)
- Radix tree design: [NVIDIA Dynamo kv-indexer](https://github.com/ai-dynamo/dynamo/tree/main/lib/router/kv-indexer)

## Architecture

```text
Coordinator Mgmt -- register/unregister --> WorkerRegistry
Inference Worker -- query -------------> Indexer (model, tenant)
Engine PUB ------ KV events -----------> HBM radix tree / offload state
Pool PUB -------- store confirmation --> CPU/Disk continuation edges
                                       (two-phase matching)
WorkerRegistry -- maintenance ---------> TTL caches / empty nodes / entries
```

Conductor SUB connects to engine/pool PUB endpoints; event data flows back toward Conductor.
Coordinator owns registration and selection, while the engine owns cached KV data.

### HTTP Endpoints

| Endpoint | Method | Purpose |
|---|---|---|
| `/register` | POST | Register a worker instance (HBM or pool) |
| `/unregister` | POST | Remove worker; cleans up radix-tree blocks |
| `/query` | POST | Query KV cache overlap scores for token sequence |
| `/query_by_hash` | POST | Query using pre-computed `LocalBlockHash` values |
| `/events` | POST | Ingest KV cache events (store/remove/clear) via HTTP |
| `/health` | GET | Liveness check, returns `"OK"` |
| `/workers` | GET | Debug: all registered workers + indexer summary |

Both `/query` and `/query_by_hash` accept **JSON (default) and MessagePack**
(`Content-Type: application/msgpack` / `application/x-msgpack`) request bodies;
the response is returned in the request's encoding. See
[MessagePack Query Codec](#messagepack-query-codec) below.

### HTTP `/events` Protocol (`KvEventBatch`)

Body fields:

- `instance_id` (required) — the worker the events originate from
- `model_name`, `tenant_id` (optional) — fall back to the registered values when omitted
- `block_size` (optional) — falls back to the registered value, then to the default `128`
- `events` — list of `KvCacheEvent`
- `shutdown` (optional bool) — shutdown flag for the instance

Each `KvCacheEvent` accepts two JSON shapes via serde aliases:

- **Nested**: `{"event_id": 1, "data": {"type": "stored", ...}, "dp_rank": 0}`
- **Flat**: `{"event_id": 1, "type": "stored", ..., "dp_rank": 0}`

---

## Module Map

Crate root: `motor/kv_conductor/` (paths below are relative to it).

| File | Role |
|---|---|
| `src/main.rs` | CLI: host/port, maintenance interval and TTLs; tracing init (UTC+8, ANSI only on a TTY), axum serve |
| `src/lib.rs` | Module declarations + re-exports |
| `src/server.rs` | HTTP routes, `AppState { registry }`, middleware, JSON/msgpack content negotiation on query endpoints |
| `src/registry.rs` | WorkerRegistry: register/unregister/query dispatch, ZMQ lifecycle, re-registration, replay gating |
| `src/indexer/` | Indexer (DashMap), IndexerEntry (hbm_tree + cpu/disk continuation index + offload cache), query, two-phase matching (`mod.rs`, `tests.rs`) |
| `src/lower_tier.rs` | `LowerTierIndexer` continuation-edge graph; breakpoint resume + unfiltered root walk |
| `src/concurrent_tree.rs` | ConcurrentRadixTree (`Arc<RwLock<Block>>`), find_matches/apply_store/remove_worker |
| `src/backend.rs` | StoreBackend enum + MatchMode, IP→DP resolution |
| `src/zmq_subscriber.rs` | ZMQ SUB socket I/O, 3-format payload dispatch, reconnect loop, replay DEALER→ROUTER |
| `src/events/mod.rs` | Event module root: re-exports, attention-group filtering docs |
| `src/events/vllm.rs` | VllmEventMap parsing + `apply_vllm_event()` + `parse_vllm_batch()` |
| `src/events/pool.rs` | PoolEvent / MemcacheEventBatch parsing + `apply_pool_event()` |
| `src/events/flex_hash.rs` | FlexHash: polymorphic u64 deserializer (int/binary/string) |
| `src/events/helpers.rs` | `resolve_medium()`, `resolve_workers()` |
| `src/events/tests.rs` | Unit tests for event parsing |
| `src/protocols.rs` | HTTP types, WorkerKey, StorageMedium, KvCacheEventData, query/response types |
| `src/hashing.rs` | `compute_block_hash_for_seq()` — XXH3 with rayon parallel |
| `src/identity.rs` | CacheIdentity encoding, legacy/v1 configuration, lossless EngineBlockHash |
| `src/events/identity_event.rs` | Strict v1 wire evidence (missing vs null, attention kind, text extra keys) |
| `src/indexer/root_identity.rs` | Root hash binding, v1 query and existing tier lifecycle integration |
| `src/error.rs` | KvConductorError (thiserror) |
| `tests/integration_test.rs` | HTTP API integration tests over an axum test server |

---

## Core Data Structures

### Hash Types

Two distinct hash types serve different purposes:

| Hash | Source | Purpose | Tree Role |
|---|---|---|---|
| `LocalBlockHash(u64)` | XXH3 of token bytes in a block | Content-addressed radix tree key | Primary — determines tree position |
| `SequenceBlockHash(u64)` | Engine-provided rolling hash (includes parent context) | Reverse lookup by engine sequence hash | Secondary — stored in `Block.block_hash` for O(1) removal |

Both modes rely on deployment and callers using the engine's `block_size`; entries do not bind a global layout or reject registration/query size conflicts. Queries use the existing hash function's block-size behavior. Event parsing still checks each event's block size against that worker's registered value.

### Root identity mode

`--identity-mode legacy` remains the default. `--identity-mode v1` enables identity isolation
without a group-number setting. A process uses one mode for its in-memory index lifetime.
Both query DTOs accept `cache_identity` with version 1 and a Base/LoRA adapter.
An omitted or null `cache_salt` selects the same unsalted identity. Successful v1 queries, including zero hits, return
`X-KV-Identity-Protocol: 1`; legacy responses do not. Coordinator ignores unconfirmed scores.
The legacy HTTP `/events` DTO lacks root evidence and is rejected in v1.

For raw per-block token hashes `Ti`, only the prefix's first edge changes:
`K0 = XXH3_64(domain || encode(adapter, salt) || u64_le(T0), seed=1337)`;
`Ki = Ti` for every subsequent block. The domain is `kv-conductor/root-identity/v1\0`.
Encoding uses Base/LoRA and null/salt byte tags and u32 little-endian UTF-8 lengths.
`schema_version` is validated, not hashed. `/query_by_hash` receives raw token hashes
and keeps its existing response multiplier of 1. The outer `(model, tenant)` entry,
HBM tree traversal, and lower-tier continuation algorithms are shared across identities.

v1 HBM events require explicit parent evidence, a supported attention kind (FullAttention,
MlaAttention or SinkFullAttention), matching block size, and aligned complete token blocks.
Identity isolation does not depend on `group_idx` or automatically select a group. Only explicit
null parent is a root; continuations require an existing parent, with no generic HBM wait queue.
Known ordinary-text LoRA/extra-key shapes establish root identity. Incomplete or non-text
evidence cannot acquire token-only cache scores. Engine hashes retain complete binary values;
internal sequence IDs compare complete values before reuse, with parent/local binding checks.
Full identity is stored only for root-key collision checks, not on every suffix block.
Value-only engine-ID parent/local bindings remain stable while existing lookup/edge/content
records reference them (including their parent IDs); this prevents ID rebinding after partial
deletion. These bindings retain no removed HBM lookup, node ownership, or cache availability.

Ascend CPU offload events without root identity reuse an already confirmed engine-hash/content
binding. They cannot create an identity from null fields. Existing offload/content/pending_pool
matching ingests each engine offload event once, using the registered engine instance and DP
as its source; confirmed Pool targets are returned by the matching operation.
The matching state and TTLs carry the transformed root local hash; Pool Stored is still required for
availability. Pool events use their existing formats; v1 must preserve complete hash equality
with the engine and refuses unsupported or out-of-scope evidence. This does not add Mooncake
object-key or sharding protocols.
The missing-group Ascend CPU format is supported only for a verified single-attention-group
layout. External engine hashes omit group IDs, so hash equality alone cannot prove which
attention group a multi-group CPU event belongs to. Mixed-attention CPU adaptation is
outside this mode's supported input contract. Across workers, the existing shared indexes
also require consistent engine hashing (including the same explicit `PYTHONHASHSEED`);
Motor inherits the process environment and does not set that value automatically.

HBM Removed/Cleared still removes lookup/worker ownership and clears children as before.
Lower tiers remove only the target worker's edges. A v1 Removed also revokes a previously
confirmed edge when a later re-offload is pending. Existing retained content may resolve a
later Disk confirmation, but retained metadata is never itself a cache hit.
For one Removed/Cleared event, all target workers are updated under the identity write lock
before identity bindings are pruned once. The next event observes the completed cleanup;
pruning is not deferred across events to the periodic maintenance pass.

### WorkerKey

```rust
pub struct WorkerKey {
    pub instance_id: String,   // e.g. "prefill-0"
    pub backend_id: String,    // may differ from instance_id for pool backends
    pub dp_rank: u32,          // data-parallel rank
    pub medium: StorageMedium, // Npu / Cpu / Disk / Unknown
}
```

`backend_id` follows RFC #1527 — it may differ from `instance_id` when blocks originate from a Mooncake daemon rather than the engine itself.

### StorageMedium (RFC #1527)

| Enum | Wire Value | Source | Typical Medium |
|---|---|---|---|
| `Npu` | `"npu"` (aliases: `"gpu"`, `"xpu"`, `"hbm"`, `"device"`) | Engine worker events | GPU/NPU HBM |
| `Cpu` | `"cpu"`, `"host"`, `"memory"` | Pool backend MEMORY replica | Host DDR |
| `Disk` | `"disk"`, `"ssd"`, `"nvme"`, `"dfs"` | Pool backend DISK replica | SSD/NVMe/DFS |
| `Unknown` | anything else (e.g. `"unknown"`) | `StorageMedium::parse()` fallback | 4th distinct variant |

---

## Multi-Medium Indexing: HBM Tree and CPU/Disk Continuation Edges

This is the core architectural decision. Different storage media use **different data structures** because their access patterns differ.

### HBM/NPU: ConcurrentRadixTree (Prefix Chain)

**Why a tree:** KV cache reuse depends on **contiguous prefix matching**. If a request shares the first 384 tokens with a cached sequence, the router should route to the worker that has those 384 blocks cached. A prefix tree enables O(L) traversal along the query sequence, discovering per-worker match depth at each level.

**Tree structure:**

``` text
root (no block_hash)
├─[LocalBlockHash(0xA)]── Block { workers: {W1, W2}, children: ... }
│  ├─[LocalBlockHash(0xB)]── Block { workers: {W1}, children: ... }
│  │  └─[LocalBlockHash(0xC)]── Block { workers: {W1} }
│  └─[LocalBlockHash(0xD)]── Block { workers: {W2} }
└─[LocalBlockHash(0xE)]── Block { workers: {W3} }
```

Each `Block` node:

- `children: FxHashMap<LocalBlockHash, SharedBlock>` — keyed by token-content hash
- `workers: Arc<FxHashSet<WorkerKey>>` — which workers have this block cached (Arc enables CoW for fast clone on query path)
- `block_hash: Option<SequenceBlockHash>` — for reverse lookup

**Concurrency:**

- `find_matches()`: read locks only — multiple concurrent queries proceed simultaneously
- `apply_store()`/`apply_remove()`: hand-over-hand write locks (parent → child → release parent), plus external lookup table write lock
- Worker set uses `Arc::make_mut` — mutations clone-on-write, queries only bump refcounts

**Memory reclamation:** HBM removal/clear performs precise deletion. Background maintenance
(default every 30 seconds) calls `sweep_stale_nodes()` to reclaim empty nodes, including when
ingestion has stopped. It also sweeps matching-cache TTLs and unreferenced empty indexer entries.

### CPU/Disk: LowerTierIndexer (Continuation Edges)

Pool blocks are stored as `(parent_seq, tokens_hash) → child` edges, not a
flat `tokens_hash → workers` map. Query walks those edges so a hit is a
contiguous prefix, matching vLLM NPU → CPU → Disk lookup.

```rust
cpu_tiers:  Arc<LowerTierIndexer>
disk_tiers: Arc<LowerTierIndexer>
```

- **Root walk:** every worker that owns the first edge `(None, H0)` is walked
  from the start (longer replicas are not hidden by a shorter upstream hit).
- **Breakpoint resume:** HBM (then CPU) `TierBreakpoint`s continue into the
  next tier **only** when `WorkerKey.(instance_id, dp_rank)` matches. Do not
  compare full `WorkerKey` — HBM vs CPU/Disk differ in `medium`/`backend_id`.
  IpOnly fans the same CPU/Disk edges onto every DP on the node; without this
  filter another DP would resume at a foreign `npu_end` and exclusive
  `cpu_blocks = cpu_end - 0` would swallow that NPU prefix.

### Scoring Model

Per DP, when `include_global=false` (default), Conductor exclusive-partitions
strict local contiguous absolute coverage ends (NPU > CPU > Disk):

``` text
npu_blocks  = npu_end
cpu_blocks  = max(0, cpu_end - npu_end)
disk_blocks = max(0, disk_end - max(npu_end, cpu_end))
matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) × block_size   # == max(npu_end, cpu_end, disk_end) × block_size when include_global=false
longest_matched = max(matched_tokens over DP ranks)
```

When `include_global=true`, `annotate_global_coverage` / `GlobalWalker` runs a second
ownership-agnostic pass recording RLE half-open owner intervals `(u32, u32)` per
`(instance_id, dp_rank)` (skipping zero-local-hit emission):

``` text
cpu_global_hit  = max(0, cpu_pool_end  - npu_end)
disk_global_hit = max(0, disk_pool_end - max(npu_end, cpu_pool_end))
# instance-level fields are pool-root hits (fallback for DPs absent from sparse DP map).
```

Under `include_global=true`, `cpu_blocks` counts locally-owned blocks in `[npu_end, cpu_pool_end)`
and `disk_blocks` counts local contiguous Disk blocks below `disk_base = max(npu_end, cpu_pool_end)`
(excluding NPU/local CPU) plus locally-owned Disk blocks in `[disk_base, disk_pool_end)`. Strict
local contiguous ends stay in `cpu_end`/`disk_end`, and per-DP global continuation still seeds
only from that DP's own HBM breakpoint.

Coordinator `kv_cache_affinity` applies tier weights (`w_npu=1.0`, `w_cpu=1.0`, `w_disk=0.0`,
`w_cpu_remote=0.0`, `w_disk_remote=0.0`) and caps `affinity_matched` to `isl`. When a tier's
remote weight is `<= 0`, Coordinator clamps `eff_cpu`/`eff_disk` back to strict contiguous
coverage (`min(cpu_blocks, max(0, cpu_end - npu_end))` / `min(disk_blocks, max(0, disk_end - max(npu_end, cpu_end)))`) so scattered
blocks never leak into scoring, `any_instance`, or SGLang DP pinning. Remote blocks are derived
with disjoint bounds (`local_end`, `cg_end`, `local_disk_below_cg`) so neither scattered local
blocks nor local Disk below `cg_end` are double-counted. In the `scheduled` log
(`_tier_hit_tokens`), non-zero `cpu_blocks`/`disk_blocks` anchor on upstream coverage end while
preserving `cpu_end`/`disk_end` when exclusive counts are 0, and expand to `*_global_hit` when
the corresponding remote weight is enabled.

`/query` and `/query_by_hash` accept `include_global` (default `false`). The
pool-global Phase 4 walk is opt-in; when `false` the global fields are zero. The
Coordinator sends `include_global` from `kv_conductor_config.global_hit`
(default `false`; enable it together with a positive remote weight).
Per-phase timings live in `QueryObservation::{hbm_secs, cpu_local_secs,
disk_local_secs, global_secs}` and render in the `query profile` log and the
`kv_conductor_query_stage_duration_seconds` labels. Local root walks use an
active-owner intersection; global walks resume from the local coverage end and
memoize `(start_pos, last_hash)` tails.
`hit_rate_threshold=0` disables only the hit-rate gate. A positive threshold requires the best
weighted `affinity_matched / isl` to be strictly greater; equality falls back, and threshold `1`
always declines affinity. The gate precedes load-gated filtering. Sparse query results are
zero-filled across candidates when at least one current instance is reported. With remote
weights enabled, an absent candidate instance inherits the tenant's largest instance-root
global hit instead; a tenant-root hit also keeps affinity usable when no current candidate
instance is reported. Otherwise no current instance data yields load-balance fallback. See
[Coordinator scheduling](coordinator.md) for CAS re-pick and ledger semantics.

---

## Two Event Sources: vLLM vs Pool — Complete Logic

### vLLM Engine Events (Native msgspec Format)

**Source:** vLLM/SGLang inference engine processes.
**Transport:** ZMQ PUB or HTTP `POST /events`.
**Format:** the batch uses msgspec `array_like=True`; nested events use `tag=True` maps with a `type` field and `omit_defaults=True`. Batch array encoding does not propagate to events. Legacy tagged array events remain supported.

ZMQ subscribers carry an explicit `EventSource`: NPU/HBM registrations use
`Engine` and parse vLLM batches; CPU/Disk registrations use `Pool` and parse
Mooncake/Memcache/YuanRong pool batches. The source is selected from the
registered medium and is included in the subscriber startup log.

**Key difference from pool events:** vLLM events carry `token_ids` — the actual token values. This allows the conductor to **recompute** `LocalBlockHash` via XXH3, enabling proper radix tree insertion.

**Parsed event structure (`VllmEventMap`):**

``` json
{"type": "BlockStored", "block_hashes": [100], "parent_block_hash": null, "token_ids": [1, 2], "block_size": 2, "medium": "GPU"}
```

Map fields are decoded by name with typed serde parsing and `FlexHash` hash decoding.
Optional fields may be omitted or null; unknown fields (including `extra_keys`) are ignored.
`type` is required. `BlockRemoved` and `AllBlocksCleared` use the same map decoder.
Legacy arrays use `rmpv::Value` + tag-based dispatch + type-pattern parsing.

**Legacy attention-kind filtering:** A deny-list excludes SlidingWindow, SlidingWindowMla, Mamba,
ChunkedLocalAttention, EncoderOnlyAttention and CrossAttention (case/underscore insensitive).
FullAttention, MlaAttention, SinkFullAttention, absent and unknown kinds are retained.
`BlockStored` with a nonzero event block size different from the registered size is dropped as
`block_size_mismatch`. Register the main-attention event grain, which may differ from engine page size.

**`apply_vllm_event()` logic:**

1. Parse the tagged map or legacy array into `VllmEvent` enum (`BlockStored` / `BlockRemoved` / `AllBlocksCleared`)
2. Filter: skip excluded attention kinds (v1 uses the strict supported-kind check described above)
3. Determine `StorageMedium` from `medium` field (default `Npu`)
4. **HBM (Npu) events:**
   - Compute `tokens_hash` from `token_ids` via `compute_block_hash_for_seq(block_size)`
   - Insert into `hbm_tree` via `apply_store(worker, lookup, store_data)`
   - Update reverse lookup: `seq_hash → tree_node`
5. **Non-HBM (CPU/Disk) events:**
   - Compute `tokens_hash` and cache `(block_hash, tokens_hash)` in `offload_pool_state.offload`
   - Check `pending_pool` for matching pool events → if found, insert into lower-tier index under pool worker key
   - If not found, keep in `offload` waiting for pool confirmation

### Pool Backend Events (Mooncake/Memcache/YuanRong)

**Source:** Pool daemon (Mooncake Master, Memcache, or YuanRong).
**Transport:** ZMQ PUB only.
**Format:** msgpack map with `seq_hashes`/`block_hashes`.

**Key difference from vLLM events:** Pool events do **NOT** carry `token_ids`. They only have `seq_hashes`/`block_hashes`. The conductor cannot recompute `tokens_hash` — it must match against previously-cached offload events.

**Parsed event structure (`PoolEvent`):**

```rust
struct PoolEvent {
    event_id: u64,
    event_type: Option<String>,  // "stored" / "removed" / "cleared"
    backend_id: Option<String>,   // node IP for Mooncake/Memcache
    medium: Option<String>,       // "cpu" / "disk"
    seq_hashes: Option<Vec<FlexHash>>,
    block_hashes: Option<Vec<FlexHash>>,
    // ...
}
```

**`apply_pool_event()` logic:**

1. Parse event_type → stored / removed / cleared
2. Collect and deduplicate `seq_hashes` from both `seq_hashes` and `block_hashes` fields
3. Resolve target workers via `MatchMode`:
   - **IpOnly** (Mooncake/Memcache/YuanRong CPU-Disk): lookup all DPs on the node IP → fan out to all
   - **None** (YuanRong NPU): use subscriber's fixed `backend_id` (port = DP)
4. For each `(worker, seq_hash)`:
   - Check `offload_pool_state.offload` for `block_hash → tokens_hash`
   - If found → insert into LowerTierIndexer (CPU or Disk) under pool worker key
   - If not found → queue in `offload_pool_state.pending_pool` waiting for offload event

### Bidirectional Two-Phase Matching

Because pool and engine offload events arrive from **different ZMQ subscribers** and either may arrive first, the conductor uses a bidirectional cache:

``` text
         offload arrives FIRST                    pool event arrives FIRST
        ┌──────────────────────┐                ┌─────────────────────────┐
        │ ingest_offload_blocks│                │  ingest_pool_blocks     │
        │   → cache in offload │                │    → queue in           │
        │     (wait for pool)  │                │      pending_pool       │
        └──────────┬───────────┘                │      (wait for offload) │
                   │                             └───────────┬─────────────┘
                   ▼                                         ▼
        ┌──────────────────────┐                ┌─────────────────────────┐
        │ pool event arrives   │                │  offload event arrives  │
        │ → ingest_pool_blocks │                │  → ingest_offload_blocks│
        │   match in offload   │                │    match in pending_pool│
        └──────────┬───────────┘                └───────────┬─────────────┘
                   │                                         │
                   └──────────────┬──────────────────────────┘
                                  ▼
                   ┌──────────────────────────┐
                   │  Insert into radix tree  │
                   │  / CPU-Disk LowerTier    │
                   │  under pool worker key   │
                   └──────────────────────────┘

  Once confirmed, the edge enters the lower-tier index; content is temporarily retained
  for a later medium. A block_hash cannot be in both offload and content.
```

**OffloadPoolState structure:**

```rust
pub struct OffloadPoolState {
    /// Unconfirmed offloads: content + insertion timestamp (TTL 600s).
    pub offload: FxHashMap<u64, OffloadCacheEntry>,
    /// Confirmed CPU→Disk mapping (TTL 300s), survives tier removal.
    pub content: FxHashMap<u64, ContentEntry>,
    /// block_hash → workers (pool waiting for offload)
    pub pending_pool: FxHashMap<u64, FxHashSet<PendingPoolEvent>>,
}
```

**Stale entry cleanup:** Background maintenance calls `sweep_stale_caches()`; defaults are
pending 60s, content 300s, offload 600s, maintenance interval 30s. CLI overrides are
`--pending-ttl-secs`, `--content-ttl-secs`, `--offload-ttl-secs`, `--maintenance-interval-secs`.
Entries may remain for their TTL plus a maintenance period; matching/removal can clear them earlier.
These TTLs apply to temporary matching caches, not engine KV eviction or a fixed memory capacity.

---

## Storage Backend Factory

Three pool backends supported, each with different event broadcast semantics:

| Backend | Pool Model | Registration | MatchMode | HBM IP Index |
|---|---|---|---|---|
| Mooncake | Centralized master, one ZMQ PUB | `endpoint` (pool) + `medium_endpoints` (HBM) | `IpOnly` — `backend_id`=IP → all DPs on node | Yes |
| Memcache | Centralized master, one ZMQ PUB | Same as Mooncake | `IpOnly` — same as Mooncake | Yes |
| YuanRong | Per-node CPU/Disk PUB + per-DP NPU | `medium_endpoints` NPU per DP; CPU/Disk once per node | NPU `None`; CPU/Disk `IpOnly` | Yes |

### Mooncake/Memcache (`IpOnly`)

Pool events from the central master carry `backend_id` (node IP). The conductor resolves this IP against `hbm_ip_index` — a deduplicated map of `node_ip → [(instance_id, dp_rank)]` built during P/D/U HBM registration (`update_hbm_ip_index_entries()` deduplicates `(instance_id, dp_rank)` and purges stale IPs on re-registration or HTTP-only switch). The event hash is recorded for **every** HBM-registered DP on that node. KV events do not carry an exact `dp_rank` — this avoids per-DP event routing overhead.

### YuanRong (NPU `None`, CPU/Disk `IpOnly`)

NPU events still arrive on a per-DP ZMQ PUB port; the subscriber is tied to that
`dp_rank` (`MatchMode::None`). CPU and Disk are published once per node across P/D/U nodes. A
cpu/disk-only `/register` (no NPU keys) is treated as a node-level pool
subscriber (`MatchMode::IpOnly`): the node's HBM-registered DPs are looked up
in `hbm_ip_index` and the event is recorded for every DP on that IP. Deduplication:
when `cpu` and `disk` point to the same port, only one ZMQ SUB connection is created.

---

## ZMQ Event Ingestion (3-Format Dispatch)

Events arrive via ZMQ PUB as 3-part messages: `[topic] [seq: u64 BE] [msgpack payload]`.

`process_payload()` dispatches by registration `EventSource` and payload shape:

| Source / shape | Format | Parser |
|---|---|---|
| Engine | `[ts, events, dp_rank]` or `[ts, dp_rank, events]` | `parse_vllm_batch()`; tagged map events and legacy arrays |
| Pool + map | `{"events": [PoolEvent, ...]}` | `MemcacheEventBatch` |
| Pool + array | `(timestamp_ms, [PoolEvent, ...], dp_rank)` | Pool batch decoder |

Live pool messages are not offered to the vLLM decoder. Pool replay shares this dispatcher;
engine replay retains its vLLM-first, legacy-pool fallback for compatibility.

The former vLLM bare / Pool legacy array (`ZmqEventMap`) / Pool bare formats have been removed — the `ZmqEventMap` type no longer exists.

**Subscriber threading, Context pool, & Reconnection:** Each `ZmqSubscriber` runs on a dedicated OS thread (`zmq-sub-<dp>`, 1 MiB stack, RAII `StoppedGuard`), drawing from 8 shared `zmq::Context` instances (with a separate `shared_zmq_context_for_replay()` counter), setting `ZMQ_LINGER=0`, `ZMQ_RECONNECT_IVL_MAX=5000`, `rcvtimeo=100ms`, and cancellable 100ms backoff slices (100ms → 30s). See `bug-fix-history/kv_conductor/zmq-subscriber-scaling-and-linger.md`.

**Eviction & re-offload pending-state isolation:** Re-offloading an already-confirmed hash refreshes `state.content` in-place (preserving `offload ∩ content = ∅` and CPU→Disk migration). `StorageMedium::Npu | StorageMedium::Unknown` evictions never touch `offload_pool_state`; CPU/Disk evictions removing `state.offload` still emit tree removals to prevent multi-DP ghosts after TTL expiry. See `bug-fix-history/kv_conductor/evict-pending-blocks-ghost.md`.

**FlexHash:** Polymorphic u64 deserializer for vLLM's `ExternalBlockHash = bytes | int`:

- msgpack uint → `u64`
- msgpack binary ≤8 bytes → `u64` (big-endian); **>8 bytes (vLLM default 32-byte sha256) → trailing 8 bytes = low 64 bits**, matching vLLM int mode (`& (1 << 64) - 1`) and memcache `BlockHashHexToU64` — this is what makes engine offload events (sha256 bytes) match pool confirmations (u64)
- msgpack string (hex `0xABCD` or decimal) → parsed `u64`

Both `FlexHash` and the field-by-field binary parser in `events/vllm.rs` accept long binary
hashes by taking the trailing eight bytes; do not document the typed path as rejecting them.

### Replay on Registration

Coordinator resolves the configured replay endpoint pattern using IP and DP rank. An endpoint-level
`kv_replay_port` (standalone CLI `--kv-replay-port`, one base per Prefill group or per Prefill+Decode group) overrides the replay
port independently of `kv_events_port`; expanded single-HTTP DPs use the same rank offset as live
events. Without an override, replay retains the configured base + rank. An empty replay pattern
disables replay even when a port override is supplied.

When a `/register` payload includes a `replay_endpoint` URL not already registered on that instance, the conductor starts a **ZMQ DEALER → ROUTER replay** session with the engine:

1. DEALER sends `[b"", start_seq: u64 BE]` (start_seq = 0) with `ZMQ_LINGER=0`, `rcvtimeo=2000ms`, `sndtimeo=2000ms`
2. ROUTER replies `[b"", seq: u64 BE, msgpack_payload]` per buffered batch
3. End-of-stream: `seq == u64::MAX` (0xFFFFFFFFFFFFFFFF)

Replay runs in `tokio::task::spawn_blocking` via `replay_events_for_worker()` gated by `WorkerRegistry::replay_semaphore` (`MAX_CONCURRENT_REPLAYS = 32`); after acquiring a permit, it re-verifies `(model_name, tenant_id, store_backend)` and the DP's monotonic `EndpointInfo::generation` (`#[serde(skip)]`) to skip stale or superseded tasks. Registration evaluates `!replay_ep_already_registered` under `instances.write()`, so distinct per-DP replay ports and in-place replay-URL switches replay once while unchanged re-registrations and shared-URL DPs deduplicate. Replay passes the worker's registered `default_media` and `dp_rank` fallback (`parse_vllm_batch_with_default_dp()`), so `AllBlocksCleared` and omitted `medium`/`dp_rank` frames apply to the right worker instead of dropping or defaulting to DP 0. Routing identity, `MatchMode`, and `hbm_ip_index` are resolved once for live ingestion and replay; pool replay uses the pool wire dispatcher directly. Replay runs asynchronously with no query readiness gate.

### Re-registration & Unregistration

Per-`(instance_id, dp_rank)` register/unregister calls serialize on a 256-stripe async lock (`dp_op_locks`), extract and cancel old subscribers via `take_and_cancel_subscribers()`, await `shutdown()` outside global locks, and update `hbm_ip_index` atomically on commit after subscriber spawn succeeds (purging stale IPs on IP change or HTTP-only switch). Re-registering with a changed backend drops old tree data (`remove_worker_all_media`); same-backend re-registration preserves tree data and updates endpoints.

Coordinator registers P/D/U uniformly (`_KVA_ROLES = {ROLE_P, ROLE_D, ROLE_U}`, Decode named `{engine}-decode-{id}`), guards co-located legacy Decode against Prefill ZMQ port collisions, protects shared caches with `_state_lock` (`RLock`), and falls back empty `model_path` to the first KVA instance's `model_name`. Periodic reconciliation (`re_register_interval_sec`, default `0`) probes `get_registered_services(raise_on_error=True)` and resyncs missing P/D/U DPs, YuanRong node pools, and centralized Mooncake/Memcache pools (`(<backend>-pool, 0)`). `InstanceManager._apply_set_diff()` also unregisters removed instances on `SET` snapshots. Node pools are keyed by `(IP, model)` and unregistered after their last DP leaves.

---

## Query Flow (Step by Step)

``` text
POST /query {model, block_size, token_ids, tenant_id}
  │
  ▼
WorkerRegistry.query()
  │
  ▼
Indexer.query(model, tenant, token_ids, block_size)
  │
  ├─ compute_block_hash_for_seq(token_ids, block_size)
  │   → [LocalBlockHash(0xA), LocalBlockHash(0xB), ...]
  │   (XXH3, seed 1337; rayon parallel for >2048 hashes)
  │
  ├─ hbm_tree.find_matches_detailed(hashes)
  │   Traverse root → children[0xA] → children[0xB] → ...
  │   At each level: intersect active worker set with child's workers.
  │   Workers that drop out get their match depth recorded.
  │   → {WorkerKey(w1): depth=3, WorkerKey(w2): depth=1}
  │   Collect TierBreakpoint {instance_id, dp_rank, end_pos, last_seq}
  │
  ├─ CPU lower_tier_lookup(hbm_breaks)
  │   Root walk for every owner of edge (None, H0).
  │   Breakpoint resume only when (instance_id, dp_rank) matches.
  │
  ├─ Disk lower_tier_lookup(merge(hbm_breaks, cpu_breaks) per DP)
  │   Same root + filtered resume as CPU.
  │
  ├─ Pool-global view (annotate_global_coverage / GlobalWalker, only when include_global=true)
  │   GlobalWalker ignores owner filtering; edge existence = any holder.
  │   Records RLE half-open owner intervals (u32, u32) per (instance_id, dp_rank).
  │   CPU seeds:  root, local CPU end, HBM breakpoint (farthest wins).
  │   Disk seeds: root, local Disk end, HBM breakpoint, global CPU end.
  │   Tails are memoized by (start_pos, last_hash); one read guard per phase.
  │   → per-DP cpu_global_hit / disk_global_hit + instance root hits
  │   → per-DP local-in-global cpu_blocks / disk_blocks (without zero-local-hit emission)
  │
  └─ Score aggregation (build_response):
      per-DP exclusive *_blocks (strict local contiguous when include_global=false;
      locally-owned blocks within valid global prefix when include_global=true)
      matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) × block_size
      (no server-side weighting — Coordinator applies kv_affinity)
      Group by: tenant → instance → DP
```

**Response shape:**

```json
{
  "default": {
    "prefill-0": {
      "longest_matched": 384,
      "cpu_global_hit": 4,
      "disk_global_hit": 0,
      "DP": {"0": {
        "matched_tokens": 384,
        "npu_blocks": 3,
        "cpu_blocks": 0,
        "disk_blocks": 0,
        "npu_end": 3,
        "cpu_end": 3,
        "disk_end": 0,
        "cpu_global_hit": 4,
        "disk_global_hit": 0
      }}
    }
  }
}
```

Example assumes exclusive `npu_blocks=3`, `block_size=128` → coverage `matched_tokens=384`.
Coordinator affinity re-weights `*_blocks` via `scheduler_config.kv_affinity`;
`cpu_global_hit` / `disk_global_hit` are re-weighted by `w_cpu_remote` /
`w_disk_remote` after the remote portion is derived. Each `DpBlocks` object
carries `matched_tokens` (local cached prefix in tokens), local exclusive
`npu_blocks` / `cpu_blocks` / `disk_blocks`, absolute local ends, and the
pool-global exclusive hits. Instance-level global hits are the root-only
fallback for DP ranks missing from the sparse map.

---

## MessagePack Query Codec

`/query` and `/query_by_hash` negotiate the wire encoding via the request
`Content-Type` header:

- `application/msgpack` / `application/x-msgpack` → MessagePack
  (request decoded with `rmp_serde` straight into `QueryRequest` /
  `QueryByHashRequest`; response + error/empty bodies hand-encoded with
  `rmp::encode`)
- anything else (default) → JSON (historical behavior, unchanged)

**Why hand-encode the response?** `QueryResponse` uses `#[serde(flatten)]`
(`tenants` spread into the top-level map), which MessagePack serializers do
not support — the hand-written encoder guarantees the msgpack wire shape is
byte-for-byte equivalent to the JSON shape. This equivalence is guarded by
unit tests (`rmpv` → `serde_json` conversion comparison) and integration
tests (msgpack request vs JSON request on the same seeded indexer).

Key functions in `src/protocols.rs`:

- `is_msgpack_content_type(&HeaderMap) -> bool` — Content-Type sniffing
  (case-insensitive, strips `; charset=...` parameters)
- `encode_query_response_msgpack(&QueryResponse, &mut Vec<u8>)` — nested-map
  encoder mirroring the JSON shape
- `encode_error_msgpack(&str, &mut Vec<u8>)` / `encode_empty_tenant_msgpack`
  / `encode_status_ok_msgpack` — small single-map helpers

`QueryRequest` / `QueryByHashRequest` gained `Serialize` (they were
`Deserialize`-only) so `rmp_serde::to_vec` works.

---

## Motor Integration

KV Conductor is a drop-in replacement for Mooncake conductor. The Python client:

- `ConductorApiClient` in `motor/coordinator/api_client/conductor_api_client.py`
- Operations: `register_kv_instance()`, `unregister_kv_instance()`, `query_conductor()`

Deployer integration:

- K8s template: `examples/deployer/yaml_template/kv_conductor_template.yaml`
- Generator: `examples/deployer/lib/generator/kv_conductor.py`
- Startup script: `examples/deployer/startup/roles/kv_conductor.sh`

---

## Testing

Run the full test suite from the crate root (`motor/kv_conductor/`):

```bash
cd motor/kv_conductor
cargo test          # Unit and integration tests
cargo clippy -- -D warnings   # enforced by pre-commit
cargo fmt --all               # enforced by pre-commit
```

### Unit Tests (`src/**/tests.rs`)

Inline test modules co-located with their code:

- `src/events/tests.rs` — event parsing (vLLM + pool formats, FlexHash, apply logic)
- `src/concurrent_tree.rs` — radix tree find_matches/apply_store/remove_worker
- `src/backend.rs` — StoreBackend/MatchMode resolution

### Integration Tests (`tests/integration_test.rs`)

HTTP API tests over a real axum server on a random local port (`start_test_server()` helper binds `127.0.0.1:0`), exercising `/register`, `/unregister`, `/query`, `/query_by_hash` (msgpack), `/events`, `/health`, `/workers`. Note: `test_query_after_kv_events`'s event injection is a silent 422 in the original test (`_resp` is not asserted) — `register_and_seed()` in the msgpack tests fixes this by carrying `instance_id`; treat that helper as the canonical injection pattern. The msgpack tests assert Content-Type negotiation (`application/msgpack` request → msgpack response, errors included) and structural equality between msgpack and JSON query responses.

### Log Output Test (`tests/log_output_test.rs`)

Spawns the real binary (`CARGO_BIN_EXE_kv-conductor`) with piped stdout, reads the
startup line and asserts it is valid UTF-8 with no `ESC` bytes. This is the
regression guard for the logging rule below — it fails as soon as ANSI colors
are re-enabled for non-terminal stdout.

### Performance Profiling

Three phases in the query hot path:

| Phase | Keyword | Optimization |
|---|---|---|
| XXH3 hashing | `hash_computed` | rayon parallel for >2048 hashes (PAR_THRESHOLD) |
| Tree traversal | `find_matches` | Read-only locks, multiple concurrent readers |
| Total | `query profile` | `total_us = hash_us + find_matches + serialize` |

---

## Development Guide

### Logging Rules (stdout must stay plain UTF-8)

Conductor stdout is collected verbatim by `show_log.sh` / `log_monitor.py`
(`kubectl logs -f`), so **every byte written to stdout/stderr must be readable
UTF-8 text**. Non-text bytes make the collected log file look non-UTF-8 /
unreadable and break downstream log analysis.

- **ANSI colors only on an interactive terminal.** `src/main.rs` initializes
  tracing with
  `log_ansi_enabled(stdout().is_terminal(), NO_COLOR set)` →
  `.with_ansi(...)`. Never hard-code `.with_ansi(true)`: tracing-subscriber's
  default is `true` even when stdout is a pipe/file, which is exactly how
  `\x1b[2m` / `\x1b[32m` escape bytes end up in collected logs. If a future
  change redirects tracing to another writer, the TTY check must follow that
  writer.
- **Every new log record must be UTF-8.** `tracing` only accepts `&str`, so
  render binary inputs (ZMQ msgpack payloads, block hashes, identities) as hex
  (`{:02x}`), numeric debug (`{:?}` on integers), or
  `String::from_utf8_lossy`. Never write raw bytes to stdout/stderr and never
  use `String::from_utf8_unchecked`.
- **New sinks/appenders must write UTF-8** (no locale-dependent encoding) and
  keep `with_ansi(false)` whenever the sink is a container/fleet collector.
- **Regression guards** (keep passing, extend when adding sinks):
  - `tests/log_output_test.rs::stdout_is_plain_utf8_when_not_a_terminal` —
    spawns the binary with piped stdout and fails on any `ESC` byte.
  - `src/main.rs::tests::log_ansi_only_on_interactive_terminal_without_no_color`
    — truth table for the TTY / `NO_COLOR` decision.

### Adding a New Storage Backend

1. Add variant to `StoreBackend` enum in `backend.rs`
2. Implement `index_hbm_ip()`, `is_pool_auto_attach()`, `match_mode()`
3. If needed, add new `MatchMode` variant (e.g., `IpAndDpRank`)
4. Add backend-specific registration logic in `registry.rs`
5. Add tests in `backend.rs` tests module

### Adding a New Event Field

1. Add field to Python struct in `vllm/distributed/kv_events.py` (engine side)
2. Add field to `VllmEventMap` struct in `events/vllm.rs`
3. Update `parse_block_stored_values()` / `parse_block_removed_values()` position logic
4. If field affects event logic, update `apply_vllm_event()` / `apply_pool_event()`
5. Add parsing tests in `events/tests.rs`

### Adding a New Event Source Format (beyond the 2 existing)

1. Add parsing function in `zmq_subscriber.rs` (`process_payload()` dispatch)
2. Add normalization logic in `events/mod.rs` or a new sub-module
3. Wire into `IndexerEntry` application methods

### Common Debugging Workflows

**Msgpack parse errors:**

```bash
RUST_LOG=trace cargo run
# Check trace log b0/b1 hex tags: 93=fixarray(3), 9a=fixarray(10), cb=float64
# Decode hex preview against expected field order
```

**ZMQ connection issues:**

```bash
RUST_LOG=debug cargo run
# Watch for: "ZMQ subscriber starting", "received message", reconnect backoff
```

**Query correctness:**

```bash
# Register a worker, inject known tokens, query
curl -X POST localhost:13333/query -d '{"model":"test","block_size":128,"token_ids":[1,2,3],"tenant_id":"default"}'
```

### Build & Test

```bash
cd motor/kv_conductor
cargo build --release
cargo test --lib            # Unit tests
cargo test                  # All tests including integration
cargo run                   # HTTP + ZMQ SUB
```
