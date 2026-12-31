# KV Conductor Design Document

## Architecture Overview

```text
Coordinator Mgmt ---- register/unregister ----> Worker Registry
Inference Worker ---- query ------------------> Indexer (model, tenant)
                                                   |
Engine PUB ---------- KV events --------------> HBM Radix Tree
                          |                         |
                          +-- offload tokens --> Two-phase match cache
                                                   |
Pool PUB ------------ store confirmation ----> CPU/Disk Continuation Edges

Conductor SUB actively connects to the engine / pool PUB ports, and event data flows into the Conductor.
```

Registration is initiated by the Coordinator management plane, while queries and final selection are executed by Inference Workers. KV data stays in the engine or storage backends; the Conductor holds only the index.

Module responsibilities:

| Module | File | Responsibility |
|------|------|------|
| HTTP Server | `server.rs` | Axum routing, CORS, TraceLayer |
| Worker Registry | `registry.rs` | Register/unregister, event/query routing, ZMQ subscription management |
| Indexer | `indexer/mod.rs` | Per-(model, tenant) index lifecycle, two-phase caching, three-tier matching aggregation and maintenance |
| HBM Tree | `concurrent_tree.rs` | Concurrent Radix Tree, prefix chain matching |
| CPU/Disk Index | `lower_tier.rs` | Continuation-edge graph, breakpoint resume + root walk |
| Hashing | `hashing.rs` | XXH3 token -> LocalBlockHash |
| Backend | `backend.rs` | Multi-backend adaptation (Mooncake/Memcache/YuanRong) |
| ZMQ | `zmq_subscriber.rs` | ZMQ SUB event ingestion |
| Events | `events/` | vLLM/Pool event parsing and normalization |
| Protocols | `protocols.rs` | API type definitions, wire format |
| Error | `error.rs` | The `KvConductorError` error type |

**Identity model**: each cache holder is a `WorkerKey` quadruple `(instance_id, backend_id, dp_rank, medium)`. The HBM / CPU / Disk blocks of the same instance and DP are three distinct WorkerKeys, and queries aggregate cross-medium hits by `(instance_id, dp_rank)`. `backend_id` is the block's source backend (the engine instance or pool daemon), used for event routing.

**Matching semantics**: the query first collects each medium's absolute coverage endpoint per DP, then exclusively splits into `npu_blocks` / `cpu_blocks` / `disk_blocks` by priority NPU > CPU > Disk (same-prefix replicas attributed only to the highest-priority medium). `matched_tokens = (npu + cpu + disk) x block_size` (unweighted true coverage); the same query also computes the following.

**Pooled global view**: ignoring block ownership, it walks on the entire shared pool's edge graph, producing instance-level root hits `cpu_global_hit` / `disk_global_hit` and per-DP global hits; local fields mean "pooled replicas on this node" and global fields mean "reachable across the entire shared pool". Affinity scoring is done by the Coordinator scheduler (`kv_cache_affinity`) after weighting `*_blocks` with the configuration `scheduler_config.kv_affinity.w_npu/w_cpu/w_disk` (default `1.0/1.0/0.0`); global hits score 0 by default, explicitly enabled by `w_cpu_remote` / `w_disk_remote` (default `0.0`).

## Multi-Level Storage Medium Design

### Three-Tier Model

```text
   +-----------------------------------------------------+
   |                     KV Conductor                    │
   │                                                     │
   │  +----------+   +--------------+   +--------------+ │
   │  │   HBM    │   │     CPU      │   │     DISK     │ │
   │  │  (NPU)   │   │  (Host DDR)  │   │  (SSD/NVMe)  │ │
   │  │          │   │              │   │              │ │
   │  │  Radix   │   │ Continuation │   │ Continuation │ │
   │  │   Tree   │   │    Edges     │   │    Edges     │ │
   │  │          │   │              │   │              │ │
   │  +----+-----+   +------+-------+   +------+-------+ │
   │       │                │                  │         │
   │       +----------------+------------------+         │
   │                        v                            │
   │             +---------------------+                 │
   │             │    Query Response   │                 │
   │             │ npu/cpu/disk_blocks │                 │
   │             │   + matched_tokens  │                 │
   │             +---------------------+                 │
   +-----------------------------------------------------+
```

- After an upper-tier hit, the lower tier **resumes from the upper tier's breakpoint**; at the same time, for workers owning the first edge, an **unconditional root walk** runs, in parallel with the continuation chain, keeping the farthest absolute endpoint (reporting longer replicas faithfully).
- HBM is a prefix tree (walked from root); CPU/Disk are continuation-edge graphs (breakpoint resume + root walk).
- Cross-medium hits of the same `(instance_id, dp_rank)` are aggregated into a single DP entry in the response.

### HBM Index: ConcurrentRadixTree

HBM uses a prefix-chain Radix Tree, with each node keyed by `LocalBlockHash` (the XXH3 token-content hash):

```text
  root
   |
   +-[H0]-- Block { workers: {W1, W2}, block_hash: seq100 }
   |    |
   |    +-[H1]-- Block { workers: {W1, W2}, block_hash: seq200 }
   |    |    |
   |    |    +-[H2]-- Block { workers: {W1}, block_hash: seq300 }
   |    |
   |    +-[H3]-- Block { workers: {W2}, block_hash: seq400 }
   |
   +-[H4]-- Block { workers: {W3} }
```

**Why a RadixTree?**

- `LocalBlockHash` is an independent XXH3 content hash carrying no prefix information.
- The hash value alone cannot determine "is block 3 immediately after block 2".
- The Radix Tree explicitly encodes the prefix chain through its `parent -> child` structure.
- At query time, traversal from root stops at the first missing node, naturally guaranteeing the longest contiguous prefix.

**Concurrency model**:

- Query path (`find_matches_detailed`): read lock only; multiple queries do not block each other.
- Mutation path (`apply_store`/`apply_remove`): hand-over-hand write locks, parent first then child.
- Per-Worker reverse lookup table (`WorkerLookup`): `SequenceBlockHash -> tree node`, O(1) location.
- Traversal optimization: once the active Worker set shrinks to 1, switch to single-Worker membership checks, avoiding set-difference overhead.

**Weak consistency semantics**: the RadixTree is not an MVCC structure. `workers` uses `Arc<FxHashSet>` copy-on-write — the query hot path only bumps the reference count, and the mutation path uses `Arc::make_mut`. When a Worker is removed (`remove_worker`), if all the node's Workers have left, its `children` map is cleared to reclaim memory; old sets with existing `Arc` references are unaffected, and concurrently traversing queries can safely complete.

**Maintenance**: HBM `Removed` / `Cleared` only do exact index deletions, without scanning the whole tree on the event hot path. The background maintenance periodically calls `sweep_stale_nodes()`, uniformly reclaiming empty nodes with no Worker and no children. `Cleared` also deletes the cleared outer `WorkerLookup` key; Worker unregistering is handled by `remove_worker_all_media`, which clears that instance/DP's indexes across all media. This avoids periodic full-tree-scan latency spikes from deletion events, while ensuring orphan nodes are still reclaimed after ingest stops.

### CPU/Disk Index: LowerTierIndexer

CPU/Disk do not use a full RadixTree but a lightweight **continuation-edge graph**:

```text
  TransitionKey: (parent_seq_hash, local_hash) -> child_seq_hash

  Example:
    (None,    H0)  --> seq100    <- from root
    (seq100,  H1)  --> seq200    <- continue
    (seq200,  H2)  --> seq300    <- continue
```

**Why not a RadixTree?**

- The number of CPU/Disk blocks far exceeds HBM (potentially tens of millions); a full tree's memory cost is prohibitive.
- The continuation-edge graph stores only `(parent, local_hash) -> child` edges, memory-efficient; the first edge `(None, H0)` is the root entry, and edges at breakpoints can directly continue without materializing the whole prefix tree.
- At query time, for workers owning the first edge, an **unconditional root walk** runs, in parallel with the upstream breakpoint resume, keeping the farthest absolute endpoint per worker — longer replicas are not masked by shorter upstream hits (the legacy `skip_root` semantics are deprecated; see [matching logic and query flow](#matching-logic-and-query-flow)).
- Edges are located by the dual key `(parent_seq_hash, tokens_hash)` — `parent_hash` guarantees continuation from the correct upstream block, and `tokens_hash` guarantees a hit on the same content (see commit 29157f9).

**Edge ownership**: each edge has one or more owner Workers (stored in `Single` / `Multi` dual forms); when the same block is shared by multiple Workers, the edge automatically upgrades to `Multi`. The query requires **every block on the walk path to be held by that Worker** — consistent with the HBM tree's "Worker set intersection per level" semantics.

**Resume semantics** (breakpoint resume and root walk in parallel, keeping the farthest absolute endpoint):

```text
  query: [H0, H1, H2, H3, H4]
  HBM tree returns: W1 depth=2, last_seq=seq200

  Candidate a) breakpoint resume from (seq200, H2) on the same
  (instance_id, dp_rank) as the HBM worker:
    edge(seq200, H2) -> seq300  OK
    edge(seq300, H3) -> seq400  OK
    edge(seq400, H4) -> ???     MISSING -> stop
    -> absolute end = 4

  Candidate b) root walk (always, if W1 owns edge (None, H0)):
    edge(None, H0) -> ... walk until first missing edge
    -> compare with a); keep farther absolute end

  Absolute ends: npu_end=2, cpu_end=<farthest absolute end>
  Exclusive: npu_blocks=npu_end, cpu_blocks=max(0, cpu_end-npu_end)
  matched_tokens = (npu + cpu + disk) x block_size   // unweighted coverage
  // Coordinator affinity: round((npu x w_npu + cpu x w_cpu + disk x w_disk) x block_size)
```

## Backend Adaptation Abstraction

```text
                    +----------------+
                    |  StoreBackend  |  (enum)
                    +-------+--------+
              +-------------+--------------+
              v              v              v
        +-----------+  +-----------+  +-----------+
        |  Mooncake |  |  Memcache |  |  YuanRong |
        |           |  |           |  |           |
        |  Central  |  |  Central  |  | Per-node  |
        |    Pool   |  |    Pool   |  | CPU/Disk  |
        +-----+-----+  +-----+-----+  +-----+-----+
              v              v              v
        +-----------+  +-----------+  +-----------+
        |   IpOnly  |  |   IpOnly  |  | NPU None  |
        |  IP->DPs  |  |  IP->DPs  |  | CPU IpOnly|
        +-----------+  +-----------+  +-----------+
```

**Design points**:

- HBM events come from engine Workers, **not through the Pool**. Worker identity = `(instance_id, dp_rank)`, backend-independent.
- CPU/Disk events come from the Pool Master/Daemon, carrying `backend_id` (node IP or port).
  - Mooncake/Memcache: `backend_id` = node IP -> associated to all DPs on that node via `hbm_ip_index`.
  - YuanRong: NPU has an independent port per DP; CPU/Disk one PUB per node, `backend_id` = node IP -> `hbm_ip_index` fans out to all DPs on that node.

**MatchMode strategy**:

| Backend | MatchMode | Pool `backend_id` | How events are associated with Workers |
|---------|-----------|-------------------|-------------------|
| Mooncake | `IpOnly` | Node IP (e.g. `10.0.0.1`) | `hbm_ip_index[IP]` -> all DPs on that node |
| Memcache | `IpOnly` | Node IP | Same as Mooncake |
| YuanRong NPU | `None` | Subscriber's `instance_id` | ZMQ subscription port -> unique DP |
| YuanRong CPU/Disk | `IpOnly` | Node IP | `hbm_ip_index[IP]` -> all DPs on that node |

Note: under `MatchMode::None` (YuanRong NPU), the event's `backend_id` is **ignored**, replaced by the subscriber's registered backend_id (i.e. the engine `instance_id`) — otherwise the pool daemon's IP:port would produce an instance identity different from the HBM blocks', breaking cross-medium aggregation. The enum also has `IpAndDpRank` (exact match by IP + DP), not chosen by current backends, reserved for extension.

The `IpOnly` attribution above only determines the node attribution of local `cpu_blocks` / `disk_blocks`; pooled global hits (`cpu_global_hit` / `disk_global_hit`) are produced by Phase 4's owner-ignoring walk, without changing event attribution or the index structure. Global hits assume all nodes of the same service can access the same shared pool; node-isolated pool deployments should keep the remote weights at 0.

**Registration flow differences**:

```text
  Mooncake/Memcache registration:
    HBM:  medium_endpoints={"npu": "tcp://IP:50090"}  -> hbm_ip_index
    Pool: endpoint="tcp://master:5557"               -> one global ZMQ SUB

  YuanRong registration:
    HBM:  medium_endpoints={"npu": "tcp://IP:15557+dp"}  -> per-DP ZMQ SUB + hbm_ip_index
    CPU/Disk: medium_endpoints={"cpu": "tcp://IP:15558", "disk": "..."}  -> once per node, IpOnly
```

<a id="registration-lifecycle"></a>

### Registration, Re-registration, and Unregistration Lifecycle

- The Coordinator uniformly registers the three roles **Prefill, Decode, Union** (`_KVA_ROLES = {ROLE_P, ROLE_D, ROLE_U}`, Decode instance IDs named `{engine}-decode-{id}`), ensuring KV events landing on Decode nodes through the shared pool are properly attributed via `hbm_ip_index`, capturing Decode multi-turn offload, and reserving indexes for future Decode HBM affinity.
- First registration creates the `IndexerEntry` for the `(model_name, tenant_id)`, and ZMQ subscribers are created per deduplicated endpoint (also deduplicating the same `(instance_id, dp_rank)` in `hbm_ip_index`); HTTP-only registration allows an empty endpoint.
- Each ZMQ subscriber runs on a separately named OS thread with a 1 MiB stack limit (escaping the `tokio::task::spawn_blocking` 512-thread cap), sharing a process-level 8-Context pool (`io_threads=1`, `ZMQ_LINGER=0`, `rcvtimeo=100ms` blocking receive; reconnect backoff supports 100ms-slice cancellation).
- On re-registration or unregistration of the same `(instance_id, dp_rank)`, the subscriber to stop is first pulled out within the `zmq_subscribers` write lock and the lock immediately released, then cancellation and `shutdown().await` are awaited in parallel, avoiding serial convoy on the write lock during large-cluster concurrent scaling. When the backend is unchanged, the existing indexes are kept and only the endpoint updated; on a backend change, that instance/DP's NPU/CPU/Disk indexes and the old HBM IP mapping are cleared.
- `replay_endpoint` triggers historical event replay when a new, unregistered `replay_endpoint` URL appears within the instance (validated as `!replay_ep_already_registered` inside the registry write lock — both guaranteeing that multi-DP instances starting each independent-port DP and in-place switching to a new replay URL can replay HBM, and avoiding repeated replay for re-registered same URLs or multi-DP sharing a ROUTER), rate-limited by `replay_semaphore` (concurrency cap 32) then executed in `spawn_blocking`, and after acquiring the permit validates the monotonic `generation` and registration state (skipping stale replays of unregistered or superseded registrations); the replay path falls back on the registered `default_media` and `dp_rank`, avoiding silently dropping or misattributing events omitting `medium`/`dp_rank` to DP 0. The DEALER socket is also configured with `ZMQ_LINGER=0`, avoiding leaking socket slots on unreachable nodes.
- Replay and live subscription share the routing identity, MatchMode, and HBM IP index resolved at registration. YuanRong node pools extract the node IP from CPU/Disk endpoints, so pool replay events missing `backend_id` can still associate the DPs on the node. Pool replay goes through the pool-format dispatch, preventing events without `type` from being swallowed by the vLLM parser.
- Replay runs in parallel with queries, with no index-recovery-ready gate; only historical events still retained by the publishing side can be replayed.
- Unregistering stops all subscribers of that instance/DP, deleting the HBM IP mapping and the three-tier indexes; when the last DP is deleted, the empty `IndexerEntry` is reclaimed using the model/tenant **from the registration record**, not trusting the same-named fields in the unregister request.
- Eviction state machine (`evict_pending_blocks`): HBM eviction (`Npu | Unknown`) directly returns all pending-deletion blocks, never touching `offload_pool_state`; CPU/Disk eviction cleans unconfirmed `offload` records before still proceeding with tree deletion, avoiding permanent ghost CPU blocks left after repeated offload by multiple DPs on the same machine.
- `shutdown=true` on `POST /events` currently only logs; full release still requires an explicit `/unregister`.

The Coordinator's `re_register_interval_sec` defaults to 0, with periodic reconciliation off. When enabled, it calls `GET /workers`:

- Re-registers missing **P/D/U** HBM DPs; YuanRong also reconciles the node pool markers cached by `(node IP, model_name)`, rebuilding only the pool subscription when the node pool alone is missing, avoiding rebuilding still-existing HBM subscriptions.
- YuanRong node pools unregister by DP reference count; the node/model's pool is unregistered only when the last DP leaves.
- Mooncake/Memcache central pools are also included in the periodic reconciliation: when `(<backend>-pool, 0)` is absent from `GET /workers`, `_pool_registered` is automatically reset and re-registered (`model_path` empty auto-falls back to the instance `model_name`, avoiding falling into the `"default"` isolation tree).
- The Coordinator passes through `replay_endpoint` for HBM registration and currently does not auto-attach replay addresses for YuanRong node pools. The Rust interface supports node-pool registration explicitly carrying that address, but that does not imply that L2 replay is enabled in the deployment configuration.

---

## Hash Design

### Separation of the Two Hashes' Responsibilities

```text
                 Engine computes                 Conductor computes
               +------------------+             +------------------+
               │ SequenceBlockHash│             │ LocalBlockHash   │
               │ (chained, parent │             │ (independent     │
               │ hash as seed)    │             │ XXH3, seed 1337) │
               +------------------+             +------------------+
               │ algo: engine def │             │ algo: XXH3       │
               │ seed: dynamic    │             │ seed: 1337       │
               │ deps: parent hash│             │ deps: tokens only│
               │ use:  reverse    │             │ use:  tree key   │
               │      lookup     │             │                  │
               +--------+--------+             +--------+---------+
                        │                               │
                        +---------------+----------------+
                                        |
                                        v
                              +-------------------+
                              │ KvCacheStored     │
                              │ BlockData         │
                              │ {block_hash,      │
                              │  tokens_hash}    │
                              +-------------------+
```

**Why compute XXH3 independently?**

- The engine's `BlockHash` is a chained rolling hash (`H_i = hash(H_{i-1}, tokens_i)`), encoding the entire prefix.
- The Conductor's `LocalBlockHash` is an independent XXH3 (`H_i = XXH3(1337, tokens_i)`), encoding only this block's content.
- The independent hash lets the same token content under the same parent stably map to the same child key, so multiple Workers can share that node.
- Different parent paths still map to different tree nodes; directly using the engine's chained hash would additionally bind the node key to the entire historical prefix, unsuitable as the Conductor's local content key.

### Computation Details

```text
  fn compute_block_hash_for_seq(token_ids: &[i64], block_size: u32)
      -> Vec<LocalBlockHash>

  Input:  token_ids = [t0, t1, ..., tn]
          block_size = B

  Output: [XXH3(1337, [t0 .. t_B-1]),
           XXH3(1337, [t_B .. t_2B-1]),
           ...]

  Implementation:
    - Cast each block's tokens i64 -> u32 (engine wire width), then XXH3 over LE bytes
    - little-endian: from_raw_parts(&[u32]) as &[u8] (not whole i64 zero-copy)
    - big-endian: write to_le_bytes per token
    - Trailing partial block still counts (tokens.len().div_ceil(block_size))
    - >2048 blocks: rayon parallel, batches of 1024
```

## Matching Logic and Query Flow

### find_matches_by_hash Complete Flow

```text
  Input: [LocalBlockHash; N]   (query sequence)

  +-- Phase 1: HBM Prefix Match ----------------------------+
  |  tree.find_matches_detailed(hashes)                      |
  |                                                          |
  |  root -> H0 -> H1 -> H2 -> (H3 missing)                  |
  |                                                          |
  |  Result: {                                               |
  |    W1: PrefixMatch { depth: 3, last_seq_hash: seq300 }   |
  |    W2: PrefixMatch { depth: 1, last_seq_hash: seq100 }   |
  |  }                                                       |
  |  -> overlap.npu_blocks[worker] = depth                   |
  |  -> collect TierBreakpoint {instance, dp_rank,           |
  |       end_pos: depth, last_seq: last_seq_hash}           |
  +----------------------------------------------------------+
                            |
                            v
  +-- Phase 2: CPU Continuation ----------------------------+
  |  lower_tier_lookup(hashes, hbm_breaks, cpu_tiers)        |
  |                                                          |
  |  Continuation sources:                                   |
  |    a) breakpoint resume: edge(seq300, H3) -> ...         |
  |       only workers with the same (instance_id, dp_rank) |
  |       (medium/backend_id differ across tiers; IpOnly     |
  |        replicas must not inherit another DP's npu_end)   |
  |    b) root walk: always (report first-block              |
  |       replicas; longer replicas not masked by            |
  |       shorter upstream hits)                             |
  |                                                          |
  |  query_contiguous_hits: per worker, walk each            |
  |    candidate chain (root + breakpoints); stop at         |
  |    first missing edge; keep farthest absolute end        |
  |  -> overlap.cpu_blocks[worker] = winning length          |
  |    (root win = full span, may overlap NPU; not           |
  |     "tail continuation only")                            |
  +----------------------------------------------------------+
                            |
                            v
  +-- Phase 3: Disk Continuation ---------------------------+
  |  disk_breaks = merge_tier_breakpoints(hbm_breaks,        |
  |                                      cpu_breaks)         |
  |  # per (instance, dp_rank): keep farther end_pos;        |
  |  # prefer CPU on tie -> resume from max(HBM, CPU)        |
  |                                                          |
  |  lower_tier_lookup(hashes, disk_breaks, disk_tiers)      |
  |  -> overlap.disk_blocks[worker] = winning length         |
  +----------------------------------------------------------+
                            |
                            v
  +-- Phase 4: Pool-global View -----------------------------+
  |  annotate_global_coverage / GlobalWalker                 |
  |  walk edges WITHOUT owner filtering                      |
  |    an edge exists while any node still holds the block   |
  |                                                          |
  |  cpu seeds:  root, local CPU end, HBM breakpoint         |
  |  disk seeds: root, local Disk end, HBM breakpoint,       |
  |              global CPU end                              |
  |  -> per-DP cpu_global_hit / disk_global_hit              |
  |  -> instance-level root hits (fallback for absent DPs)   |
  +----------------------------------------------------------+
                            |
                            v
  +-- Phase 5: Local Aggregate ------------------------------+
  |  build_response consumes local ends + global ends:       |
  |    per (instance, dp_rank):                              |
  |      collect npu_end / cpu_end / disk_end                |
  |      exclusive local *_blocks (NPU > CPU > Disk)         |
  |      global *_hit (NPU/global-CPU priority)              |
  |      matched_tokens = (npu + cpu + disk) x block_size    |
  |    longest_matched = max(local matched_tokens) per DP    |
  |  (tier weights applied later by Coordinator affinity)    |
  +----------------------------------------------------------+
```

Phase 4 shares the same continuation-edge graph as the local walks of Phases 1-3, just without checking `edge.contains(worker)`: the existence of an edge means at least one node in the pool still holds the block. Therefore the local fields keep the "held by this node" affinity semantics, and the global fields express "reachable in the shared pool"; neither replaces the other.

Implementation-wise, the local root walk uses active-set intersection in one traversal over all owners (avoiding walking once per owner); the global walk tail-seeds from the local hit endpoints, walking only the tail beyond the local coverage; the global root covering to the query's end skips the per-DP walk; DPs with the same `(start_pos, last_hash)` share one walk, and the whole phase holds only one read lock. These optimizations do not change the local/global exclusive splitting, breakpoint resume, or missing-edge truncation semantics.

The duration of each matching phase is recorded in `QueryObservation`'s `hbm_secs` / `cpu_local_secs` / `disk_local_secs` / `global_secs`; the `query profile` debug log and the Prometheus `kv_conductor_query_stage_duration_seconds` `hbm` / `cpu_local` / `disk_local` / `global` labels can be used to compare the proportions before and after optimization.

### Why breakpoint resume instead of independently walking from root per tier?

| | HBM RadixTree | CPU/Disk Continuation |
|---|---|---|
| Matching | from root, tree traversal | edge traversal: breakpoint continuation chain + root chain as parallel candidates |
| Missing handling | stop at the first missing node | stop at the first missing edge / missing Worker |
| Root walk condition | always | **unconditional** (walked when owning the first edge; with the continuation chain, keep the farthest absolute endpoint) |
| Guarantee | matched blocks form a legal prefix chain | both the continuation chain adjoining HBM and longer root replicas at this tier are faithfully reported |

Breakpoint resume guarantees the three tiers' hit blocks are **the same contiguous prefix**, consistent with vLLM prefix cache's lookup semantics (NPU -> CPU -> Disk continuing in turn). The root chain runs unconditionally in parallel to discover longer lower-tier root replicas or lower-tier-only hits; the response side then does exclusive splitting by absolute endpoint, so same-prefix replicas are not double-counted in `*_blocks` / the weighted `matched_tokens` — which is exactly why the legacy `skip_root` rule was deprecated (it only created underestimates). The pooled global view reuses the same contiguous walk, just without owner filtering; therefore it likewise does not count isolated blocks after a missing one, and cross-node stitching happens only when the block chain is truly contiguous.

### Why contiguous matching instead of a flat index?

Without contiguous matching and using only a flat HashMap (an earlier implementation), a "blocks 0, 1, 3, 4 hit, block 2 missing" inflated count would appear. `LowerTierIndexer`'s edge graph and the HBM tree traversal jointly guarantee contiguous matching.

## Event Ingestion

### Dual-Protocol Support

```text
  +------------------------------------------------------+
  |                  KvEventWirePayload                  |
  |                     .normalize()                     |
  +-------------+----------------------------+------------+
                |                            |
                v                            v
      +-------------------+    +------------------------+
      | Engine format     |    | RFC #1527 format       |
      | (vLLM msgspec)    |    | (Mooncake pool)        |
      |                   |    |                        |
      | {type: "stored",  |    | {event_type: "stored", |
      |  blocks: [...],   |    |  seq_hashes: [...],    |
      |  parent_hash,     |    |  medium: "cpu",        |
      |  token_ids,       |    |  backend_id: "..."}    |
      |  block_size}      |    |                        |
      +---------+---------+    +------------+-----------+
                |                           |
                +-------------+-------------+
                              v
                   +---------------------+
                   |   KvCacheEventData  |
                   | (canonical internal)│
                   |                     │
                   │  Stored / Removed / │
                   │       Cleared       │
                   +---------------------+
```

### Two-Phase Offload Matching

CPU/Disk events arrive in two phases: the engine first reports an offload event (with `token_ids`, from which `tokens_hash` can be computed), and the pool daemon later reports a store event (with `seq_hashes`, i.e. `block_hash`). Core data structure:

```rust
pub struct OffloadPoolState {
    // Phase 1 first: block_hash -> (tokens_hash, parent_hash, inserted_at)
    // waiting for the first pool confirmation; default TTL 600s, no capacity cap
    offload: FxHashMap<u64, OffloadCacheEntry>,
    // always written after first confirmation (no configuration needed): for later Disk reuse
    // TTL 300s (CONTENT_TTL) sweep; survives cross-tier removal, backing the CPU->Disk migration window
    content: FxHashMap<u64, ContentEntry>,   // BlockContent + content inserted_at
    // Phase 2 first: block_hash -> {waiting workers}, TTL 60s (PENDING_TTL)
    pending_pool: FxHashMap<u64, FxHashSet<PendingPoolEvent>>,
}
// Invariant: a block_hash is never in both offload and content simultaneously
```

- **Phase 1 first**: the engine offload event arrives -> compute `tokens_hash` -> cache it with the block's own `parent_hash` into `offload` -> wait for the pool confirmation.
- **Phase 2 first**: the pool store event arrives -> queue into `pending_pool` (deduplicated per Worker) -> wait for the engine offload event.
- **Both arrive**: the two sides are correlated by the block hash, yielding `tokens_hash` + `parent_hash` -> build the continuation edge -> insert into the CPU/Disk index, and migrate the mapping into `content`.

**Content retention (no configuration, always on)**:

- After the first pool confirmation, `(tokens_hash, parent_hash)` always migrates into `content` for Disk promotion reuse (while the block is still on the CPU tier it can also be looked up directly in `cpu_tiers`).
- content **survives cross-tier removal** (not cleared with CPU eviction): even if CPU evicts first and the Disk store event arrives later, it can still be resolved into Disk within the `content` retention window (`CONTENT_TTL`, 300s).
- `content` is TTL-swept per `CONTENT_TTL` (300s): automatically cleared after the migration window closes, keeping memory bounded; entries are copies of tier data plus brief migration residue, and the extra overhead without a Disk deployment is negligible.

**Why does the offload cache carry parent_hash?**

The Phase 1 offload event is a chain (the engine offloads multiple contiguous blocks at once). The first block's parent is the event's `parent_block_hash`, and each subsequent block's parent is the chain's previous block's `block_hash`. Carrying parent_hash lets the Phase 2 confirmation event continue each block **from the correct parent block**, instead of uniformly hanging from root — otherwise the continuation-edge graph would lose the chain relationship, and CPU/Disk breakpoint resume would not work.

**Post-match application**: matched entries construct `Stored` events **per block** (each block carrying its own `parent_hash`); never batch-merged into a single `parent_hash: None` event — batching would silently lose the inter-block continuation.

**Cache cleanup semantics**: the ingest path no longer triggers lazy full scans. The background maintenance calls `sweep_stale_caches()` every 30s by default, separately cleaning `pending_pool` (default 60s), `content` (default 300s), and `offload` (default 600s). All three caches record insertion times; the actual maximum residency is about the corresponding TTL plus one maintenance period. `offload` has no capacity cap but never resides permanently, and is also deleted early on a successful match or the engine's `evict_pending_blocks`. Worker unregistering cleans only `pending_pool` by Worker; the shared `offload` / `content` are reclaimed by matching, explicit removal, or TTL maintenance.

### Background Maintenance

A dedicated Tokio periodic task is created at service startup, running full maintenance every 30 seconds by default:

1. Clean expired offload/pending/content for each `IndexerEntry`.
2. Call `sweep_stale_nodes()` to reclaim empty HBM nodes.
3. Scan the top-level `DashMap`, deleting `(model, tenant)` Entries whose caches are empty and with no active registration references.

The maintenance task holds the service via `Weak<WorkerRegistry>`; when the Registry is released, the task exits by itself. When scanning empty Entries, it holds the registry read lock, avoiding a race between registration and the "active Entry protection set". The match-cache maintenance shares the `RwLock<OffloadPoolState>` write lock with ingest, so Maps are not modified concurrently; the cost is that ingest may briefly wait during sweeping.

| CLI parameter | Default | Description |
|----------|--------|------|
| --maintenance-interval-secs | 30 | Background maintenance period; the implementation runs at least every 1 second |
| --pending-ttl-secs | 60 | Pool-first waiting-item TTL |
| --content-ttl-secs | 300 | CPU->Disk promotion mapping retention TTL |
| --offload-ttl-secs | 600 | Unconfirmed engine offload TTL; no capacity cap |

### vLLM Event Filtering

vLLM msgspec events are filtered by attention group (`is_main_attention_kind`, deny-list):

- **Kept**: `FullAttention` / `MlaAttention` / `SinkFullAttention` (old-version events without `kv_cache_spec_kind` are also kept for backward compatibility)
- **Dropped**: `SlidingWindow` / `SlidingWindowMla` / `Mamba` / `ChunkedLocalAttention` / `EncoderOnlyAttention` / `CrossAttention` (consistent with Dynamo kv-router)
- **Unknown kind**: forward-compatible, **kept** by default (`_ => true`), avoiding future engine main-attention types being silently dropped

Matching ignores case and underscores (`MlaAttention` equals `mla_attention`). Additionally, `BlockStored` events whose `block_size` mismatches the registered value are dropped, preventing index pollution.

### ZMQ Wire Format

Events arrive via ZMQ PUB as 3-part messages: `[topic][seq: u64 BE][msgpack payload]`.

The ZMQ path (`zmq_subscriber::process_payload`) dispatches on the registered source `EventSource` and the payload shape:

| Source / shape | Parse format |
|-------------|----------|
| Engine | vLLM msgspec batch: `[ts, events, dp_rank]` or `[ts, dp_rank, events]`; events support both typed maps and legacy arrays |
| Pool + map | Memcache batch: `{"events": [PoolEvent, ...]}` |
| Pool + array | Mooncake/YuanRong batch: `(timestamp_ms, [PoolEvent...], dp_rank)` |

Each branch logs a parse error on failure, without first feeding live Pool events to the vLLM parser.
Live engine events use the registered DP as the routing context; model/tenant context comes from registration, and the event's block size is checked against the registered granularity. Pool replay reuses the dispatch above; Engine replay keeps the fallback branch of trying the legacy pool batch after vLLM parsing.

### HTTP /events Wire Format

The Coordinator / engine can also push JSON via `POST /events` (`KvEventBatch` / `KvEventWirePayload`): supporting the engine map form, the RFC #1527 pool form, and the `type` / `event_type` / legacy `BlockStored` field aliases (see `protocols.rs`). This path is independent of the ZMQ msgpack parsing; do not conflate with the previous section.

## Query Interface Encoding Negotiation (JSON / MessagePack)

`/query` and `/query_by_hash` negotiate the transport encoding via the request `Content-Type`:

| Content-Type | Request | Response |
|---|---|---|
| `application/msgpack` / `application/x-msgpack` | `rmp_serde` direct decode into `QueryRequest` / `QueryByHashRequest` | `rmp::encode` manual encoding; errors/empty results also returned as msgpack |
| Others (default) | JSON (historical behavior, unchanged) | JSON |

**Why manual encoding on the response side**: `QueryResponse` uses `#[serde(flatten)]` (the `tenants` expanded into the top-level map), which the msgpack serializer does not support — `encode_query_response_msgpack` (`protocols.rs`) manually encodes the nested maps, guaranteeing the msgpack wire shape is byte-for-byte equivalent to JSON (guarded by unit tests doing a structured rmpv->serde_json comparison).

The Coordinator side selects the request encoding via `kv_conductor_config.query_encoding` (default `"msgpack"`, valid values `msgpack` / `json`); the response is parsed by the server's `Content-Type` (msgpack -> msgspec, otherwise JSON), with legacy JSON-only conductors automatically compatible. **Rolling upgrade note**: no automatic downgrade on the request side — the kv-conductor must be upgraded before the Coordinator; for mixed deployment (new Coordinator + old conductor), explicitly configure `query_encoding: "json"`.

## Error Handling

| Error | HTTP status | Scenario |
|------|-----------|------|
| `InstanceNotFound` | 404 | Operating on an unregistered instance |
| `NoIndexer` | 404 | No corresponding (model, tenant) IndexerEntry exists at query time |
| `NoWorkers` | 200 `{tenant_id: {}}` | No cache hits — normal, not an error |
| `ParentBlockNotFound` | 500 | Store event references an unknown parent hash |
| `InvalidBlockSequence` | 500 | Self-referencing block detected |

## Coordinator Scheduling Integration

### Query Coverage and Scoring Length

The Conductor response gives both **local coverage** and **pooled global coverage**. `matched_tokens` remains the unweighted total of the local exclusive coverage; `cpu_global_hit` / `disk_global_hit` are the exclusive block counts beyond NPU / upper-tier media from the pooled global perspective. The Coordinator computes the matching length used for scheduling with the medium weights, truncated to the prompt length `isl`:

```text
# Local part (strictly local contiguous when include_global=false; the real blocks on this node within the valid global prefix when include_global=true)
raw_matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) x block_size

# When the remote weight is off (w_cpu_remote <= 0 / w_disk_remote <= 0), the corresponding medium's local scoring converges back to the strictly local contiguous block count
eff_cpu_blocks  = cpu_blocks  if w_cpu_remote > 0  else min(cpu_blocks, max(0, cpu_end - npu_end))
eff_disk_blocks = disk_blocks if w_disk_remote > 0 else min(disk_blocks, max(0, disk_end - max(npu_end, cpu_end)))

# Global part: the Coordinator derives remote blocks from each DP's global hit, local ends, and local block counts
local_end           = max(npu_end, cpu_end, disk_end)
cg_end              = npu_end + cpu_global_hit
dg_end              = max(npu_end, cg_end) + disk_global_hit
local_disk_below_cg = min(disk_blocks, max(0, min(disk_end, cg_end) - max(npu_end, cpu_end)))
cpu_remote  = min(max(0, cg_end - local_end),
                  max(0, cpu_global_hit - cpu_blocks),
                  max(0, cg_end - (npu_end + cpu_blocks + local_disk_below_cg)))
disk_remote = min(max(0, dg_end - max(local_end, cg_end)),
                  max(0, dg_end - (npu_end + cpu_blocks + disk_blocks + cpu_remote)))

affinity_matched_tokens = min(round((
    npu_blocks x w_npu
  + eff_cpu_blocks x w_cpu + cpu_remote x w_cpu_remote
  + eff_disk_blocks x w_disk + disk_remote x w_disk_remote
) x block_size), isl)
prefill_cost = max(0, isl - overlap_credit x affinity_matched_tokens)
```

`longest_matched` is the maximum of each DP's local `matched_tokens` within the instance; `affinity_matched_tokens` is this document's name for the scoring quantity, corresponding to the final `scheduled` log's `matched`. Legacy bare-integer or `matched_tokens`-only responses are compatible as-is. These quantities come from cache indexes and cannot be taken directly as the engine's final actual reuse.

The remote weights default to `w_cpu_remote = w_disk_remote = 0.0`, i.e. global hits are reported only, not scored, and the corresponding medium's local scoring automatically converges back to strictly local contiguous blocks (without affecting routing, DP pinning, or fallback in node-isolated SSD or pure-observation mode); positive remote weights are recommended only when the shared pool is reachable from all nodes. The `scheduled` log's `hbm/cpu/disk` with default zero remote weights shows the local coverage (counted from the upper-tier coverage endpoint when there are non-zero local blocks, and `cpu_end`/`disk_end` still kept to reflect same-prefix replicas when there are no exclusive local blocks); with positive `w_cpu_remote` / `w_disk_remote`, the corresponding `cpu` / `disk` also reflect the shared-pool global coverage from `cpu_global_hit` / `disk_global_hit`, consistent with the remote bonus in `matched`.

Global hits are **off** by default (`kv_conductor_config.global_hit=false`, with the query's `include_global` defaulting to `false`). Set `global_hit=true` explicitly when the shared-pool global view is needed (together with positive `w_cpu_remote` / `w_disk_remote`); when off, the Conductor skips Phase 4, the response's global fields are 0, and the default deployment carries no global-walk overhead. Rolling-upgrade compatibility: with the default `global_hit=false`, the Coordinator and KV Conductor can be upgraded in any order; with `global_hit=true` already on, upgrade (or simultaneously upgrade) the Coordinator before the KV Conductor, to prevent an old Coordinator from double-scoring the scattered local blocks returned by a new Conductor as remote blocks.

<a id="per-dp-hits"></a>

### Reading Per-DP Hits and Medium Summation

#### Response Fields

`/query` returns a hit entry per DP keyed by `(instance_id, dp_rank)`. `*_end` is each medium's **absolute coverage endpoint** (in blocks), and the local `*_blocks` and global `*_global_hit` are both **contributed block counts** after exclusive splitting:

```text
{
  "<tenant_id>": {
    "<instance_id>": {
      "longest_matched": <max of local matched_tokens across DPs>,
      "cpu_global_hit": n,        # pool root hits (no DP context, fallback for missing DPs)
      "disk_global_hit": n,       # root-view Disk hits (continuable from the global CPU root)
      "DP": {
        "<dp_rank>": {
          "matched_tokens": <local (npu_blocks + cpu_blocks + disk_blocks) x block_size>,
          "npu_blocks": n, "cpu_blocks": n, "disk_blocks": n,
          "npu_end": n, "cpu_end": n, "disk_end": n,
          "cpu_global_hit": n,    # global CPU hits including this DP's HBM breakpoint resume
          "disk_global_hit": n
        }
      }
    }
  }
}
```

The instance-level `cpu_global_hit` / `disk_global_hit` take only the pool root walk results, used for DPs missing from the response (those DPs have no local context, so their global coverage is the root); the per-DP fields continue the global walk from that DP's own HBM breakpoint, and may therefore be larger than the instance level.

#### Local and Global Splitting

Within the same DP, first compare by absolute endpoint with priority HBM > CPU > Disk, and same-prefix replicas attributed only to the highest-priority medium:

```text
npu_blocks  = npu_end
cpu_blocks  = max(0, cpu_end - npu_end)
disk_blocks = max(0, disk_end - max(npu_end, cpu_end))
matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) x block_size
               = max(npu_end, cpu_end, disk_end) x block_size   # identity holds only when include_global=false
```

Global hits use the same exclusive semantics, just replacing the local endpoints with the pooled global endpoints (`cpu_pool_end` / `disk_pool_end` as internal absolute endpoints):

```text
cpu_global_hit  = max(0, cpu_pool_end  - npu_end)
disk_global_hit = max(0, disk_pool_end - max(npu_end, cpu_pool_end))
```

With `include_global=true` (shared pool reachable across nodes), `cpu_blocks` counts the **real blocks actually on this node** within the valid whole-pool contiguous prefix `[npu_end, cpu_pool_end)`; `disk_blocks` counts the local contiguous Disk blocks before `disk_base = max(npu_end, cpu_pool_end)` (subtracting blocks in that subinterval already covered by NPU and this node's CPU) plus the real Disk blocks actually on this node within `[disk_base, disk_pool_end)`, satisfying `matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) x block_size` (which may then exceed `max(npu_end, cpu_end, disk_end) x block_size`). `cpu_end` / `disk_end` still keep the strictly local contiguous endpoint semantics, and strictly revert to local contiguous counting when `include_global=false`. Thus, in a multi-node `random` scattered pool, it both truthfully reflects the ~1/N blocks actually on this machine (without truncating to 0-2 blocks because some middle block lands on a remote node) and strictly stops when the whole pool truly misses a block, not counting the unavailable isolated blocks after a broken chain; meanwhile, when the corresponding medium's remote weight is 0 (`w_cpu_remote=0` or `w_disk_remote=0`), the Coordinator converges that medium's local scoring block count back to `min(cpu_blocks, max(0, cpu_end - npu_end))` / `min(disk_blocks, max(0, disk_end - max(npu_end, cpu_end)))`, ensuring node-isolated SSD or pure-observation mode is unaffected by scattered blocks.

#### Deriving the Remote Part

The remote part is jointly bounded by the **local three-tier farthest contiguous endpoint** `local_end = max(npu_end, cpu_end, disk_end)` and the **already-counted local block count** (let `cpu_global_end = npu_end + cpu_global_hit`, `disk_global_end = max(npu_end, cpu_global_end) + disk_global_hit`):

```text
local_disk_below_cpu_global = min(disk_blocks, max(0, min(disk_end, cpu_global_end) - max(npu_end, cpu_end)))
cpu_remote  = min(max(0, cpu_global_end - local_end),
                  max(0, cpu_global_hit - cpu_blocks),
                  max(0, cpu_global_end - (npu_end + cpu_blocks + local_disk_below_cpu_global)))
disk_remote = min(max(0, disk_global_end - max(local_end, cpu_global_end)),
                  max(0, disk_global_end - (npu_end + cpu_blocks + disk_blocks + cpu_remote)))
```

This both prevents the prefix already covered by local Disk from being counted again by remote CPU, and prevents the local contiguous Disk blocks before `cpu_global_end` from wrongly deducting `disk_remote` to 0, and prevents scattered blocks in the shared pool already counted as local via `cpu_blocks` / `disk_blocks` from being double-scored by the remote weights.

#### DP Differences in Pooled Scenarios

- HBM hits belong to a single DP: each DP's `npu_end` in the response can differ.
- **Local CPU/Disk hits are attributed by node**: the Conductor fans out the event's `backend_id` (node IP) via `hbm_ip_index` to all DPs on that node (`MatchMode::IpOnly`). Multiple DPs on the same node (usually the same Pod) get exactly the same local CPU/Disk edges, with the same `cpu_end` / `disk_end`;
  with `include_global=false`, `cpu_blocks` / `disk_blocks` differ only after subtracting each one's HBM coverage;
  with `include_global=true`, DPs on the same node may also continue further into whole-pool chains from their own HBM breakpoints, causing `cpu_blocks` / `disk_blocks` and `cpu_global_hit` / `disk_global_hit` to diverge further.
- **Global hits stitch across nodes**: the walk for `cpu_global_hit` / `disk_global_hit` ignores ownership — the existence of an edge means at least one node in the pool still holds the block. Therefore, when node A holds blocks 0-5 and node B holds 6-10, the global walk can stitch 0-10; this is the range the engine Store Connector can actually see in the shared pool. The local fields still mean "held by this node"; both are kept.
- **No cross-DP breakpoint borrowing**: each DP's global resume still starts from its own HBM breakpoint. A DP with shorter HBM cannot borrow another DP's longer breakpoint, avoiding counting unreachable subsequent chains to that DP.
- **Default scoring is still local-first**: global hits default to weight 0. Local DRAM/SSD reuse is usually cheaper than cross-node pulling; fully enabling would make all candidates' CPU/Disk coverage converge, losing the local affinity signal; enable per medium with `w_cpu_remote` / `w_disk_remote` when needed.
- Mooncake / Memcache / YuanRong shared pools are all handled by this model; events provide storage locations only, not cross-node topology, leases, or eviction state, so global hits remain an estimate from event indexes.

#### Coordinator Read Rules

- **Multi-HTTP-endpoint instances**: the routing endpoint corresponds one-to-one with the DP; read the same-rank DP entry by `endpoint.id`; missing DPs use the instance-level `cpu_global_hit` / `disk_global_hit` to construct a fallback entry, rather than zero hits. Each endpoint is scored independently, and the request finally lands on one endpoint (one DP); no cross-DP summation.
- **Single-HTTP-endpoint instances**: `_matched_raw_for_endpoint()` takes the maximum coverage among all DP entries; missing DPs likewise use the instance-level global root. The folding comparison counts global hits only when the corresponding remote weight is enabled, avoiding changing SGLang's DP pinning under the default configuration.
- **Candidate instance entirely missing**: the shared pool's root hits are the same for all instances. With remote weights enabled, the Coordinator takes the tenant's largest instance-level `cpu_global_hit` / `disk_global_hit` as the missing instance's fallback, so cold instances also get a pooled bonus; with remote weights off, the original zero-hit/fallback behavior is kept.
- **The instance-level root is the upper bound for missing DPs**: a missing DP has no local HBM/CPU/Disk context and can only start from the pool root; the instance-level fields deliberately do not add other DPs' tail-seeding results. DPs with local context use their own per-DP fields; raising a cold DP with another DP's tail would overestimate the actually reachable coverage.
- **No cross-DP summation**: one request enters one DP only; the same Pod's local CPU/Disk hits already appear in every DP entry, and cross-DP summation would double-count and inflate an instance where "multiple DPs each hit a bit".

#### Example

**Local view**: let `block_size=128`, a 2048-token prompt (16 blocks), one instance with 3 Pods, 2 DPs per Pod (ranks 0/1, 2/3, 4/5). Pod0's two DPs are on the same node, with the same local CPU/Disk and different HBM:

| Pod | DP | npu_end | cpu_end | disk_end | npu_blocks | cpu_blocks | disk_blocks | matched_tokens |
|-----|----|---------|---------|----------|------------|------------|-------------|----------------|
| Pod0 | DP0 | 6 | 10 | 12 | 6 | 4 | 2 | 12 x 128 = 1536 |
| Pod0 | DP1 | 2 | 10 | 12 | 2 | 8 | 2 | 12 x 128 = 1536 |
| Pod1 | DP2 | 4 | 4 | 4 | 4 | 0 | 0 | 4 x 128 = 512 |
| Pod1 | DP3 | 0 | 4 | 4 | 0 | 4 | 0 | 4 x 128 = 512 |
| Pod2 | DP4 | 0 | 0 | 9 | 0 | 0 | 9 | 9 x 128 = 1152 |
| Pod2 | DP5 | 0 | 0 | 9 | 0 | 0 | 9 | 9 x 128 = 1152 |

Pod0/DP0 and DP1 have the same local CPU/Disk endpoints, with HBM coverage of 6 and 2 blocks respectively, so the exclusive `cpu_blocks` are 4 and 8; both local unweighted totals equal the Disk endpoint of 12 blocks.

**Global view (`include_global=true`)**: node A's pool holds CPU blocks 0-5, node B holds 6-10; the DP on node B also holds HBM 0-2 (3 blocks), with local contiguous CPU endpoint `cpu_end=0`. Querying an 11-block prefix:

| Instance/DP | npu_end | cpu_end | local cpu_blocks | global cpu_global_hit | Notes |
|---------|---------|---------|-----------------|----------------------|------|
| Node B's DP | 3 | 0 | 5 | 8 | Global `[3, 11)` totals 8 blocks, of which 6-10 (5 blocks) actually on this node |
| Node A's DP | 0 | 6 | 6 | 11 | Local 0-5 (6 blocks) + remote 6-10 (5 blocks) |

The instance-level `cpu_global_hit` is 11 for both instances (the root full chain). The Coordinator derives:

```text
Node B's DP: local_end=3, cg_end=3+8=11, cpu_remote=min(8, 8-5, 11-(3+5))=3
  Default weights (w_cpu_remote=0): local CPU converges back to max(0, cpu_end-npu_end)=0, matched = 3 x 128 = 384
  w_npu=1.0, w_cpu=1.0, w_cpu_remote=0.5: matched = (3 + 5 x 1.0 + 3 x 0.5) x 128 = 1216
Node A's DP: local_end=6, cg_end=0+11=11, cpu_remote=min(5, 11-6, 11-6)=5
  w_npu=1.0, w_cpu=1.0, w_cpu_remote=0.5: matched = (6 x 1.0 + 5 x 0.5) x 128 = 1088
```

With `w_cpu_remote=0.5` enabled, node B wins with 8 blocks locally present (3 HBM + 5 local DRAM, needing to pull only 3 blocks cross-node) over node A (6 local DRAM blocks, needing to pull 5 cross-node); with the default `w_cpu_remote=0`, node B's scattered blocks are not mistakenly counted into the local score. Setting `w_cpu_remote` to 1.0 means remote equals local, and selection leans more on load.

Disk likewise: with node A's CPU 0-5 and node B's Disk 6-9, the instance-level `cpu_global_hit=6`, `disk_global_hit=4`; the DP on node B with HBM 0-2 gets `cpu_global_hit=3`, `disk_global_hit=4` (global Disk's 10 blocks minus max(3, 6)).

### Candidates, Thresholds, and Fallback

`ConductorApiClient.query_conductor()` returns a sparse hit map. `KvCacheAffinityPolicy` first collects DP results for P/U available candidates: when the response contains at least one candidate instance, unreported instances are filled with zero hits; with remote weights enabled, filled with the tenant's largest instance-level global hits instead. With no data for any current candidate instance and no usable shared-pool root hits, it returns `None` and the caller falls back to `load_balance`.
The DP-entry-to-endpoint correspondence, single-endpoint folding, and global fallback rules are in [reading per-DP hits and medium summation](#per-dp-hits).

Requests shorter than the known `block_size` skip the query, using a zero-hit map for all candidates, still applying the hit-rate threshold.
When local tokenization failure returns empty token IDs, that also enters this fast path with a known positive block size.
Missing tenant data triggers the load-balance fallback; after 3 consecutive query exceptions, the client's query circuit breaks for 30 seconds.

The scoring quantity is the medium-weighted, prompt-length-truncated matching length, different from the protocol `matched_tokens`'s unweighted coverage.
`hit_rate_threshold=0` only disables the threshold; when greater than 0, the candidate's maximum weighted matching length / prompt length must strictly exceed the threshold.
Equal to the threshold or an empty prompt returns `[]`, indicating a normal policy fallback, not treated as a conductor query failure.
The threshold precedes `load_gated` filtering, so it is not a minimum hit-rate guarantee for the finally selected endpoint.
For example, a threshold of 0.5 with the candidate's maximum weighted hit rate exactly 0.5 falls back; with a threshold of 1, since the matching length is already truncated to `isl`, the threshold never passes. Medium weights (including enabled remote weights) participate in the threshold computation, so a non-zero raw coverage can still yield a zero weighted matching length.

### Initial Selection, CAS, and Reselection

The scheduling hot path is executed by the Inference Worker's `AsyncSchedulerClient.select_and_allocate()`,
with initial selection committed via the Rust shared memory `cas_add`, without per-request ALLOCATE RPCs to the Scheduler.

Initial selection uses the endpoint's current load: `unified` minimizes
`prefill_load_scale x prefill_cost + load_weight x endpoint_load`; `load_gated` first takes the N lowest-load ones,
then sorts by weighted matching length descending, load ascending. N is specified by `load_gate_topn`, using 2 when 0.

| Phase | `unified` | `load_gated` |
|------|-----------|--------------|
| Initial selection | Weighted sum of remaining prefill cost and endpoint load, taking the minimum | Take the N lowest by endpoint load, then sort by weighted matching length |
| Reselection after CAS conflict / candidate invalidation | Reuse all candidates' prefill costs, re-score with the new load | Keep at most 3 affinity candidates within the original filtered set, pick by the new load score; do not recompute the global N set |

Reselection calls `allocate_arbitration.py`, reusing `LoadBalancePolicy.calculate_endpoint_score()` for the load score:
`endpoint_load + endpoint_instance_score_weight x instance average load`, the instance weight defaulting to `0.05`.
Affinity initial selection uses only the endpoint load, so the two phases' scoring metrics are not fully identical.
The `scheduled.score` from the fast path is the load score of candidate validation and cannot always be taken as the unified composite score.

The accounting quantity of P/U affinity allocation is `max(0, isl - affinity_matched_tokens)`; the policy's `overlap_credit`, `prefill_load_scale`, and `load_weight` are not written directly into the ledger. Falling back to load balancing uses the demand load. Usage conditions, configuration, and acceptance are in the [affinity scheduling user guide](../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md).

## Related File Index

| File | Description |
|------|------|
| `motor/kv_conductor/src/indexer/mod.rs` | Top-level indexing, two-phase caching, and maintenance |
| `motor/kv_conductor/src/concurrent_tree.rs` | HBM concurrent Radix Tree |
| `motor/kv_conductor/src/lower_tier.rs` | CPU/Disk continuation-edge index |
| `motor/kv_conductor/src/registry.rs` | Worker registration lifecycle and subscriber management |
| `motor/kv_conductor/src/main.rs` | CLI, background maintenance, and HTTP service startup |
| `motor/kv_conductor/__init__.py` | Python package entry, `is_available()`, `start()` |
| `motor/kv_conductor/__main__.py` | `python -m motor.kv_conductor` entry |
| `build.sh` | Conditional compilation, `KV_CONDUCTOR_PREBUILT` supports prebuilt binaries |
| `setup.py` | Conditional `package_data`, packing binaries into the wheel as needed |
| `docs/en/user_guide/features/inference_scheduling/kvcache_affinity.md` | User deployment document |
| `motor/kv_conductor/README_en.md` | Feature overview |
