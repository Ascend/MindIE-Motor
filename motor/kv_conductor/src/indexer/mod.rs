// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Per-(model, tenant) radix tree indexer with per-medium block matching.
//!
//! Each `IndexerEntry` manages:
//!
//! - **HBM tree** (`hbm_tree`) — prefix-chain radix tree for NPU blocks.
//! - **CPU / Disk continuation indexes** (`cpu_tiers` / `disk_tiers`) —
//!   ``(parent_seq_hash, tokens_hash) → child`` edges (see `lower_tier`
//!   and `THIRD_PARTY_NOTICES.md`). CPU continues from the HBM
//!   breakpoint; Disk continues from ``max(HBM, CPU)`` (CPU preferred
//!   when it extends further). Root chains are walked unconditionally so
//!   longer lower-tier replicas are never hidden by shorter upstream hits.
//! - **offload_pool_state** — bidirectional offload/pool event matching
//!   (see [`OffloadPoolState`]). The `offload` side now also carries the
//!   originating `parent_hash` so that lower-tier continuation edges are
//!   correctly chained once the pool backend confirms placement.
//!
//! Query results report exclusive per-medium matched blocks and unweighted
//! coverage `matched_tokens` (sum of exclusive blocks × `block_size`).
//! Tier affinity weights are applied by the Coordinator scheduler.

use std::collections::HashMap;
use std::sync::Arc;

use dashmap::DashMap;
use parking_lot::RwLock;
use rustc_hash::FxHashMap;
use rustc_hash::FxHashSet;
use serde::Serialize;

use crate::concurrent_tree::{ConcurrentRadixTree, PrefixMatch, WorkerLookup};
use crate::error::KvConductorError;
use crate::hashing::compute_block_hash_for_seq;
use crate::identity::{CacheIdentity, IdentityConfig};
use crate::lower_tier::{ContiguousHit, GlobalWalkResult, LowerTierContinuation, LowerTierIndexer};
use crate::metrics::QueryObservation;
use crate::protocols::*;

mod root_identity;

/// TTL for stale pending pool entries (60 seconds).
const PENDING_TTL: std::time::Duration = std::time::Duration::from_secs(60);
/// TTL for retained `content` entries. Content must survive the CPU→Disk
/// migration window (CPU tier eviction before the Disk store event arrives),
/// so it is deliberately longer than [`PENDING_TTL`]; entries are cleared
/// once the window closes.
const CONTENT_TTL: std::time::Duration = std::time::Duration::from_secs(300);
const OFFLOAD_TTL: std::time::Duration = std::time::Duration::from_secs(600);

/// Retention limits for the asynchronous offload/pool matching caches.
#[derive(Debug, Clone)]
pub struct CacheMaintenanceConfig {
    pub pending_ttl: std::time::Duration,
    pub content_ttl: std::time::Duration,
    pub offload_ttl: std::time::Duration,
}

impl Default for CacheMaintenanceConfig {
    fn default() -> Self {
        Self {
            pending_ttl: PENDING_TTL,
            content_ttl: CONTENT_TTL,
            offload_ttl: OFFLOAD_TTL,
        }
    }
}

/// Per-DP absolute coverage ends (in blocks) on each storage medium.
#[derive(Debug, Clone, Copy, Default)]
struct MediumEnds {
    npu: u32,
    cpu: u32,
    disk: u32,
    /// Last sequence hash at the local CPU/Disk coverage end. The global walk
    /// resumes from here instead of re-walking the locally covered prefix.
    cpu_last: Option<SequenceBlockHash>,
    disk_last: Option<SequenceBlockHash>,
    /// Pool-global absolute coverage ends, ignoring worker ownership. These
    /// include blocks stored by other nodes of the same shared pool.
    cpu_global: u32,
    disk_global: u32,
    /// When global coverage is enabled (`include_global = true`), exact count
    /// of blocks owned locally by this DP inside the valid pool-global
    /// continuous prefix (`[npu, cpu_global)` for CPU; non-overlapping local
    /// contiguous Disk in `[npu, min(disk_end, disk_base))` plus locally owned
    /// Disk blocks in `[disk_base, disk_global)` for Disk). `None` when
    /// `include_global = false`.
    cpu_local_in_global: Option<u32>,
    disk_local_in_global: Option<u32>,
}

/// Tracks which walked chain won global coverage so local-in-global counts can
/// be derived without re-walking `LowerTierIndexer`.
enum GlobalChainSource {
    /// Local contiguous prefix already covers `[0, end_pos)`.
    LocalFull,
    /// A single global walk (from root or an HBM/upstream breakpoint).
    Walk(Arc<GlobalWalkResult>),
    /// Local contiguous prefix `[0, local_end)` followed by a global tail walk.
    LocalThenTail {
        local_end: usize,
        tail: Arc<GlobalWalkResult>,
    },
}

impl GlobalChainSource {
    /// Count blocks owned by `(instance_id, dp_rank)` in `[min_pos, max_pos)`.
    fn count_in_range(
        &self,
        instance_id: &str,
        dp_rank: DpRank,
        min_pos: usize,
        max_pos: usize,
    ) -> usize {
        if min_pos >= max_pos {
            return 0;
        }
        match self {
            Self::LocalFull => max_pos.saturating_sub(min_pos),
            Self::Walk(walk) => walk.count_in_range(instance_id, dp_rank, min_pos, max_pos),
            Self::LocalThenTail { local_end, tail } => {
                let prefix_end = (*local_end).min(max_pos);
                let prefix_local = prefix_end.saturating_sub(min_pos);
                let tail_start = (*local_end).max(min_pos);
                let tail_local = if tail_start < max_pos {
                    tail.count_in_range(instance_id, dp_rank, tail_start, max_pos)
                } else {
                    0
                };
                prefix_local.saturating_add(tail_local)
            }
        }
    }
}

/// Pool-root global coverage (blocks) shared by every DP.
///
/// Used as the Coordinator fallback for DPs that have no local entry in the
/// query response: such a DP has no HBM/local breakpoint, so its global
/// coverage is exactly the root walk.
#[derive(Debug, Clone, Copy, Default)]
struct PoolRootHits {
    cpu: u32,
    disk: u32,
}

/// Upstream-tier match breakpoint used to continue into the next lower tier.
#[derive(Debug, Clone)]
struct TierBreakpoint {
    instance_id: String,
    dp_rank: DpRank,
    /// Absolute index in the query hash sequence where the next tier starts.
    end_pos: usize,
    /// Sequence hash of the last matched upstream block.
    last_seq: SequenceBlockHash,
}

impl TierBreakpoint {
    /// Continue only onto the same engine DP.
    ///
    /// HBM vs CPU/Disk differ in `medium` / `backend_id`, so identity is
    /// `(instance_id, dp_rank)`. IpOnly replicas share the same CPU/Disk
    /// edges across ranks; without this check another DP would resume at
    /// this breakpoint and inflate exclusive `cpu_blocks` /
    /// `disk_blocks` via absolute `end_pos`.
    fn same_engine_dp(&self, worker: &WorkerKey) -> bool {
        worker.instance_id == self.instance_id && worker.dp_rank == self.dp_rank
    }
}

// ---------------------------------------------------------------------------
// Two-phase offload/pool matching protocol
// ---------------------------------------------------------------------------

/// Hash content shared by the timed offload and retained-content caches.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct BlockContent {
    pub(crate) tokens_hash: u64,
    pub(crate) parent_hash: Option<u64>,
}

/// Cached Phase-1 offload mapping: block content plus insertion time.
/// `BlockContent` carries `tokens_hash` plus the optional
/// `parent_hash` (the engine's immediately preceding block in the offload
/// chain, or the chain's original `parent_block_hash` for the first block).
///
/// Carrying `parent_hash` alongside `tokens_hash` allows Phase-2 confirmation
/// to insert this block as a continuation edge from the correct predecessor,
/// rather than always chaining from root.
#[derive(Debug, Clone)]
pub(crate) struct OffloadCacheEntry {
    pub(crate) content: BlockContent,
    pub(crate) inserted_at: std::time::Instant,
}

/// Confirmed content kept for a possible later pool medium (Disk promotion),
/// with insert time for TTL eviction ([`CONTENT_TTL`]).
///
/// Unlike unconfirmed `offload` entries, content survives lower-tier
/// removal so a Disk store event arriving after CPU eviction can still resolve
/// the mapping; the TTL bounds how long it lingers.
#[derive(Debug, Clone)]
pub(crate) struct ContentEntry {
    pub(crate) content: BlockContent,
    pub(crate) inserted_at: std::time::Instant,
}

/// A pool backend event waiting for its corresponding offload event.
///
/// Equality and hashing consider **only** the `worker` field — `inserted_at`
/// is excluded so that `FxHashSet` deduplication works correctly even when
/// the same pool event is delivered multiple times (ZMQ at-most-once).
#[derive(Debug, Clone)]
pub(crate) struct PendingPoolEvent {
    worker: WorkerKey,
    /// When this entry was inserted (for TTL-based eviction).
    inserted_at: std::time::Instant,
}

impl PartialEq for PendingPoolEvent {
    fn eq(&self, other: &Self) -> bool {
        self.worker == other.worker
    }
}
impl Eq for PendingPoolEvent {}

impl std::hash::Hash for PendingPoolEvent {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.worker.hash(state);
    }
}

/// Combined state for the two-phase offload/pool matching protocol.
///
/// **Invariant**: a `block_hash` is never in both `offload` and `content`.
/// After the first pool confirmation, the entry moves from `offload` into
/// `content` — always retained for a possible later Disk promotion (the
/// mapping is a copy of the tier data plus a bounded migration-window
/// residue; `content` is TTL-swept so memory stays bounded).
///
/// Lifecycle:
/// - `offload`: unconfirmed engine offloads. TTL-bounded so a lost pool
///   confirmation/removal event cannot grow memory indefinitely; also cleared
///   eagerly on match or explicit removal.
/// - `content`: confirmed `(tokens_hash, parent_hash)` kept for a later pool
///   medium. **TTL-evicted** ([`CONTENT_TTL`]) — it must survive lower-tier
///   removal so a Disk store arriving after CPU eviction still resolves, and
///   the TTL bounds how long a block that never reaches Disk lingers.
/// - `pending_pool`: pool-first arrivals, TTL [`PENDING_TTL`].
///
/// Uses a single `RwLock` so that cross-cache operations are atomic without
/// lock-ordering deadlock risk.
#[derive(Debug, Default)]
pub(crate) struct OffloadPoolState {
    /// `block_hash → OffloadCacheEntry`: offload events waiting for the
    /// **first** pool confirmation. Swept with the configured offload TTL.
    pub(crate) offload: FxHashMap<u64, OffloadCacheEntry>,
    /// `block_hash → ContentEntry`: retained after the first lower-tier
    /// insert (always, see struct docs). Swept with [`CONTENT_TTL`].
    pub(crate) content: FxHashMap<u64, ContentEntry>,
    /// `block_hash → workers`: pool events waiting for offload `tokens_hash`.
    /// Values are `FxHashSet` to deduplicate repeated deliveries.
    pub(crate) pending_pool: FxHashMap<u64, FxHashSet<PendingPoolEvent>>,
}

/// Key identifying a unique indexer instance: (model_name, tenant_id).
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct IndexerKey {
    pub model_name: String,
    pub tenant_id: String,
}

/// An indexer entry for one (model, tenant) pair.
pub struct IndexerEntry {
    /// HBM prefix-chain radix tree (NPU workers).
    pub hbm_tree: Arc<ConcurrentRadixTree>,
    /// HBM per-worker reverse lookups: WorkerKey → WorkerLookup.
    pub lookups: Arc<RwLock<FxHashMap<WorkerKey, WorkerLookup>>>,

    /// CPU continuation-edge index.
    pub cpu_tiers: Arc<LowerTierIndexer>,
    /// Disk continuation-edge index.
    pub disk_tiers: Arc<LowerTierIndexer>,

    /// Bidirectional offload/pool event matching state.
    /// See [`OffloadPoolState`] for the invariant.
    pub(crate) offload_pool_state: Arc<RwLock<OffloadPoolState>>,

    maintenance: CacheMaintenanceConfig,
    identity_state: RwLock<root_identity::RootIdentityState>,
}

impl Default for IndexerEntry {
    fn default() -> Self {
        Self::new()
    }
}

impl IndexerEntry {
    pub fn new() -> Self {
        Self::with_config(CacheMaintenanceConfig::default())
    }

    pub fn with_config(maintenance: CacheMaintenanceConfig) -> Self {
        Self {
            hbm_tree: Arc::new(ConcurrentRadixTree::new()),
            lookups: Arc::new(RwLock::new(FxHashMap::default())),
            cpu_tiers: Arc::new(LowerTierIndexer::new()),
            disk_tiers: Arc::new(LowerTierIndexer::new()),
            offload_pool_state: Arc::new(RwLock::new(OffloadPoolState::default())),
            maintenance,
            identity_state: RwLock::new(root_identity::RootIdentityState::default()),
        }
    }

    // -----------------------------------------------------------------------
    // Query
    // -----------------------------------------------------------------------

    pub fn find_matches(&self, token_ids: &[i64], block_size: u32) -> OverlapBlocks {
        let t_hash = std::time::Instant::now();
        let block_hashes = compute_block_hash_for_seq(token_ids, block_size);
        let hash_us = t_hash.elapsed().as_micros();

        let overlap = self.find_matches_by_hash(&block_hashes);

        tracing::debug!(
            num_tokens = token_ids.len(),
            block_size,
            num_hashes = block_hashes.len(),
            hash_us,
            matched_workers = overlap.blocks.len(),
            "hash_computed"
        );
        overlap
    }

    pub fn find_matches_by_hash(&self, block_hashes: &[LocalBlockHash]) -> OverlapBlocks {
        // Diagnostic API returns only local overlap; do not pay for the global
        // walk when the default service mode has it disabled.
        self.find_matches_with_coverage(block_hashes, false, None).0
    }

    /// Query with per-DP absolute coverage ends per medium (in blocks).
    ///
    /// Matching still records per-worker segment lengths in `OverlapBlocks`
    /// (for diagnostics / unit tests). Response assembly uses `MediumEnds`
    /// absolute ends, then exclusive-partitions them into `*_blocks`.
    fn find_matches_with_coverage(
        &self,
        block_hashes: &[LocalBlockHash],
        include_global: bool,
        mut obs: Option<&mut QueryObservation>,
    ) -> (
        OverlapBlocks,
        FxHashMap<(String, DpRank), MediumEnds>,
        PoolRootHits,
    ) {
        let mut overlap = OverlapBlocks::default();
        let mut medium_ends: FxHashMap<(String, DpRank), MediumEnds> = FxHashMap::default();

        // 1) HBM prefix match.
        let t_hbm = std::time::Instant::now();
        let hbm: FxHashMap<WorkerKey, PrefixMatch> =
            self.hbm_tree.find_matches_detailed(block_hashes);
        if let Some(o) = obs.as_mut() {
            o.hbm_secs = t_hbm.elapsed().as_secs_f64();
        }
        for (worker, m) in &hbm {
            if m.depth == 0 {
                continue;
            }
            overlap.add_blocks(worker.clone(), m.depth);
            Self::note_medium_end(
                &mut medium_ends,
                &worker.instance_id,
                worker.dp_rank,
                StorageMedium::Npu,
                m.depth,
                m.last_seq_hash,
            );
        }

        // Breakpoints need last_seq_hash for continuation.
        let hbm_breaks: Vec<TierBreakpoint> = hbm
            .iter()
            .filter(|(_, m)| m.depth > 0)
            .filter_map(|(w, m)| {
                Some(TierBreakpoint {
                    instance_id: w.instance_id.clone(),
                    dp_rank: w.dp_rank,
                    end_pos: m.depth as usize,
                    last_seq: m.last_seq_hash?,
                })
            })
            .collect();

        // 2) CPU: continue from HBM breakpoints on the same
        //    (instance_id, dp_rank); root walk runs for every worker owning
        //    the first edge so longer lower-tier replicas are never hidden
        //    by a shorter upstream hit.
        let t_cpu = std::time::Instant::now();
        let cpu_hits = self.lower_tier_lookup(
            block_hashes,
            &hbm_breaks,
            &self.cpu_tiers,
            &mut overlap,
            &mut medium_ends,
        );
        if let Some(o) = obs.as_mut() {
            o.cpu_local_secs = t_cpu.elapsed().as_secs_f64();
        }

        let cpu_breaks: Vec<TierBreakpoint> = cpu_hits
            .iter()
            .filter(|(_, h)| h.count > 0)
            .filter_map(|(w, h)| {
                Some(TierBreakpoint {
                    instance_id: w.instance_id.clone(),
                    dp_rank: w.dp_rank,
                    end_pos: h.end_pos(),
                    last_seq: h.last_matched_hash?,
                })
            })
            .collect();

        // 3) Disk: continue from max(HBM, CPU) per DP (CPU wins when it
        //    extends further — matches vLLM lookup: CPU then Disk after NPU).
        let disk_breaks = Self::merge_tier_breakpoints(&hbm_breaks, &cpu_breaks);
        let t_disk = std::time::Instant::now();
        self.lower_tier_lookup(
            block_hashes,
            &disk_breaks,
            &self.disk_tiers,
            &mut overlap,
            &mut medium_ends,
        );
        if let Some(o) = obs.as_mut() {
            o.disk_local_secs = t_disk.elapsed().as_secs_f64();
        }

        let t_global = std::time::Instant::now();
        let pool_roots = if include_global {
            self.annotate_global_coverage(block_hashes, &hbm_breaks, &mut medium_ends)
        } else {
            PoolRootHits::default()
        };
        if let Some(o) = obs.as_mut() {
            o.global_secs = t_global.elapsed().as_secs_f64();
        }
        (overlap, medium_ends, pool_roots)
    }

    /// Annotate per-DP pool-global coverage and return the root-only hits.
    ///
    /// Local matching requires the querying DP to own every block. The global
    /// view drops that requirement: an edge exists while *any* worker still
    /// holds the block, which is exactly the shared-pool reachability the
    /// engine's store connector sees. Per-DP continuation still starts from
    /// that DP's HBM/CPU/local-Disk breakpoint, so a DP with a shorter local
    /// prefix cannot borrow another DP's later breakpoint.
    ///
    /// The global walk resumes from the local coverage end whenever possible
    /// (tail seeding): the locally covered prefix is already known, so only
    /// the part beyond it is walked globally.
    fn annotate_global_coverage(
        &self,
        block_hashes: &[LocalBlockHash],
        hbm_breaks: &[TierBreakpoint],
        medium_ends: &mut FxHashMap<(String, DpRank), MediumEnds>,
    ) -> PoolRootHits {
        let len = block_hashes.len();
        let mut cpu_walker = self.cpu_tiers.global_walker(block_hashes);
        let cpu_root_walk = cpu_walker.root();
        let cpu_root = cpu_root_walk.hit;
        let mut disk_walker = self.disk_tiers.global_walker(block_hashes);
        let disk_root_walk = disk_walker.root();
        let mut disk_root_win = Arc::clone(&disk_root_walk);
        if let Some((pos, hash)) = Self::hit_start(&cpu_root) {
            if Self::should_walk_seed(&disk_root_win.hit, pos, hash) {
                let tail = disk_walker.tail(pos, hash);
                if tail.hit.count > 0 && tail.hit.end_pos() >= disk_root_win.hit.end_pos() {
                    disk_root_win = tail;
                }
            }
        }
        let disk_root = disk_root_win.hit;
        let pool_roots = PoolRootHits {
            cpu: cpu_root.end_pos() as u32,
            disk: disk_root.end_pos().saturating_sub(cpu_root.end_pos()) as u32,
        };

        // Ensure every DP that owns at least one effective block along the
        // winning root-accessible global CPU/Disk prefix has an entry in
        // `medium_ends`, even when block 0 landed on another node (common under
        // multi-node random placement). Skip shadowed Disk owners whose
        // positions all fall below `cpu_root.end_pos()` so zero-local-hit DPs
        // are never spuriously emitted into `QueryResponse`.
        let missing_owners: Vec<(String, DpRank)> = {
            let mut seen: FxHashSet<(&str, DpRank)> = medium_ends
                .keys()
                .map(|(iid, dp)| (iid.as_str(), *dp))
                .collect();
            let mut missing = Vec::new();
            cpu_root_walk.for_each_owner_from(0, |iid, dp| {
                if seen.insert((iid, dp)) {
                    missing.push((iid.to_string(), dp));
                }
            });
            disk_root_win.for_each_owner_from(cpu_root.end_pos(), |iid, dp| {
                if seen.insert((iid, dp)) {
                    missing.push((iid.to_string(), dp));
                }
            });
            missing
        };
        for key in missing_owners {
            medium_ends.insert(key, MediumEnds::default());
        }

        let mut hbm_break_map: FxHashMap<(&str, DpRank), &TierBreakpoint> = FxHashMap::default();
        for b in hbm_breaks {
            let key = (b.instance_id.as_str(), b.dp_rank);
            match hbm_break_map.get(&key) {
                // Duplicate HBM workers for the same DP are possible via
                // per-event backend IDs; keep the farthest breakpoint and
                // retain the existing hash on ties.
                Some(existing) if existing.end_pos >= b.end_pos => {}
                _ => {
                    hbm_break_map.insert(key, b);
                }
            }
        }

        for ((instance_id, dp_rank), ends) in medium_ends.iter_mut() {
            let hbm_break = hbm_break_map
                .get(&(instance_id.as_str(), *dp_rank))
                .copied();
            let npu = ends.npu as usize;

            // CPU: local full coverage wins; otherwise resume globally from
            // the local end, and from the HBM breakpoint when it is farther.
            let (mut cpu_global, mut cpu_source) = if ends.cpu as usize >= len {
                (
                    Self::full_hit(len, ends.cpu_last),
                    GlobalChainSource::LocalFull,
                )
            } else {
                (
                    cpu_root,
                    GlobalChainSource::Walk(Arc::clone(&cpu_root_walk)),
                )
            };
            if cpu_global.end_pos() < len {
                if let Some(last) = ends.cpu_last {
                    let pos = ends.cpu as usize;
                    if Self::should_walk_seed(&cpu_global, pos, last) {
                        let tail = cpu_walker.tail(pos, last);
                        if tail.hit.count > 0 && tail.hit.end_pos() >= cpu_global.end_pos() {
                            cpu_global = tail.hit;
                            cpu_source = GlobalChainSource::LocalThenTail {
                                local_end: pos,
                                tail,
                            };
                        }
                    }
                }
                if cpu_global.end_pos() < len {
                    if let Some(b) = hbm_break {
                        if Self::should_walk_seed(&cpu_global, b.end_pos, b.last_seq) {
                            let tail = cpu_walker.tail(b.end_pos, b.last_seq);
                            if tail.hit.count > 0 && tail.hit.end_pos() >= cpu_global.end_pos() {
                                cpu_global = tail.hit;
                                cpu_source = GlobalChainSource::Walk(tail);
                            }
                        }
                    }
                }
            }
            // The global view is a superset of the local view; a snapshot
            // change or a missed seed must not report less than the local end.
            if (ends.cpu as usize) > cpu_global.end_pos() {
                cpu_global = Self::prefix_hit(ends.cpu as usize, ends.cpu_last);
                cpu_source = GlobalChainSource::LocalFull;
            }
            let cpu_end_pos = cpu_global.end_pos();
            ends.cpu_global = cpu_end_pos as u32;

            let raw_cpu_local = cpu_source.count_in_range(instance_id, *dp_rank, npu, cpu_end_pos);
            let cpu_global_hit = cpu_end_pos.saturating_sub(npu);
            let cpu_local = raw_cpu_local
                .max((ends.cpu as usize).saturating_sub(npu))
                .min(cpu_global_hit);
            ends.cpu_local_in_global = Some(cpu_local as u32);

            // Disk: local/root full coverage wins; otherwise resume from the
            // farthest of HBM, global CPU, and local Disk.
            let disk_base = npu.max(cpu_end_pos);
            let (mut disk_global, mut disk_source) = if cpu_end_pos >= len {
                (
                    Self::full_hit(len, ends.disk_last.or(disk_root.last_matched_hash)),
                    GlobalChainSource::Walk(Arc::clone(&disk_root_win)),
                )
            } else if ends.disk as usize >= len {
                (
                    Self::full_hit(len, ends.disk_last),
                    GlobalChainSource::LocalFull,
                )
            } else if disk_root.end_pos() >= len {
                (
                    Self::full_hit(len, disk_root.last_matched_hash),
                    GlobalChainSource::Walk(Arc::clone(&disk_root_win)),
                )
            } else {
                (
                    disk_root,
                    GlobalChainSource::Walk(Arc::clone(&disk_root_win)),
                )
            };
            if disk_global.end_pos() < len {
                if let Some((pos, hash)) =
                    Self::disk_global_start(hbm_break, &cpu_global, ends.disk, ends.disk_last)
                {
                    if Self::should_walk_seed(&disk_global, pos, hash) {
                        let tail = disk_walker.tail(pos, hash);
                        if tail.hit.count > 0 && tail.hit.end_pos() >= disk_global.end_pos() {
                            disk_global = tail.hit;
                            let seeded_from_local_disk = pos == ends.disk as usize
                                && ends.disk_last == Some(hash)
                                && pos > disk_base;
                            disk_source = if seeded_from_local_disk {
                                GlobalChainSource::LocalThenTail {
                                    local_end: pos,
                                    tail,
                                }
                            } else {
                                GlobalChainSource::Walk(tail)
                            };
                        }
                    }
                }
            }
            // Same floor as CPU: local Disk coverage is always reachable.
            if (ends.disk as usize) > disk_global.end_pos() {
                disk_global = Self::prefix_hit(ends.disk as usize, ends.disk_last);
                disk_source = GlobalChainSource::LocalFull;
            }
            let disk_end_pos = disk_global.end_pos();
            ends.disk_global = disk_end_pos as u32;

            let raw_disk_local =
                disk_source.count_in_range(instance_id, *dp_rank, disk_base, disk_end_pos);
            let disk_global_hit = disk_end_pos.saturating_sub(disk_base);
            // Local contiguous Disk coverage sitting below `disk_base` (under
            // remote global CPU, in `[npu, min(ends.disk, disk_base))`) remains
            // locally reachable on this node for any block not already covered
            // by local CPU within that exact sub-range.
            let local_disk_cap = (ends.disk as usize).min(disk_base);
            let cpu_in_local_disk = cpu_source
                .count_in_range(instance_id, *dp_rank, npu, local_disk_cap)
                .max((ends.cpu as usize).min(local_disk_cap).saturating_sub(npu))
                .min(local_disk_cap.saturating_sub(npu));
            let local_disk_under_cpu = local_disk_cap
                .saturating_sub(npu)
                .saturating_sub(cpu_in_local_disk);
            let disk_local =
                local_disk_under_cpu.saturating_add(raw_disk_local.min(disk_global_hit));
            ends.disk_local_in_global = Some(disk_local as u32);
        }

        pool_roots
    }

    fn prefix_hit(end: usize, last: Option<SequenceBlockHash>) -> ContiguousHit {
        ContiguousHit {
            count: end,
            start_pos: 0,
            last_matched_hash: last,
        }
    }

    fn full_hit(len: usize, last: Option<SequenceBlockHash>) -> ContiguousHit {
        Self::prefix_hit(len, last)
    }

    fn hit_start(hit: &ContiguousHit) -> Option<(usize, SequenceBlockHash)> {
        hit.last_matched_hash.map(|hash| (hit.end_pos(), hash))
    }

    /// Walk a seed when it is beyond the baseline, or when it ends at the same
    /// position but from a different chain hash. Equal-position chains are
    /// possible in legacy identity mode (token-only local hashes vs engine
    /// sequence hashes with extra keys); callers still reject a zero-count walk.
    fn should_walk_seed(baseline: &ContiguousHit, pos: usize, hash: SequenceBlockHash) -> bool {
        match pos.cmp(&baseline.end_pos()) {
            std::cmp::Ordering::Greater => true,
            std::cmp::Ordering::Less => false,
            std::cmp::Ordering::Equal => baseline.last_matched_hash != Some(hash),
        }
    }

    fn disk_global_start(
        hbm_break: Option<&TierBreakpoint>,
        cpu_global: &ContiguousHit,
        disk_end: u32,
        disk_last: Option<SequenceBlockHash>,
    ) -> Option<(usize, SequenceBlockHash)> {
        let mut best: Option<(usize, SequenceBlockHash)> = None;
        let mut consider = |pos: usize, hash: SequenceBlockHash| {
            if best.is_none_or(|(best_pos, _)| pos >= best_pos) {
                best = Some((pos, hash));
            }
        };
        if let Some(b) = hbm_break {
            consider(b.end_pos, b.last_seq);
        }
        if let Some(hash) = cpu_global.last_matched_hash {
            // CPU wins ties over HBM, matching merge_tier_breakpoints.
            consider(cpu_global.end_pos(), hash);
        }
        if let Some(hash) = disk_last {
            // Local Disk wins ties: it is the chain this tier already walked.
            consider(disk_end as usize, hash);
        }
        best
    }

    #[inline]
    fn note_medium_end(
        medium_ends: &mut FxHashMap<(String, DpRank), MediumEnds>,
        instance_id: &str,
        dp_rank: DpRank,
        medium: StorageMedium,
        end: u32,
        last: Option<SequenceBlockHash>,
    ) {
        let entry = medium_ends
            .entry((instance_id.to_string(), dp_rank))
            .or_default();
        match medium {
            StorageMedium::Npu | StorageMedium::Unknown => {
                entry.npu = entry.npu.max(end);
            }
            StorageMedium::Cpu => {
                if end > entry.cpu {
                    entry.cpu = end;
                    entry.cpu_last = last;
                }
            }
            StorageMedium::Disk => {
                if end > entry.disk {
                    entry.disk = end;
                    entry.disk_last = last;
                }
            }
        }
    }

    /// Per `(instance_id, dp_rank)`, keep the farther breakpoint.
    ///
    /// `preferred` (CPU) overwrites `fallback` (HBM) when ``end_pos`` is
    /// greater or equal — so Disk resumes after the longest upstream prefix.
    fn merge_tier_breakpoints(
        fallback: &[TierBreakpoint],
        preferred: &[TierBreakpoint],
    ) -> Vec<TierBreakpoint> {
        let mut best: HashMap<(String, DpRank), TierBreakpoint> = HashMap::new();
        for b in fallback {
            let key = (b.instance_id.clone(), b.dp_rank);
            match best.get(&key) {
                // Duplicate HBM workers for one DP: keep the farthest.
                Some(existing) if existing.end_pos >= b.end_pos => {}
                _ => {
                    best.insert(key, b.clone());
                }
            }
        }

        // Collapse duplicate CPU breakpoints per DP first, keeping the
        // farthest (and the first hash on ties), then let CPU win ties
        // against HBM.
        let mut cpu_best: HashMap<(String, DpRank), TierBreakpoint> = HashMap::new();
        for b in preferred {
            let key = (b.instance_id.clone(), b.dp_rank);
            match cpu_best.get(&key) {
                Some(existing) if existing.end_pos >= b.end_pos => {}
                _ => {
                    cpu_best.insert(key, b.clone());
                }
            }
        }
        for (key, b) in cpu_best {
            match best.get(&key) {
                Some(existing) if existing.end_pos > b.end_pos => {}
                _ => {
                    best.insert(key, b);
                }
            }
        }
        best.into_values().collect()
    }

    /// Build continuations and count contiguous lower-tier hits.
    ///
    /// - Root walks run for **every** worker owning the first edge so a
    ///   longer replica on this tier is never hidden by an upstream
    ///   (possibly shorter) hit.
    /// - Continuation starts from each upstream ``TierBreakpoint``, but only
    ///   for workers on the same ``(instance_id, dp_rank)``. A worker may
    ///   hold several candidates (root + breakpoints), and the one with
    ///   the farthest absolute end wins inside
    ///   [`LowerTierIndexer::query_contiguous_hits`].
    fn lower_tier_lookup(
        &self,
        block_hashes: &[LocalBlockHash],
        upstream_breaks: &[TierBreakpoint],
        tiers: &LowerTierIndexer,
        overlap: &mut OverlapBlocks,
        medium_ends: &mut FxHashMap<(String, DpRank), MediumEnds>,
    ) -> FxHashMap<WorkerKey, ContiguousHit> {
        if block_hashes.is_empty() {
            return FxHashMap::default();
        }

        // Root walk: one chain pass with an active-owner intersection, so a
        // longer replica on this tier is never hidden by a shorter upstream
        // hit and each block is looked up once instead of once per owner.
        let mut hits = tiers.query_root_hits(block_hashes);

        // Continue from each upstream breakpoint (candidate list — the walk
        // keeps the farthest end per worker). Only the same engine DP may
        // inherit the breakpoint; root walks stay unfiltered.
        let mut continuations: FxHashMap<WorkerKey, Vec<LowerTierContinuation>> =
            FxHashMap::default();
        for b in upstream_breaks {
            if b.end_pos >= block_hashes.len() {
                continue;
            }
            for w in tiers.edge_owners(Some(b.last_seq), block_hashes[b.end_pos]) {
                if !b.same_engine_dp(&w) {
                    continue;
                }
                // A root walk that already covers the whole query cannot be
                // improved by a later breakpoint.
                if hits
                    .get(&w)
                    .is_some_and(|h| h.end_pos() >= block_hashes.len())
                {
                    continue;
                }
                continuations
                    .entry(w)
                    .or_default()
                    .push(LowerTierContinuation::new(b.end_pos, b.last_seq));
            }
        }

        if !continuations.is_empty() {
            let bp_hits = tiers.query_contiguous_hits(block_hashes, &continuations);
            for (worker, hit) in bp_hits {
                // An edge can disappear between owner lookup and the walk; a
                // zero-match breakpoint must not displace a valid root hit.
                if hit.count == 0 {
                    continue;
                }
                match hits.get(&worker) {
                    // Ties prefer the breakpoint candidate, matching the
                    // previous "later candidate wins" order.
                    Some(existing) if existing.end_pos() > hit.end_pos() => {}
                    _ => {
                        hits.insert(worker, hit);
                    }
                }
            }
        }

        for (worker, hit) in &hits {
            if hit.count > 0 {
                overlap.add_blocks(worker.clone(), hit.count as u32);
                Self::note_medium_end(
                    medium_ends,
                    &worker.instance_id,
                    worker.dp_rank,
                    worker.medium,
                    hit.end_pos() as u32,
                    hit.last_matched_hash,
                );
            }
        }
        hits
    }

    // -----------------------------------------------------------------------
    // Offload/pool bidirectional matching
    // -----------------------------------------------------------------------

    /// Ingest offload blocks from vLLM non-HBM events.
    ///
    /// Each triple is `(block_hash, tokens_hash, parent_hash)` where
    /// `parent_hash` is the immediately preceding engine `block_hash` in
    /// this offload chain (or the chain's original `parent_block_hash` for
    /// the first block).  Checks whether there are pending pool backend
    /// events waiting for each block.  Matched entries are removed from
    /// `pending_pool` and returned (grouped by worker). Content is retained
    /// (always retained; TTL-swept via [`CONTENT_TTL`]). Unmatched
    /// entries are cached in `offload`.
    pub fn ingest_offload_blocks(
        &self,
        triples: &[(u64, u64, Option<u64>)],
    ) -> HashMap<WorkerKey, Vec<(Option<u64>, KvCacheStoredBlockData)>> {
        let matched = {
            let mut state = self.offload_pool_state.write();
            let mut matched: HashMap<WorkerKey, Vec<(Option<u64>, KvCacheStoredBlockData)>> =
                HashMap::new();

            for &(block_hash, tokens_hash, parent_hash) in triples {
                let cache_entry = OffloadCacheEntry {
                    content: BlockContent {
                        tokens_hash,
                        parent_hash,
                    },
                    inserted_at: std::time::Instant::now(),
                };
                if let Some(pending) = state.pending_pool.remove(&block_hash) {
                    state.content.insert(
                        block_hash,
                        ContentEntry {
                            content: cache_entry.content,
                            inserted_at: std::time::Instant::now(),
                        },
                    );
                    state.offload.remove(&block_hash);
                    for pending_entry in pending {
                        matched.entry(pending_entry.worker).or_default().push((
                            parent_hash,
                            KvCacheStoredBlockData {
                                block_hash,
                                tokens_hash,
                            },
                        ));
                    }
                } else if let Some(existing) = state.content.get_mut(&block_hash) {
                    // Already confirmed previously (e.g. another node re-offloaded
                    // the same block hash). Refresh content in-place instead of
                    // demoting back into `offload`: preserves `offload ∩ content = ∅`,
                    // keeps CPU->Disk migration alive across `CONTENT_TTL`, and
                    // ensures an eviction on one node cannot wipe metadata needed
                    // by another node's in-flight `pool_stored`.
                    existing.content = cache_entry.content;
                    existing.inserted_at = std::time::Instant::now();
                } else {
                    state.offload.insert(block_hash, cache_entry);
                }
            }
            matched
        };
        matched
    }

    /// Resolve `(parent_hash, tokens_hash)` from offload / retained content.
    ///
    /// When taking from `offload`, the mapping is moved into `content` (with a
    /// fresh [`CONTENT_TTL`] window) so a later pool medium can reuse it. Tier
    /// lookups happen outside this lock in [`Self::ingest_pool_blocks`].
    fn resolve_pool_content(
        &self,
        state: &mut OffloadPoolState,
        block_hash: u64,
    ) -> Option<(Option<u64>, u64)> {
        if let Some(cached) = state.offload.remove(&block_hash) {
            state.content.insert(
                block_hash,
                ContentEntry {
                    content: cached.content,
                    inserted_at: std::time::Instant::now(),
                },
            );
            return Some((cached.content.parent_hash, cached.content.tokens_hash));
        }
        if let Some(cached) = state.content.get(&block_hash) {
            return Some((cached.content.parent_hash, cached.content.tokens_hash));
        }
        None
    }

    /// Ingest pool backend blocks from Mooncake / YuanRong stored events.
    ///
    /// For each `block_hash`, resolves `(tokens_hash, parent_hash)` from the
    /// offload cache, retained content map, or an already-indexed lower tier.
    /// Unmatched entries are queued in `pending_pool`.
    pub fn ingest_pool_blocks(
        &self,
        block_hashes: &[u64],
        worker: &WorkerKey,
    ) -> Vec<(Option<u64>, KvCacheStoredBlockData)> {
        let mut matched = Vec::with_capacity(block_hashes.len());
        let mut need_tier_lookup = Vec::new();

        {
            let mut state = self.offload_pool_state.write();
            for &bh in block_hashes {
                if let Some((parent_hash, tokens_hash)) = self.resolve_pool_content(&mut state, bh)
                {
                    matched.push((
                        parent_hash,
                        KvCacheStoredBlockData {
                            block_hash: bh,
                            tokens_hash,
                        },
                    ));
                } else {
                    need_tier_lookup.push(bh);
                }
            }
        } // release offload_pool_state before touching tier locks

        for &bh in &need_tier_lookup {
            if let Some((parent, tokens)) = self
                .cpu_tiers
                .lookup_block(bh)
                .or_else(|| self.disk_tiers.lookup_block(bh))
            {
                let mut state = self.offload_pool_state.write();
                state.content.insert(
                    bh,
                    ContentEntry {
                        content: BlockContent {
                            tokens_hash: tokens,
                            parent_hash: parent,
                        },
                        inserted_at: std::time::Instant::now(),
                    },
                );
                matched.push((
                    parent,
                    KvCacheStoredBlockData {
                        block_hash: bh,
                        tokens_hash: tokens,
                    },
                ));
            } else {
                let mut state = self.offload_pool_state.write();
                state
                    .pending_pool
                    .entry(bh)
                    .or_default()
                    .insert(PendingPoolEvent {
                        worker: worker.clone(),
                        inserted_at: std::time::Instant::now(),
                    });
            }
        }

        matched
    }

    /// Evict blocks from pending caches (for removal events).
    ///
    /// Returns `block_hashes` that need lower-tier / tree removal — already
    /// confirmed into a tier, unconfirmed `offload` entries (tier removal is
    /// an O(1) no-op if never stored, while guarding against ghosts after
    /// `CONTENT_TTL` expiry + re-offload), or entries with no matching pending
    /// state for this worker. `pending_pool`-only entries (where `content` has
    /// no confirmed record) are dropped without tier removal. Retained
    /// `content` is left for the migration window (bounded by [`CONTENT_TTL`])
    /// and may resolve a later Disk store or another node's pool confirmation.
    pub fn evict_pending_blocks(&self, block_hashes: &[u64], worker: &WorkerKey) -> Vec<u64> {
        // HBM evictions only affect `hbm_tree` and must never wipe in-flight
        // lower-tier offload metadata or skip tree removal when an offload
        // confirmation is still in flight.
        if matches!(worker.medium, StorageMedium::Npu | StorageMedium::Unknown) {
            return block_hashes.to_vec();
        }

        let mut state = self.offload_pool_state.write();
        let mut need_tree_removal = Vec::new();

        for &bh in block_hashes {
            // Unconfirmed offload — remove pending offload entry, and still
            // allow tier removal (an O(1) no-op if never stored, while
            // preventing ghost entries on multi-DP nodes when a previously
            // confirmed block is re-offloaded and then evicted).
            if state.offload.remove(&bh).is_some() {
                state.content.remove(&bh);
                need_tree_removal.push(bh);
                continue;
            }
            // Pool-first pending for this worker — may or may not be in a tier.
            if let Some(entries) = state.pending_pool.get_mut(&bh) {
                let before = entries.len();
                entries.retain(|e| e.worker != *worker);
                if entries.len() != before {
                    if entries.is_empty() {
                        state.pending_pool.remove(&bh);
                    }
                    // Content means another medium already confirmed this hash.
                    if state.content.contains_key(&bh) {
                        need_tree_removal.push(bh);
                    }
                    continue;
                }
            }
            // Already confirmed (or unknown) — remove from the tier.
            need_tree_removal.push(bh);
        }
        need_tree_removal
    }

    /// Remove all pending entries for a worker from `pending_pool`.
    ///
    /// Called on worker disconnect / Cleared events.  Returns the number of
    /// block hashes whose `pending_pool` entries were fully cleared.
    ///
    /// Note: `offload` / `content` have no per-worker association. Content is
    /// TTL-evicted by periodic maintenance; it is
    /// kept across tier clears so a later Disk store can still promote the
    /// block. Unconfirmed `offload` entries are TTL-bounded and are also
    /// cleared on match, removal, or pool confirmation.
    pub fn remove_pending_worker(&self, worker: &WorkerKey) -> usize {
        let mut state = self.offload_pool_state.write();
        let mut removed = 0usize;

        state.pending_pool.retain(|_, entries| {
            entries.retain(|e| e.worker != *worker);
            if entries.is_empty() {
                removed += 1;
                false // remove the hash key entirely
            } else {
                true
            }
        });
        removed
    }

    /// Total pending + retained content entries (for diagnostics).
    pub fn pending_count(&self) -> usize {
        let state = self.offload_pool_state.read();
        state.offload.len() + state.pending_pool.len() + state.content.len()
    }

    /// Sweep stale matching-cache entries that exceed
    /// their TTLs, returning the total number of entries evicted.
    ///
    /// `content` uses a longer TTL because it must survive lower-tier removal
    /// during the CPU→Disk migration window.
    pub fn sweep_stale_caches(
        &self,
        pending_ttl: std::time::Duration,
        content_ttl: std::time::Duration,
        offload_ttl: std::time::Duration,
    ) -> usize {
        let mut state = self.offload_pool_state.write();
        let mut pruned = 0usize;
        let now = std::time::Instant::now();

        let before_offload = state.offload.len();
        state
            .offload
            .retain(|_, e| now.duration_since(e.inserted_at) < offload_ttl);
        pruned += before_offload - state.offload.len();

        let before_content = state.content.len();
        state
            .content
            .retain(|_bh, e| now.duration_since(e.inserted_at) < content_ttl);
        pruned += before_content - state.content.len();

        let before_pending = state.pending_pool.len();
        state.pending_pool.retain(|_bh, entries| {
            entries.retain(|e| {
                let keep = now.duration_since(e.inserted_at) < pending_ttl;
                if !keep {
                    pruned += 1;
                }
                keep
            });
            !entries.is_empty()
        });
        let expired_pending = before_pending - state.pending_pool.len();
        if expired_pending > 0 {
            tracing::debug!(
                expired = expired_pending,
                pending_ttl_secs = pending_ttl.as_secs(),
                "kv_event pending_expired"
            );
        }

        if pruned > 0 {
            tracing::debug!(
                pruned,
                remaining_offload = state.offload.len(),
                remaining_content = state.content.len(),
                remaining_pending_keys = state.pending_pool.len(),
                "swept stale offload/content/pending pool entries"
            );
        }

        pruned
    }

    /// Run one complete maintenance pass for this model/tenant index.
    pub fn maintenance(&self) -> usize {
        let mut identity_state = self.identity_state.write();
        let mut pruned = self.sweep_stale_caches(
            self.maintenance.pending_ttl,
            self.maintenance.content_ttl,
            self.maintenance.offload_ttl,
        );
        pruned += self.hbm_tree.sweep_stale_nodes();
        self.prune_identity_state(&mut identity_state);
        pruned
    }

    // -----------------------------------------------------------------------
    // Event application
    // -----------------------------------------------------------------------

    /// Apply a KV cache event for a specific worker, dispatching to the
    /// correct data structure based on storage medium.
    pub fn apply_event(
        &self,
        worker: &WorkerKey,
        event: &KvCacheEventData,
    ) -> Result<(), KvConductorError> {
        match event {
            KvCacheEventData::Stored(store_data) => {
                match worker.medium {
                    StorageMedium::Npu | StorageMedium::Unknown => {
                        // HBM: prefix-chain tree insert
                        let mut lookups = self.lookups.write();
                        let lookup = lookups.entry(worker.clone()).or_default();
                        self.hbm_tree.apply_store(worker, lookup, store_data)
                    }
                    StorageMedium::Cpu => {
                        self.cpu_tiers.store_blocks(worker, store_data);
                        Ok(())
                    }
                    StorageMedium::Disk => {
                        self.disk_tiers.store_blocks(worker, store_data);
                        Ok(())
                    }
                }
            }
            KvCacheEventData::Removed { block_hashes } => match worker.medium {
                StorageMedium::Npu | StorageMedium::Unknown => {
                    let mut lookups = self.lookups.write();
                    let lookup = lookups.entry(worker.clone()).or_default();
                    self.hbm_tree.apply_remove(worker, lookup, block_hashes)
                }
                // Retained content is deliberately NOT pruned here: a CPU
                // eviction may be the pool migrating the block to Disk, and
                // the Disk store event must still resolve via `content`
                // (bounded by `CONTENT_TTL` sweep instead).
                StorageMedium::Cpu => {
                    self.cpu_tiers.remove_blocks(worker, block_hashes);
                    Ok(())
                }
                StorageMedium::Disk => {
                    self.disk_tiers.remove_blocks(worker, block_hashes);
                    Ok(())
                }
            },
            KvCacheEventData::Cleared => {
                match worker.medium {
                    StorageMedium::Npu | StorageMedium::Unknown => {
                        let mut lookups = self.lookups.write();
                        if let Some(mut lookup) = lookups.remove(worker) {
                            self.hbm_tree.remove_worker(worker, &mut lookup);
                        }
                    }
                    // Same as Removed: retained content survives the clear so
                    // a later Disk store can still promote these blocks.
                    StorageMedium::Cpu => {
                        self.cpu_tiers.clear_worker(worker);
                    }
                    StorageMedium::Disk => {
                        self.disk_tiers.clear_worker(worker);
                    }
                }
                Ok(())
            }
        }
    }

    /// Remove all cache entries for a given instance and DP rank across
    /// **all** storage media.
    pub fn remove_worker_all_media(&self, instance_id: &str, dp_rank: u32) {
        let mut identity_state = self.identity_state.write();
        // HBM tree
        {
            let mut lookups = self.lookups.write();
            let matching: Vec<WorkerKey> = lookups
                .keys()
                .filter(|k| k.instance_id == instance_id && k.dp_rank == dp_rank)
                .cloned()
                .collect();
            for wk in &matching {
                if let Some(lookup) = lookups.get_mut(wk) {
                    self.hbm_tree.remove_worker(wk, lookup);
                }
                lookups.remove(wk);
            }
        }
        // CPU / Disk continuation-edge indexes
        for wk in self.cpu_tiers.worker_keys() {
            if wk.instance_id == instance_id && wk.dp_rank == dp_rank {
                self.cpu_tiers.clear_worker(&wk);
            }
        }
        for wk in self.disk_tiers.worker_keys() {
            if wk.instance_id == instance_id && wk.dp_rank == dp_rank {
                self.disk_tiers.clear_worker(&wk);
            }
        }
        // Offload/pool pending state — clean up pool entries waiting for
        // this worker. Unconfirmed offload / retained content entries are not
        // per-worker; both are bounded by periodic maintenance.
        {
            let mut state = self.offload_pool_state.write();
            state.pending_pool.retain(|_, entries| {
                entries
                    .retain(|e| e.worker.instance_id != instance_id || e.worker.dp_rank != dp_rank);
                !entries.is_empty()
            });
        }
        self.prune_identity_state(&mut identity_state);
    }

    /// Get the total number of cached blocks across all workers and media.
    pub fn total_blocks(&self) -> usize {
        let (hbm, cpu, disk) = self.tier_block_counts();
        hbm + cpu + disk
    }

    /// Per-tier cached block counts: `(hbm, cpu, disk)`.
    pub fn tier_block_counts(&self) -> (usize, usize, usize) {
        let hbm = self.lookups.read().values().map(|l| l.len()).sum::<usize>();
        let cpu = self.cpu_tiers.total_blocks();
        let disk = self.disk_tiers.total_blocks();
        (hbm, cpu, disk)
    }

    /// Two-phase offload/pool matching cache counts: `(offload, content, pending_pool)`.
    pub fn offload_cache_counts(&self) -> (usize, usize, usize) {
        let state = self.offload_pool_state.read();
        let pending: usize = state.pending_pool.values().map(|s| s.len()).sum();
        (state.offload.len(), state.content.len(), pending)
    }

    /// Count distinct `(instance_id, dp_rank)` workers that hold at least one indexed block.
    pub fn effective_worker_dps(&self) -> FxHashSet<(String, DpRank)> {
        let mut dps: FxHashSet<(String, DpRank)> = FxHashSet::default();
        for (wk, lookup) in self.lookups.read().iter() {
            if !lookup.is_empty() {
                dps.insert((wk.instance_id.clone(), wk.dp_rank));
            }
        }
        for wk in self.cpu_tiers.worker_keys() {
            dps.insert((wk.instance_id, wk.dp_rank));
        }
        for wk in self.disk_tiers.worker_keys() {
            dps.insert((wk.instance_id, wk.dp_rank));
        }
        dps
    }

    /// Get all registered worker keys.
    pub fn worker_keys(&self) -> Vec<WorkerKey> {
        let mut keys: Vec<WorkerKey> = self.lookups.read().keys().cloned().collect();
        keys.extend(self.cpu_tiers.worker_keys());
        keys.extend(self.disk_tiers.worker_keys());
        keys
    }
}

/// Top-level indexer managing multiple (model, tenant) trees.
pub struct Indexer {
    entries: DashMap<IndexerKey, Arc<IndexerEntry>>,
    maintenance: CacheMaintenanceConfig,
    identity_config: IdentityConfig,
}

impl Indexer {
    /// Create an indexer.
    pub fn new() -> Self {
        Self::with_config(CacheMaintenanceConfig::default())
    }

    pub fn with_config(maintenance: CacheMaintenanceConfig) -> Self {
        Self::with_identity_config(maintenance, IdentityConfig::default())
    }

    pub fn with_identity_config(
        maintenance: CacheMaintenanceConfig,
        identity_config: IdentityConfig,
    ) -> Self {
        Self {
            entries: DashMap::new(),
            maintenance,
            identity_config,
        }
    }

    pub fn identity_config(&self) -> IdentityConfig {
        self.identity_config
    }

    /// Get or create an indexer entry for the given model and tenant.
    pub fn get_or_create(&self, model_name: &str, tenant_id: &str) -> Arc<IndexerEntry> {
        let key = IndexerKey {
            model_name: model_name.to_string(),
            tenant_id: tenant_id.to_string(),
        };
        self.entries
            .entry(key)
            .or_insert_with(|| Arc::new(IndexerEntry::with_config(self.maintenance.clone())))
            .value()
            .clone()
    }

    /// Get an existing indexer entry.
    pub fn get(&self, model_name: &str, tenant_id: &str) -> Option<Arc<IndexerEntry>> {
        let key = IndexerKey {
            model_name: model_name.to_string(),
            tenant_id: tenant_id.to_string(),
        };
        self.entries.get(&key).map(|e| e.value().clone())
    }

    /// Remove an indexer entry if it has no more workers across any medium
    /// and no pending offload / content / pool state remains.
    pub fn remove_if_empty(&self, model_name: &str, tenant_id: &str) {
        let key = IndexerKey {
            model_name: model_name.to_string(),
            tenant_id: tenant_id.to_string(),
        };
        let should_remove = self.entries.get(&key).is_some_and(|e| {
            let entry = e.value();
            entry.lookups.read().is_empty()
                && entry.cpu_tiers.is_empty()
                && entry.disk_tiers.is_empty()
                && entry.pending_count() == 0
        });
        if should_remove {
            self.entries.remove(&key);
        }
    }

    /// Sweep every entry and remove empty entries not protected by an active registration.
    pub fn maintenance(&self, protected: &FxHashSet<IndexerKey>) -> usize {
        let entries: Vec<(IndexerKey, Arc<IndexerEntry>)> = self
            .entries
            .iter()
            .map(|entry| (entry.key().clone(), entry.value().clone()))
            .collect();
        let mut pruned = 0;
        for (_, entry) in &entries {
            pruned += entry.maintenance();
        }
        for (key, _) in entries {
            if !protected.contains(&key) {
                self.remove_if_empty(&key.model_name, &key.tenant_id);
            }
        }
        pruned
    }

    /// Query matched block counts for a token sequence against a specific model/tenant.
    ///
    /// `block_size` determines the token-to-hash granularity — it must match
    /// the size used by the engine when publishing events.
    pub fn query(
        &self,
        model_name: &str,
        tenant_id: &str,
        token_ids: &[i64],
        block_size: u32,
    ) -> Result<QueryResponse, KvConductorError> {
        self.query_profiled(model_name, tenant_id, token_ids, block_size)
            .0
    }

    /// Profiled variant of [`Self::query`] returning stage durations and hit observations.
    pub fn query_profiled(
        &self,
        model_name: &str,
        tenant_id: &str,
        token_ids: &[i64],
        block_size: u32,
    ) -> (Result<QueryResponse, KvConductorError>, QueryObservation) {
        self.query_profiled_with_global(model_name, tenant_id, token_ids, block_size, true)
    }

    pub fn query_profiled_with_global(
        &self,
        model_name: &str,
        tenant_id: &str,
        token_ids: &[i64],
        block_size: u32,
        include_global: bool,
    ) -> (Result<QueryResponse, KvConductorError>, QueryObservation) {
        if self.identity_config.enabled() {
            return (
                Err(KvConductorError::InvalidIdentity(
                    "use an identity-bearing query in v1 mode".into(),
                )),
                QueryObservation::default(),
            );
        }
        let t0 = std::time::Instant::now();

        let t_hash = std::time::Instant::now();
        let block_hashes = compute_block_hash_for_seq(token_ids, block_size);
        let hash_elapsed = t_hash.elapsed();
        let hash_us = hash_elapsed.as_micros();
        let head16: Vec<i64> = token_ids.iter().copied().take(16).collect();
        let first_hash = block_hashes.first().map(|h| h.0);
        tracing::debug!(
            model = %model_name,
            tenant = %tenant_id,
            num_tokens = token_ids.len(),
            block_size,
            ?head16,
            ?first_hash,
            "conductor query tokens"
        );

        let mut obs = QueryObservation {
            hash_secs: hash_elapsed.as_secs_f64(),
            query_tokens: token_ids.len() as u64,
            ..Default::default()
        };

        let Some(entry) = self.get(model_name, tenant_id) else {
            return (
                Err(KvConductorError::NoIndexer {
                    model_name: model_name.to_string(),
                    tenant_id: tenant_id.to_string(),
                }),
                obs,
            );
        };

        let resp = self.match_and_build_profiled(
            &entry,
            &block_hashes,
            model_name,
            tenant_id,
            block_size,
            include_global,
            &mut obs,
        );
        tracing::debug!(
            num_tokens = token_ids.len(),
            block_size,
            hash_us,
            match_us = (obs.match_secs * 1e6) as u64,
            hbm_us = (obs.hbm_secs * 1e6) as u64,
            cpu_local_us = (obs.cpu_local_secs * 1e6) as u64,
            disk_local_us = (obs.disk_local_secs * 1e6) as u64,
            global_us = (obs.global_secs * 1e6) as u64,
            total_us = t0.elapsed().as_micros(),
            npu_blocks = obs.best_hbm_blocks,
            cpu_blocks = obs.best_cpu_blocks,
            disk_blocks = obs.best_disk_blocks,
            "query profile"
        );
        (resp, obs)
    }

    /// Query matched block counts using pre-computed `LocalBlockHash` values.
    pub fn query_by_hash(
        &self,
        model_name: &str,
        tenant_id: &str,
        block_hashes: &[LocalBlockHash],
    ) -> Result<QueryResponse, KvConductorError> {
        self.query_by_hash_profiled(model_name, tenant_id, block_hashes)
            .0
    }

    /// Profiled variant of [`Self::query_by_hash`] returning stage durations and hit observations.
    pub fn query_by_hash_profiled(
        &self,
        model_name: &str,
        tenant_id: &str,
        block_hashes: &[LocalBlockHash],
    ) -> (Result<QueryResponse, KvConductorError>, QueryObservation) {
        self.query_by_hash_profiled_with_global(model_name, tenant_id, block_hashes, true)
    }

    pub fn query_by_hash_profiled_with_global(
        &self,
        model_name: &str,
        tenant_id: &str,
        block_hashes: &[LocalBlockHash],
        include_global: bool,
    ) -> (Result<QueryResponse, KvConductorError>, QueryObservation) {
        if self.identity_config.enabled() {
            return (
                Err(KvConductorError::InvalidIdentity(
                    "use an identity-bearing query in v1 mode".into(),
                )),
                QueryObservation::default(),
            );
        }
        let mut obs = QueryObservation {
            query_tokens: block_hashes.len() as u64,
            ..Default::default()
        };

        let Some(entry) = self.get(model_name, tenant_id) else {
            return (
                Err(KvConductorError::NoIndexer {
                    model_name: model_name.to_string(),
                    tenant_id: tenant_id.to_string(),
                }),
                obs,
            );
        };

        let resp = self.match_and_build_profiled(
            &entry,
            block_hashes,
            model_name,
            tenant_id,
            1,
            include_global,
            &mut obs,
        );
        (resp, obs)
    }

    #[allow(clippy::too_many_arguments)]
    fn match_and_build_profiled(
        &self,
        entry: &IndexerEntry,
        hashes: &[LocalBlockHash],
        model: &str,
        tenant: &str,
        block_size: u32,
        include_global: bool,
        obs: &mut QueryObservation,
    ) -> Result<QueryResponse, KvConductorError> {
        let t_match = std::time::Instant::now();
        let (overlap, ends, pool_roots) =
            entry.find_matches_with_coverage(hashes, include_global, Some(obs));
        obs.match_secs = t_match.elapsed().as_secs_f64();
        tracing::debug!(
            num_tokens = obs.query_tokens,
            block_size,
            num_hashes = hashes.len(),
            hash_us = (obs.hash_secs * 1e6) as u64,
            matched_workers = overlap.blocks.len(),
            "hash_computed"
        );

        let t_build = std::time::Instant::now();
        let resp = self.build_response(&overlap, &ends, &pool_roots, model, tenant, block_size);
        obs.build_secs = t_build.elapsed().as_secs_f64();

        // Longest per-medium coverage across workers, capped at the query length.
        for end in ends.values() {
            obs.best_hbm_blocks = obs.best_hbm_blocks.max(u64::from(end.npu));
            obs.best_cpu_blocks = obs.best_cpu_blocks.max(u64::from(end.cpu));
            obs.best_disk_blocks = obs.best_disk_blocks.max(u64::from(end.disk));
        }
        obs.best_any_blocks = obs
            .best_hbm_blocks
            .max(obs.best_cpu_blocks)
            .max(obs.best_disk_blocks);
        let covered_tokens = |blocks: u64| {
            blocks
                .saturating_mul(u64::from(block_size))
                .min(obs.query_tokens)
        };
        obs.best_hbm_tokens = covered_tokens(obs.best_hbm_blocks);
        obs.best_cpu_tokens = covered_tokens(obs.best_cpu_blocks);
        obs.best_disk_tokens = covered_tokens(obs.best_disk_blocks);
        obs.best_any_tokens = covered_tokens(obs.best_any_blocks);
        resp
    }

    /// Snapshot indexer-wide block, cache, and active-worker counts for Prometheus gauges.
    pub fn metrics_snapshot(&self) -> (usize, usize, usize, usize, usize, usize, usize, usize) {
        let mut index_entries = 0usize;
        let mut hbm_blocks = 0usize;
        let mut cpu_blocks = 0usize;
        let mut disk_blocks = 0usize;
        let mut offload_entries = 0usize;
        let mut content_entries = 0usize;
        let mut pending_pool_entries = 0usize;
        let mut effective_dps: FxHashSet<(String, DpRank)> = FxHashSet::default();

        for entry in self.entries.iter() {
            index_entries += 1;
            let value = entry.value();
            let (hbm, cpu, disk) = value.tier_block_counts();
            hbm_blocks += hbm;
            cpu_blocks += cpu;
            disk_blocks += disk;
            let (offload, content, pending) = value.offload_cache_counts();
            offload_entries += offload;
            content_entries += content;
            pending_pool_entries += pending;
            effective_dps.extend(value.effective_worker_dps());
        }

        (
            index_entries,
            effective_dps.len(),
            hbm_blocks,
            cpu_blocks,
            disk_blocks,
            offload_entries,
            content_entries,
            pending_pool_entries,
        )
    }

    /// Build a `QueryResponse` from per-DP absolute medium ends.
    ///
    /// `*_blocks` are exclusive contributions (priority NPU > CPU > Disk).
    /// `matched_tokens = (npu + cpu + disk) × block_size` (unweighted coverage;
    /// Coordinator applies tier affinity weights).
    fn build_response(
        &self,
        overlap: &OverlapBlocks,
        medium_ends: &FxHashMap<(String, DpRank), MediumEnds>,
        pool_roots: &PoolRootHits,
        model_name: &str,
        tenant_id: &str,
        block_size: u32,
    ) -> Result<QueryResponse, KvConductorError> {
        if overlap.is_empty() && medium_ends.is_empty() {
            return Err(KvConductorError::NoWorkers {
                model_name: model_name.to_string(),
                tenant_id: tenant_id.to_string(),
            });
        }

        let mut instance_data: HashMap<String, InstanceMatchData> = HashMap::new();

        for ((instance_id, dp_rank), ends) in medium_ends {
            let npu = ends.npu;
            let cpu = ends
                .cpu_local_in_global
                .unwrap_or_else(|| ends.cpu.saturating_sub(ends.npu));
            let disk = ends
                .disk_local_in_global
                .unwrap_or_else(|| ends.disk.saturating_sub(ends.npu.max(ends.cpu)));
            let covered = npu.saturating_add(cpu).saturating_add(disk);
            let cpu_global_hit = ends.cpu_global.saturating_sub(ends.npu);
            let disk_global_hit = ends
                .disk_global
                .saturating_sub(ends.npu.max(ends.cpu_global));

            let dp_rank_str = dp_rank.to_string();
            let imd = instance_data.entry(instance_id.clone()).or_default();
            let dp_match = imd.dp.entry(dp_rank_str).or_default();
            dp_match.npu_blocks = npu;
            dp_match.cpu_blocks = cpu;
            dp_match.disk_blocks = disk;
            dp_match.npu_end = ends.npu;
            dp_match.cpu_end = ends.cpu;
            dp_match.disk_end = ends.disk;
            dp_match.cpu_global_hit = cpu_global_hit;
            dp_match.disk_global_hit = disk_global_hit;
            dp_match.matched_tokens = covered.saturating_mul(block_size);
        }

        for imd in instance_data.values_mut() {
            imd.cpu_global_hit = pool_roots.cpu;
            imd.disk_global_hit = pool_roots.disk;
            imd.longest_matched = imd.dp.values().map(|d| d.matched_tokens).max().unwrap_or(0);
        }

        let mut response = QueryResponse::default();
        response
            .tenants
            .insert(tenant_id.to_string(), instance_data);

        Ok(response)
    }

    /// Get a summary of all tracked entries.
    pub fn summary(&self) -> Vec<IndexerSummary> {
        self.entries
            .iter()
            .map(|entry| {
                let key = entry.key();
                let value = entry.value();
                IndexerSummary {
                    model_name: key.model_name.clone(),
                    tenant_id: key.tenant_id.clone(),
                    worker_count: value.worker_keys().len(),
                    total_blocks: value.total_blocks(),
                }
            })
            .collect()
    }
}

impl Default for Indexer {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct IndexerSummary {
    pub model_name: String,
    pub tenant_id: String,
    pub worker_count: usize,
    pub total_blocks: usize,
}

#[cfg(test)]
mod tests;
