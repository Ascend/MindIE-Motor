// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Worker registry for the KV conductor.
//!
//! Manages instance registration, unregistration, ZMQ subscriptions for
//! Mooncake-type publishers, and provides the query interface.

use std::collections::HashMap;
use std::sync::Arc;

use parking_lot::RwLock as ParkingRwLock;

use crate::backend::{MatchMode, StoreBackend};
use crate::error::KvConductorError;
use crate::identity::IdentityConfig;
use crate::indexer::{CacheMaintenanceConfig, Indexer, IndexerKey};
use crate::metrics::{
    ConductorGaugeSnapshot, ConductorMetrics, MetricEventSource, MetricEventStatus, QueryEndpoint,
};
use crate::protocols::*;

/// Extract the IP/host portion from a ZMQ endpoint URL.
/// e.g. "tcp://10.0.0.1:5557" → "10.0.0.1"
///      "tcp://[::1]:5557"   → "::1"
fn extract_ip_from_endpoint(endpoint: &str) -> Option<String> {
    let without_prefix = endpoint.strip_prefix("tcp://")?;
    // IPv6 bracket notation: tcp://[::1]:5557
    if let Some(rest) = without_prefix.strip_prefix('[') {
        let close_bracket = rest.find(']')?;
        return Some(crate::backend::canonical_host(&rest[..close_bracket]));
    }
    // IPv4 or hostname: tcp://10.0.0.1:5557
    let colon_pos = without_prefix.rfind(':')?;
    Some(without_prefix[..colon_pos].to_string())
}

/// Add `(instance_id, dp_rank)` entries to `hbm_ip_index` for each NPU endpoint.
fn add_hbm_ip_index_entries(
    ip_index: &HbmIpIndex,
    medium_endpoints: &HashMap<String, String>,
    instance_id: &str,
    dp_rank: u32,
) {
    for (medium_str, ep_url) in medium_endpoints {
        if !StorageMedium::is_hbm_key(medium_str) {
            continue;
        }
        let Some(ref ip) = extract_ip_from_endpoint(ep_url) else {
            continue;
        };
        let mut idx = ip_index.write();
        let entries = idx.entry(ip.clone()).or_default();
        let target = (instance_id.to_string(), dp_rank);
        if !entries.contains(&target) {
            entries.push(target);
        }
        tracing::info!(instance_id = %instance_id, dp_rank, ip = %ip, "HBM IP indexed for pool auto-attach");
    }
}

/// For each NPU endpoint in `medium_endpoints`, remove the (instance_id, dp_rank)
/// entry from `hbm_ip_index`. If a given IP has no remaining DPs, the IP key is
/// dropped entirely.
fn remove_hbm_ip_index_entries(
    ip_index: &HbmIpIndex,
    medium_endpoints: &HashMap<String, String>,
    instance_id: &str,
    dp_rank: u32,
) {
    for (medium_str, ep_url) in medium_endpoints {
        if !StorageMedium::is_hbm_key(medium_str) {
            continue;
        }
        let Some(ref ip) = extract_ip_from_endpoint(ep_url) else {
            continue;
        };
        let mut idx = ip_index.write();
        if let Some(dps) = idx.get_mut(ip.as_str()) {
            dps.retain(|(iid, dp)| iid != instance_id || dp != &dp_rank);
            if dps.is_empty() {
                idx.remove(ip.as_str());
            }
        }
        tracing::info!(instance_id = %instance_id, dp_rank, ip = %ip, "HBM IP removed from index");
    }
}

/// Atomically transition `(instance_id, dp_rank)` HBM IP index entries from
/// `old_medium_endpoints` to `new_medium_endpoints` under a single write lock.
///
/// IPs present in both maps stay untouched (no transient visibility gap for
/// concurrent pool events during same-IP port re-registration), stale IPs are
/// removed (dropping empty IP keys), and new IPs are added with deduplication.
fn update_hbm_ip_index_entries(
    ip_index: &HbmIpIndex,
    old_medium_endpoints: &HashMap<String, String>,
    new_medium_endpoints: &HashMap<String, String>,
    instance_id: &str,
    dp_rank: u32,
) {
    let extract_ips = |eps: &HashMap<String, String>| -> Vec<String> {
        let mut ips = Vec::new();
        for (medium_str, ep_url) in eps {
            if !StorageMedium::is_hbm_key(medium_str) {
                continue;
            }
            if let Some(ip) = extract_ip_from_endpoint(ep_url) {
                if !ips.contains(&ip) {
                    ips.push(ip);
                }
            }
        }
        ips
    };
    let old_ips = extract_ips(old_medium_endpoints);
    let new_ips = extract_ips(new_medium_endpoints);

    let mut idx = ip_index.write();
    for ip in &old_ips {
        if !new_ips.contains(ip) {
            if let Some(dps) = idx.get_mut(ip.as_str()) {
                dps.retain(|(iid, dp)| iid != instance_id || dp != &dp_rank);
                if dps.is_empty() {
                    idx.remove(ip.as_str());
                }
            }
            tracing::info!(instance_id = %instance_id, dp_rank, ip = %ip, "HBM IP removed from index");
        }
    }
    let target = (instance_id.to_string(), dp_rank);
    for ip in &new_ips {
        let entries = idx.entry(ip.clone()).or_default();
        if !entries.contains(&target) {
            entries.push(target.clone());
            tracing::info!(instance_id = %instance_id, dp_rank, ip = %ip, "HBM IP indexed for pool auto-attach");
        }
    }
}

/// Matching strategy and IP-index requirement for the ZMQ producers of a
/// registration.
///
/// Pool registrations (the Mooncake/Memcache cluster pool, and the YuanRong
/// node-level CPU/Disk pool) fan events out by node IP via `hbm_ip_index`;
/// engine/HBM registrations are tied to a single `(instance_id, dp_rank)`.
///
/// The live subscriber and `replay_events` must agree on both values for the
/// same registration — replay previously derived them from
/// `StoreBackend::match_mode()`, which keys on the backend rather than on the
/// registration shape and therefore returned `None` (no fan-out) for a
/// YuanRong node pool.
fn subscriber_match(is_pool: bool) -> (MatchMode, bool) {
    if is_pool {
        (MatchMode::IpOnly, true)
    } else {
        (MatchMode::None, false)
    }
}

/// Derive `default_media` for startup replay without mixing HBM (`Npu`) and
/// pool (`Cpu`/`Disk`) tiers (required by both v0 tier isolation and v1
/// `identity_medium()`).
fn replay_default_media(
    is_pool: bool,
    endpoint_media: &HashMap<String, Vec<StorageMedium>>,
) -> Vec<StorageMedium> {
    if !is_pool {
        return vec![StorageMedium::Npu];
    }
    let mut media = Vec::new();
    for list in endpoint_media.values() {
        for &m in list {
            if matches!(m, StorageMedium::Cpu | StorageMedium::Disk) && !media.contains(&m) {
                media.push(m);
            }
        }
    }
    if media.is_empty() {
        media.push(StorageMedium::Cpu);
    }
    media
}

/// Information about a registered endpoint for a worker.
#[derive(Debug, Clone, Serialize)]
pub struct EndpointInfo {
    /// Per-medium ZMQ PUB endpoints, e.g. {"npu": "tcp://...:5557", "cpu": "tcp://...:5558"}.
    pub medium_endpoints: HashMap<String, String>,
    pub engine_type: String,
    pub dp_rank: DpRank,
    pub replay_endpoint: Option<String>,
    #[serde(skip)]
    is_pool: bool,
    /// Monotonic registration generation guarding queued startup replays against
    /// in-place parameter mutations and unregister+re-register ABA races.
    #[serde(skip)]
    pub generation: u64,
}

/// A registered worker entry.
#[derive(Debug, Clone)]
pub struct WorkerEntry {
    pub instance_id: InstanceId,
    pub model_name: String,
    pub tenant_id: String,
    pub block_size: u32,
    pub store_backend: String,
    /// dp_rank -> EndpointInfo
    pub endpoints: HashMap<DpRank, EndpointInfo>,
}

/// Maximum concurrent startup replay tasks running on `tokio::task::spawn_blocking`.
///
/// Unifying P/D/U registration doubles the number of instances that may register
/// simultaneously after a conductor restart. Capping concurrent blocking replays
/// ensures unreachable legacy replay ports (2 s timeout each) can never saturate
/// Tokio's 512-thread blocking pool or starve `/metrics` snapshots.
const MAX_CONCURRENT_REPLAYS: usize = 32;

/// Number of fixed async lock stripes serializing conflicting `register` /
/// `unregister` operations on the same `(instance_id, dp_rank)`.
///
/// Fixed-size striping avoids unbounded per-key lock-map growth while preserving
/// full cross-DP parallelism during 512/1,024-DP registration/unregistration storms.
const DP_OP_LOCK_STRIPES: usize = 256;

/// The central worker registry.
///
/// Thread-safe via internal locking (tokio::sync::RwLock for the inner
/// HashMap, protecting both registration metadata and indexer lifecycle).
pub struct WorkerRegistry {
    /// Instance ID -> WorkerEntry
    instances: Arc<tokio::sync::RwLock<HashMap<InstanceId, WorkerEntry>>>,
    /// The shared indexer for all models/tenants
    indexer: Arc<Indexer>,
    /// Active ZMQ subscribers, keyed by (instance_id, dp_rank, endpoint_url).
    /// Multiple subscribers may exist per dp_rank when a backend uses separate
    /// ports for different storage media (e.g. YuanRong: HBM port vs DDR/SSD port).
    /// The endpoint URL in the key ensures each unique connection gets its own
    /// subscriber even when media share an endpoint (deduplication).
    zmq_subscribers: tokio::sync::RwLock<
        HashMap<(InstanceId, DpRank, String), crate::zmq_subscriber::ZmqSubscriber>,
    >,
    /// IP → list of (instance_id, dp_rank) lookup for Mooncake auto-attach.
    /// Built from HBM endpoint registrations; consumed by the pool subscriber
    /// to map `backend_id` in events to the correct DP(s).
    hbm_ip_index: HbmIpIndex,
    /// Lock-free Prometheus metrics for this conductor instance.
    metrics: Arc<ConductorMetrics>,
    /// Bounds concurrent blocking ZMQ replay tasks during large-cluster cold starts.
    replay_semaphore: Arc<tokio::sync::Semaphore>,
    /// Sharded per-`(instance_id, dp_rank)` async locks serializing conflicting
    /// lifecycle operations without re-introducing a global shutdown convoy.
    dp_op_locks: Box<[tokio::sync::Mutex<()>]>,
    /// Monotonic counter stamped onto every registered `EndpointInfo`.
    next_generation: std::sync::atomic::AtomicU64,
}

impl WorkerRegistry {
    /// Resolve endpoint→media mapping from either the new `medium_endpoints`
    /// protocol or the legacy `endpoint` field (Mooncake Master compat).
    ///
    /// Returns a map of endpoint_url → Vec<StorageMedium>, deduplicated by URL.
    fn resolve_endpoint_media(
        req: &RegisterRequest,
    ) -> Result<HashMap<String, Vec<StorageMedium>>, KvConductorError> {
        // New protocol: per-medium endpoints
        if !req.medium_endpoints.is_empty() {
            let mut map: HashMap<String, Vec<StorageMedium>> = HashMap::new();
            for (medium_str, ep) in &req.medium_endpoints {
                let medium = StorageMedium::parse(medium_str);
                map.entry(ep.clone()).or_default().push(medium);
            }
            return Ok(map);
        }

        // Legacy protocol: single endpoint for all media (Mooncake Master)
        if let Some(ref ep) = req.endpoint {
            if ep.is_empty() {
                return Err(KvConductorError::Internal(
                    "endpoint is empty; either medium_endpoints or a valid endpoint is required"
                        .to_string(),
                ));
            }
            let mut map: HashMap<String, Vec<StorageMedium>> = HashMap::new();
            // Mooncake master publishes CPU and DISK events (never NPU) on one
            // port. We include NPU here so the indexer is ready for HBM events
            // from engine-level publishers that may share the same endpoint.
            map.insert(
                ep.clone(),
                vec![StorageMedium::Npu, StorageMedium::Cpu, StorageMedium::Disk],
            );
            return Ok(map);
        }

        // No endpoint configured — HTTP-events-only publisher.
        // The instance is registered for /events ingestion without ZMQ subscription.
        Ok(HashMap::new())
    }

    pub fn new() -> Self {
        Self::with_cache_config(CacheMaintenanceConfig::default())
    }

    pub fn with_cache_config(config: CacheMaintenanceConfig) -> Self {
        Self::with_identity_config(config, IdentityConfig::default())
    }

    pub fn with_identity_config(config: CacheMaintenanceConfig, identity: IdentityConfig) -> Self {
        Self {
            instances: Arc::new(tokio::sync::RwLock::new(HashMap::new())),
            indexer: Arc::new(Indexer::with_identity_config(config, identity)),
            zmq_subscribers: tokio::sync::RwLock::new(HashMap::new()),
            hbm_ip_index: Arc::new(ParkingRwLock::new(HashMap::new())),
            metrics: Arc::new(ConductorMetrics::new()),
            replay_semaphore: Arc::new(tokio::sync::Semaphore::new(MAX_CONCURRENT_REPLAYS)),
            dp_op_locks: (0..DP_OP_LOCK_STRIPES)
                .map(|_| tokio::sync::Mutex::new(()))
                .collect::<Vec<_>>()
                .into_boxed_slice(),
            next_generation: std::sync::atomic::AtomicU64::new(1),
        }
    }

    /// Return the stripe lock serializing lifecycle ops on `(instance_id, dp_rank)`.
    fn dp_op_lock(&self, instance_id: &str, dp_rank: DpRank) -> &tokio::sync::Mutex<()> {
        use std::hash::{Hash, Hasher};
        let mut hasher = std::collections::hash_map::DefaultHasher::new();
        instance_id.hash(&mut hasher);
        dp_rank.hash(&mut hasher);
        let idx = (hasher.finish() as usize) % self.dp_op_locks.len();
        &self.dp_op_locks[idx]
    }

    /// Remove all ZMQ subscribers for `(instance_id, dp_rank)` under the write
    /// lock, release the lock immediately, and signal cancellation on all of
    /// them before awaiting shutdown.
    ///
    /// Keeping `.shutdown().await` outside the `zmq_subscribers` write lock
    /// prevents concurrent unregistrations / re-registrations in large P+D
    /// clusters from serializing into a multi-second write-lock convoy.
    async fn take_and_cancel_subscribers(
        &self,
        instance_id: &str,
        dp_rank: DpRank,
    ) -> Vec<(String, crate::zmq_subscriber::ZmqSubscriber)> {
        let removed: Vec<(String, crate::zmq_subscriber::ZmqSubscriber)> = {
            let mut subs = self.zmq_subscribers.write().await;
            let matching: Vec<(InstanceId, DpRank, String)> = subs
                .keys()
                .filter(|(iid, dp, _)| iid == instance_id && *dp == dp_rank)
                .cloned()
                .collect();
            matching
                .into_iter()
                .filter_map(|key| {
                    let ep = key.2.clone();
                    subs.remove(&key).map(|sub| (ep, sub))
                })
                .collect()
        };
        for (_, sub) in &removed {
            sub.request_cancel();
        }
        removed
    }

    pub fn identity_config(&self) -> IdentityConfig {
        self.indexer.identity_config()
    }

    /// Register a worker endpoint.
    ///
    /// Creates the indexer entry for the (model, tenant) pair if it doesn't
    /// exist yet. Spawns ZMQ subscribers for each unique per-medium endpoint
    /// declared in `medium_endpoints`.
    pub async fn register(&self, req: &RegisterRequest) -> Result<(), KvConductorError> {
        let endpoint_media = Self::resolve_endpoint_media(req)?;

        let sb = StoreBackend::parse(&req.store_backend);
        let is_pool =
            (sb.is_pool_auto_attach() && req.medium_endpoints.is_empty() && req.endpoint.is_some())
                || sb.is_node_pool_registration(&req.medium_endpoints);

        // Serialize conflicting register / unregister ops for the same
        // `(instance_id, dp_rank)` while keeping distinct DPs parallel.
        let _dp_guard = self.dp_op_lock(&req.instance_id, req.dp_rank).lock().await;

        // Build normalized medium_endpoints for storage.
        let mut normalized_mediums: HashMap<String, String> = HashMap::new();
        for (ep_url, media) in &endpoint_media {
            for m in media {
                normalized_mediums.insert(m.as_str().to_lowercase(), ep_url.clone());
            }
        }

        let matching_generation = |entry: &WorkerEntry| {
            let info = entry.endpoints.get(&req.dp_rank)?;
            (entry.model_name == req.modelname
                && entry.tenant_id == req.tenant_id
                && entry.store_backend == req.store_backend
                && entry.block_size == req.block_size
                && info.engine_type == req.engine_type
                && info.is_pool == is_pool
                && info.medium_endpoints == normalized_mediums
                && info.replay_endpoint == req.replay_endpoint)
                .then_some(info.generation)
        };

        // A peer's retry must not interrupt live ingestion or queued replay.
        // Release the instance lock before inspecting the subscriber table.
        let unchanged = self
            .instances
            .read()
            .await
            .get(&req.instance_id)
            .and_then(matching_generation)
            .is_some();
        if unchanged {
            let subs = self.zmq_subscribers.read().await;
            if endpoint_media.keys().all(|url| {
                subs.get(&(req.instance_id.clone(), req.dp_rank, url.clone()))
                    .is_some_and(|sub| sub.is_running())
            }) {
                return Ok(());
            }
        }

        let old_info: Option<(bool, HashMap<String, String>, String, String)> = {
            let instances = self.instances.read().await;
            let entry = instances.get(&req.instance_id);
            entry.and_then(|e| {
                e.endpoints.get(&req.dp_rank).map(|info| {
                    (
                        !e.store_backend.eq_ignore_ascii_case(&req.store_backend),
                        info.medium_endpoints.clone(),
                        e.model_name.clone(),
                        e.tenant_id.clone(),
                    )
                })
            })
        };

        if let Some((backend_changed, _, ref old_model, ref old_tenant)) = old_info {
            tracing::info!(
                instance_id = %req.instance_id,
                dp_rank = req.dp_rank,
                old_backend = %req.store_backend,
                backend_changed,
                "re-registering existing worker"
            );

            // Stop old subscribers without holding the write lock across `.await`.
            let removed = self
                .take_and_cancel_subscribers(&req.instance_id, req.dp_rank)
                .await;
            for (_, subscriber) in removed {
                subscriber.shutdown().await;
            }

            // Drop radix tree data if backend changed.
            if backend_changed {
                if let Some(ie) = self.indexer.get(old_model, old_tenant) {
                    ie.remove_worker_all_media(&req.instance_id, req.dp_rank);
                }
                if old_model != &req.modelname || old_tenant != &req.tenant_id {
                    if let Some(ie) = self.indexer.get(&req.modelname, &req.tenant_id) {
                        ie.remove_worker_all_media(&req.instance_id, req.dp_rank);
                    }
                }
            }
        }

        // Resolve routing once so live ingestion and replay use the same identity.
        // YuanRong node-pool subscribers must look up hbm_ip_index by node
        // IP even when pool events omit `backend_id` or send `IP:port`.
        let backend_id = if is_pool && sb.is_node_pool_registration(&req.medium_endpoints) {
            req.medium_endpoints
                .values()
                .next()
                .map(|url| crate::backend::lookup_ip_from_backend_id(url))
                .filter(|ip| !ip.is_empty())
                .unwrap_or_else(|| req.instance_id.clone())
        } else {
            req.instance_id.clone()
        };
        let (match_mode, use_ip_index) = subscriber_match(is_pool);
        let ip_index = if use_ip_index {
            Some(Arc::clone(&self.hbm_ip_index))
        } else {
            None
        };

        // Pre-create ZMQ subscribers before committing `instances` or
        // `hbm_ip_index` so a failed subscriber spawn never leaks IP entries.
        let subscribers: Vec<(String, crate::zmq_subscriber::ZmqSubscriber)> = {
            let mut subs = Vec::with_capacity(endpoint_media.len());
            for (ep_url, default_media) in &endpoint_media {
                // Engine publishers expose HBM/NPU events; CPU and Disk
                // endpoints are pool publishers and use PoolEvent wire data.
                let event_source = crate::zmq_subscriber::event_source_for_media(default_media);
                let sub = crate::zmq_subscriber::ZmqSubscriber::connect_with_metrics(
                    ep_url.clone(),
                    req.modelname.clone(),
                    req.tenant_id.clone(),
                    Arc::clone(&self.indexer),
                    req.block_size,
                    backend_id.clone(),
                    req.dp_rank,
                    default_media.clone(),
                    event_source,
                    match_mode,
                    ip_index.clone(),
                    Some(Arc::clone(&self.metrics)),
                )?;
                subs.push((ep_url.clone(), sub));
            }
            subs
        };

        self.indexer.get_or_create(&req.modelname, &req.tenant_id);

        let mut instances = self.instances.write().await;
        // Gate startup replay per unique non-empty `replay_endpoint` on the instance:
        // - each newly registered DP (or in-place replay_endpoint switch) with a
        //   distinct replay URL replays once;
        // - re-registering an unchanged replay URL never spams replay;
        // - multi-DP instances sharing one ROUTER replay endpoint still replay once.
        let replay_ep_already_registered = req
            .replay_endpoint
            .as_deref()
            .filter(|ep| !ep.is_empty())
            .is_some_and(|ep| {
                instances.get(&req.instance_id).is_some_and(|entry| {
                    entry
                        .endpoints
                        .values()
                        .any(|info| info.replay_endpoint.as_deref() == Some(ep))
                })
            });
        let should_replay = !replay_ep_already_registered;
        // Preserve the existing generation for a semantically identical idempotent
        // re-registration so a queued startup replay waiting on `replay_semaphore`
        // is not silently invalidated without spawning a replacement.
        let preserved_generation = if should_replay {
            None
        } else {
            instances
                .get(&req.instance_id)
                .and_then(matching_generation)
        };
        let generation = preserved_generation.unwrap_or_else(|| {
            self.next_generation
                .fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        });

        // Commit HBM IP index updates after subscriber spawn succeeds.
        // Re-registrations atomically remove any stale IPs (including same-backend
        // IP changes or switch to HTTP-only) while adding new IPs.
        if let Some((_, ref old_medium_endpoints, _, _)) = old_info {
            let empty_map = HashMap::new();
            let new_hbm_endpoints = if sb.index_hbm_ip() && !is_pool {
                &req.medium_endpoints
            } else {
                &empty_map
            };
            update_hbm_ip_index_entries(
                &self.hbm_ip_index,
                old_medium_endpoints,
                new_hbm_endpoints,
                &req.instance_id,
                req.dp_rank,
            );
        } else if sb.index_hbm_ip() && !is_pool {
            add_hbm_ip_index_entries(
                &self.hbm_ip_index,
                &req.medium_endpoints,
                &req.instance_id,
                req.dp_rank,
            );
        }

        let entry = instances
            .entry(req.instance_id.clone())
            .or_insert_with(|| WorkerEntry {
                instance_id: req.instance_id.clone(),
                model_name: req.modelname.clone(),
                tenant_id: req.tenant_id.clone(),
                block_size: req.block_size,
                store_backend: req.store_backend.clone(),
                endpoints: HashMap::new(),
            });

        entry.store_backend = req.store_backend.clone();
        entry.endpoints.insert(
            req.dp_rank,
            EndpointInfo {
                medium_endpoints: normalized_mediums,
                is_pool,
                engine_type: req.engine_type.clone(),
                dp_rank: req.dp_rank,
                replay_endpoint: req.replay_endpoint.clone(),
                generation,
            },
        );
        drop(instances);

        tracing::info!(
            instance_id = %req.instance_id, dp_rank = req.dp_rank,
            model = %req.modelname, tenant = %req.tenant_id,
            engine_type = %req.engine_type, store_backend = %req.store_backend,
            num_endpoints = endpoint_media.len(),
            "worker registered"
        );

        {
            let mut subs = self.zmq_subscribers.write().await;
            subs.retain(|(iid, dp, _), _| iid != &req.instance_id || *dp != req.dp_rank);
            for (ep_url, sub) in subscribers {
                subs.insert((req.instance_id.clone(), req.dp_rank, ep_url), sub);
            }
        }

        if let Some(ref replay_ep) = req.replay_endpoint {
            if !replay_ep.is_empty() && should_replay {
                let replay_ep = replay_ep.clone();
                let modelname = req.modelname.clone();
                let tenant_id = req.tenant_id.clone();
                let replay_store_backend = req.store_backend.clone();
                let block_size = req.block_size;
                let indexer = Arc::clone(&self.indexer);
                let replay_backend_id = backend_id.clone();
                let ip_index = ip_index.clone();
                let replay_metrics = Arc::clone(&self.metrics);

                let replay_sem = Arc::clone(&self.replay_semaphore);
                let replay_instances = Arc::clone(&self.instances);
                let replay_instance_id = req.instance_id.clone();
                let replay_dp_rank = req.dp_rank;
                let expected_generation = generation;
                let replay_default_media = replay_default_media(is_pool, &endpoint_media);

                // Gate concurrent blocking ZMQ replays via `replay_semaphore`
                // so a large-cluster registration storm cannot saturate
                // Tokio's blocking pool even when legacy replay ports time out.
                // Re-check registration generation (plus model/tenant/backend)
                // after acquiring a permit so partial-DP unregisters, in-place
                // config changes, or unregister+re-register ABA races skip stale replays.
                tokio::spawn(async move {
                    let Ok(_permit) = replay_sem.acquire_owned().await else {
                        return;
                    };
                    let still_matches = {
                        let instances = replay_instances.read().await;
                        instances.get(&replay_instance_id).is_some_and(|entry| {
                            entry.model_name == modelname
                                && entry.tenant_id == tenant_id
                                && entry.store_backend == replay_store_backend
                                && entry
                                    .endpoints
                                    .get(&replay_dp_rank)
                                    .is_some_and(|e| e.generation == expected_generation)
                        })
                    };
                    if !still_matches {
                        return;
                    }
                    let _ = tokio::task::spawn_blocking(move || {
                        crate::zmq_subscriber::replay_events_for_worker(
                            &replay_ep,
                            &modelname,
                            &tenant_id,
                            block_size,
                            &indexer,
                            &replay_backend_id,
                            replay_dp_rank,
                            &replay_default_media,
                            if is_pool {
                                crate::zmq_subscriber::EventSource::Pool
                            } else {
                                crate::zmq_subscriber::EventSource::Engine
                            },
                            match_mode,
                            &ip_index,
                            Some(replay_metrics.as_ref()),
                        );
                    })
                    .await;
                });
            }
        }

        Ok(())
    }

    /// Unregister a worker endpoint.
    pub async fn unregister(&self, req: &UnregisterRequest) -> Result<(), KvConductorError> {
        let _dp_guard = self.dp_op_lock(&req.instance_id, req.dp_rank).lock().await;

        // Remove HBM IP index entries for this DP.
        {
            let instances = self.instances.read().await;
            if let Some(entry) = instances.get(&req.instance_id) {
                if let Some(info) = entry.endpoints.get(&req.dp_rank) {
                    remove_hbm_ip_index_entries(
                        &self.hbm_ip_index,
                        &info.medium_endpoints,
                        &req.instance_id,
                        req.dp_rank,
                    );
                }
            }
        }

        // Shut down ALL ZMQ subscribers for this (instance_id, dp_rank)
        // outside the write lock so concurrent unregistrations run in parallel.
        let removed = self
            .take_and_cancel_subscribers(&req.instance_id, req.dp_rank)
            .await;
        for (ep, subscriber) in removed {
            subscriber.shutdown().await;
            tracing::info!(
                instance_id = %req.instance_id,
                dp_rank = req.dp_rank,
                endpoint = %ep,
                "ZMQ subscriber stopped"
            );
        }

        let mut instances = self.instances.write().await;

        let entry = instances.get_mut(&req.instance_id).ok_or_else(|| {
            KvConductorError::InstanceNotFound {
                instance_id: req.instance_id.clone(),
            }
        })?;

        let registered_model = entry.model_name.clone();
        let registered_tenant = entry.tenant_id.clone();

        entry.endpoints.remove(&req.dp_rank);

        // Remove from indexer tree across all storage media (NPU/CPU/DISK)
        // Use the *registered* model/tenant (not the request's) to ensure
        // cleanup targets the correct indexer entry.
        let indexer_entry = self.indexer.get(&entry.model_name, &entry.tenant_id);
        if let Some(ie) = &indexer_entry {
            ie.remove_worker_all_media(&req.instance_id, req.dp_rank);
        }

        tracing::info!(
            instance_id = %req.instance_id,
            dp_rank = req.dp_rank,
            "worker unregistered"
        );

        if entry.endpoints.is_empty() {
            instances.remove(&req.instance_id);
            self.indexer
                .remove_if_empty(&registered_model, &registered_tenant);
        }

        Ok(())
    }

    /// Query KV cache overlap for a token sequence.
    ///
    /// The radix-tree walk hashes the whole token sequence and scans every
    /// candidate worker, which is CPU bound. Run it on the blocking pool so a
    /// large query cannot occupy a tokio worker and starve the runtime (see
    /// `render_metrics`, which takes the same precaution). The parsed request
    /// is moved into the closure, so the token vector is not cloned.
    pub async fn query(&self, req: QueryRequest) -> Result<QueryResponse, KvConductorError> {
        let indexer = Arc::clone(&self.indexer);
        let joined = tokio::task::spawn_blocking(move || {
            indexer.query_with_identity_options_profiled(
                &req.model,
                &req.tenant_id,
                &req.token_ids,
                req.block_size,
                req.cache_identity.as_ref(),
                req.include_global,
            )
        })
        .await;

        let (result, obs) = match joined {
            Ok(profiled) => profiled,
            Err(err) => {
                tracing::error!(error = %err, "query indexer task failed");
                return Err(KvConductorError::Internal(format!(
                    "query indexer task failed: {err}"
                )));
            }
        };

        if result.is_ok() {
            self.metrics
                .record_query_observation(QueryEndpoint::Query, &obs);
        }
        result
    }

    /// Query KV cache overlap using pre-computed block hashes.
    pub async fn query_by_hash(
        &self,
        req: &QueryByHashRequest,
    ) -> Result<QueryResponse, KvConductorError> {
        let t_hash = std::time::Instant::now();
        let hashes: Vec<LocalBlockHash> = req
            .block_hashes
            .iter()
            .map(|&h| LocalBlockHash(h))
            .collect();
        let hash_secs = t_hash.elapsed().as_secs_f64();
        // Same contract as `query`: the indexer walk is CPU-bound and can span
        // many DP/worker entries, so keep it off the async runtime workers.
        let indexer = Arc::clone(&self.indexer);
        let model = req.model.clone();
        let tenant_id = req.tenant_id.clone();
        let cache_identity = req.cache_identity.clone();
        let include_global = req.include_global;
        let joined = tokio::task::spawn_blocking(move || {
            indexer.query_by_hash_with_identity_options_profiled(
                &model,
                &tenant_id,
                &hashes,
                cache_identity.as_ref(),
                include_global,
            )
        })
        .await;
        let (result, mut obs) = match joined {
            Ok(profiled) => profiled,
            Err(err) => {
                tracing::error!(error = %err, "query_by_hash indexer task failed");
                return Err(KvConductorError::Internal(format!(
                    "query_by_hash indexer task failed: {err}"
                )));
            }
        };
        obs.hash_secs += hash_secs;
        if result.is_ok() {
            self.metrics
                .record_query_observation(QueryEndpoint::QueryByHash, &obs);
        }
        result
    }

    /// Apply a batch of KV cache events (engine-style, HTTP POST /events).
    ///
    /// When `model_name` / `tenant_id` are provided, they take precedence over
    /// the registered values. If neither a registration nor explicit model
    /// exist, the call returns [`KvConductorError::InstanceNotFound`].
    pub async fn apply_events(
        &self,
        instance_id: &str,
        dp_rank: u32,
        events: &[KvCacheEvent],
        model_name: Option<&str>,
        tenant_id: Option<&str>,
    ) -> Result<usize, KvConductorError> {
        if self.identity_config().enabled() {
            return Err(KvConductorError::InvalidIdentity(
                "HTTP /events does not carry the identity evidence required by v1".into(),
            ));
        }
        // Resolve model_name / tenant_id:
        //   explicit args > registered values > defaults
        let (model_name, tenant_id) = {
            let instances = self.instances.read().await;
            match instances.get(instance_id) {
                Some(entry) => (
                    model_name.unwrap_or(&entry.model_name).to_string(),
                    tenant_id.unwrap_or(&entry.tenant_id).to_string(),
                ),
                None => {
                    let mn = model_name.ok_or_else(|| KvConductorError::InstanceNotFound {
                        instance_id: instance_id.to_string(),
                    })?;
                    let tid = tenant_id.unwrap_or("default");
                    (mn.to_string(), tid.to_string())
                }
            }
        };

        let indexer_entry = self.indexer.get_or_create(&model_name, &tenant_id);

        let mut applied = 0;
        self.metrics.record_event(
            MetricEventSource::Http,
            MetricEventStatus::Received,
            events.len() as u64,
        );
        for event in events {
            let (canonical, medium_str, backend_id_opt) = event.data.normalize();

            let event_desc = match &canonical {
                KvCacheEventData::Stored(s) => format!("Stored({} blocks)", s.blocks.len()),
                KvCacheEventData::Removed { block_hashes } => {
                    format!("Removed({} hashes)", block_hashes.len())
                }
                KvCacheEventData::Cleared => "Cleared".to_string(),
            };
            tracing::debug!(
                instance_id = %instance_id,
                dp_rank,
                event_type = %event_desc,
                medium = ?medium_str,
                backend_id = ?backend_id_opt,
                "normalized event"
            );

            let medium = medium_str
                .as_deref()
                .map(StorageMedium::parse)
                .unwrap_or(StorageMedium::Npu);

            let backend_id = backend_id_opt.as_deref().unwrap_or(instance_id).to_string();

            let worker = WorkerKey {
                instance_id: instance_id.to_string(),
                backend_id,
                dp_rank,
                medium,
            };

            if let Err(err) = indexer_entry.apply_event(&worker, &canonical) {
                self.metrics.record_event(
                    MetricEventSource::Http,
                    MetricEventStatus::ApplyError,
                    1,
                );
                return Err(err);
            }
            self.metrics
                .record_event(MetricEventSource::Http, MetricEventStatus::Applied, 1);
            applied += 1;
        }

        Ok(applied)
    }

    /// List all registered workers (debug endpoint).
    pub async fn list_workers(&self) -> Vec<WorkerSummary> {
        let instances = self.instances.read().await;
        instances
            .values()
            .map(|entry| WorkerSummary {
                instance_id: entry.instance_id.clone(),
                model_name: entry.model_name.clone(),
                tenant_id: entry.tenant_id.clone(),
                block_size: entry.block_size,
                endpoints: entry.endpoints.clone(),
            })
            .collect()
    }

    /// Get indexer summary (debug endpoint).
    pub fn indexer_summary(&self) -> Vec<crate::indexer::IndexerSummary> {
        self.indexer.summary()
    }

    /// Access the underlying indexer (for advanced use).
    pub fn indexer(&self) -> &Arc<Indexer> {
        &self.indexer
    }

    /// Access the conductor's Prometheus metrics container.
    pub fn metrics(&self) -> &Arc<ConductorMetrics> {
        &self.metrics
    }

    /// Render current metrics in Prometheus text exposition format 0.0.4.
    pub async fn render_metrics(&self) -> String {
        let registered_workers: usize = {
            let instances = self.instances.read().await;
            instances.values().map(|e| e.endpoints.len()).sum()
        };
        let active_sub_workers: usize = {
            let subs = self.zmq_subscribers.read().await;
            let mut active: rustc_hash::FxHashSet<(&str, DpRank)> =
                rustc_hash::FxHashSet::default();
            for ((iid, dp, _), sub) in subs.iter() {
                if sub.is_running() {
                    active.insert((iid.as_str(), *dp));
                }
            }
            active.len()
        };
        let (
            index_entries,
            indexed_workers,
            hbm_blocks,
            cpu_blocks,
            disk_blocks,
            offload_entries,
            content_entries,
            pending_pool_entries,
        ) = {
            // The snapshot walks every index entry. Keep that off the async
            // worker so a Prometheus scrape cannot stall /query.
            let indexer = Arc::clone(&self.indexer);
            tokio::task::spawn_blocking(move || indexer.metrics_snapshot())
                .await
                .unwrap_or_default()
        };

        let effective_workers = indexed_workers.max(active_sub_workers);
        let total_blocks = hbm_blocks + cpu_blocks + disk_blocks;
        let snapshot = ConductorGaugeSnapshot {
            registered_workers,
            effective_workers,
            index_entries,
            hbm_blocks,
            cpu_blocks,
            disk_blocks,
            offload_entries,
            content_entries,
            pending_pool_entries,
            index_valid: total_blocks > 0 && effective_workers > 0,
        };
        self.metrics.render(&snapshot)
    }

    /// Sweep stale caches and reclaim indexers which have no active registration.
    pub async fn maintenance(&self) -> usize {
        // Keep the read guard through the pass so registration cannot race
        // between the protected-key snapshot and empty-entry reclamation.
        let instances = self.instances.read().await;
        let protected = instances
            .values()
            .map(|entry| IndexerKey {
                model_name: entry.model_name.clone(),
                tenant_id: entry.tenant_id.clone(),
            })
            .collect();
        self.indexer.maintenance(&protected)
    }
}

impl Default for WorkerRegistry {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct WorkerSummary {
    pub instance_id: String,
    pub model_name: String,
    pub tenant_id: String,
    pub block_size: u32,
    pub endpoints: HashMap<u32, EndpointInfo>,
}

use serde::Serialize;

#[cfg(test)]
#[path = "../tests/common/ipv6.rs"]
mod ipv6_test_support;

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn test_node_pool_replay_without_backend_id_clears_node_dps() {
        check_node_pool_replay("127.0.0.1").await;
    }

    #[tokio::test]
    async fn test_node_pool_replay_without_backend_id_clears_node_dps_over_ipv6() {
        if super::ipv6_test_support::ipv6_loopback_available() {
            check_node_pool_replay("[::1]").await;
        }
    }

    async fn check_node_pool_replay(host: &str) {
        let registry = WorkerRegistry::new();
        let entry = registry.indexer.get_or_create("model", "default");
        for dp_rank in [0, 1] {
            let request: RegisterRequest = serde_json::from_value(serde_json::json!({
                "instance_id": "engine", "dp_rank": dp_rank, "type": "vLLM",
                "store_backend": "YuanRong", "modelname": "model", "block_size": 4,
                "medium_endpoints": {"npu": format!("tcp://{host}:{}", 15557 + dp_rank)}
            }))
            .unwrap();
            registry.register(&request).await.unwrap();
            entry
                .apply_event(
                    &WorkerKey {
                        instance_id: "engine".into(),
                        backend_id: "engine".into(),
                        dp_rank,
                        medium: StorageMedium::Cpu,
                    },
                    &KvCacheEventData::Stored(KvCacheStoreData {
                        parent_hash: None,
                        start_position: None,
                        blocks: vec![KvCacheStoredBlockData {
                            block_hash: 100,
                            tokens_hash: 42,
                        }],
                    }),
                )
                .unwrap();
        }
        assert!(registry
            .indexer
            .query_by_hash("model", "default", &[LocalBlockHash(42)])
            .unwrap()
            .tenants["default"]
            .contains_key("engine"));

        // A real replay ROUTER exercises registration -> replay -> pool routing.
        let context = zmq::Context::new();
        let router = context.socket(zmq::ROUTER).unwrap();
        router.set_rcvtimeo(5000).unwrap();
        router.set_sndtimeo(5000).unwrap();
        router.set_linger(0).unwrap();
        router.set_ipv6(host == "[::1]").unwrap();
        router.bind(&format!("tcp://{host}:*")).unwrap();
        let replay_endpoint = router.get_last_endpoint().unwrap().unwrap();
        let publisher = tokio::task::spawn_blocking(move || {
            let request = router.recv_multipart(0).unwrap();
            let payload = rmp_serde::to_vec(&(
                0i64,
                vec![serde_json::json!({
                    "event_type": "cleared", "medium": "cpu"
                })],
                0u32,
            ))
            .unwrap();
            for (seq, payload) in [(0u64, payload), (u64::MAX, Vec::new())] {
                router
                    .send_multipart(
                        [
                            request[0].as_slice(),
                            &[],
                            &seq.to_be_bytes(),
                            payload.as_slice(),
                        ],
                        0,
                    )
                    .unwrap();
            }
        });
        let request: RegisterRequest = serde_json::from_value(serde_json::json!({
            "instance_id": "yuanrong-pool-127.0.0.1-model", "dp_rank": 0,
            "type": "vLLM", "store_backend": "YuanRong", "modelname": "model",
            "block_size": 4, "medium_endpoints": {"cpu": format!("tcp://{host}:25558")},
            "replay_endpoint": replay_endpoint
        }))
        .unwrap();
        registry.register(&request).await.unwrap();
        publisher.await.unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(3), async {
            loop {
                match registry
                    .indexer
                    .query_by_hash("model", "default", &[LocalBlockHash(42)])
                {
                    Err(KvConductorError::NoWorkers { .. }) => break,
                    Ok(response) if !response.tenants["default"].contains_key("engine") => break,
                    Ok(_) => {}
                    Err(error) => panic!("unexpected query failure: {error}"),
                }
                tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("pool replay must clear CPU blocks on every DP on the node");
    }

    #[test]
    fn equivalent_ipv6_index_keys_are_removed() {
        let index = HbmIpIndex::default();
        let endpoints =
            |host: &str| HashMap::from([("npu".into(), format!("tcp://[{host}]:5557"))]);
        add_hbm_ip_index_entries(&index, &endpoints("2001:0DB8:0:0:0:0:0:1"), "engine", 1);
        assert_eq!(index.read()["2001:db8::1"], [("engine".into(), 1)]);
        remove_hbm_ip_index_entries(&index, &endpoints("2001:db8::1"), "engine", 1);
        assert!(index.read().is_empty());
    }

    #[test]
    fn test_extract_ip_ipv4() {
        assert_eq!(
            extract_ip_from_endpoint("tcp://10.0.0.1:5557"),
            Some("10.0.0.1".into())
        );
    }

    #[test]
    fn test_extract_ip_ipv6_bracketed() {
        assert_eq!(
            extract_ip_from_endpoint("tcp://[::1]:5557"),
            Some("::1".into())
        );
        assert_eq!(
            extract_ip_from_endpoint("tcp://[2001:db8::1]:15557"),
            Some("2001:db8::1".into())
        );
    }

    #[test]
    fn test_extract_ip_hostname() {
        assert_eq!(
            extract_ip_from_endpoint("tcp://kv-conductor:13333"),
            Some("kv-conductor".into())
        );
    }

    #[test]
    fn test_extract_ip_invalid() {
        assert_eq!(extract_ip_from_endpoint("invalid"), None);
        assert_eq!(extract_ip_from_endpoint("tcp://"), None);
        assert_eq!(extract_ip_from_endpoint("tcp://[:5557"), None);
    }

    #[tokio::test]
    async fn query_without_indexer_does_not_count_tier_miss() {
        let registry = WorkerRegistry::new();
        let req = QueryRequest {
            model: "missing-model".into(),
            cache_identity: None,
            block_size: 4,
            token_ids: vec![1, 2, 3, 4],
            tenant_id: "tenant".into(),
            include_global: true,
        };
        assert!(registry.query(req).await.is_err());
        let text = registry.metrics.render(&ConductorGaugeSnapshot::default());
        assert!(text.contains("kv_conductor_tier_queries_total{tier=\"hbm\",result=\"miss\"} 0"));
        assert!(text.contains("kv_conductor_tier_queries_total{tier=\"any\",result=\"miss\"} 0"));
    }

    fn reg_req(
        id: &str,
        dp: u32,
        m: &str,
        npu: Option<&str>,
        rep: Option<&str>,
    ) -> RegisterRequest {
        let ep = npu
            .map(|e| serde_json::json!({"npu": e}))
            .unwrap_or_else(|| serde_json::json!({}));
        serde_json::from_value(serde_json::json!({
            "instance_id": id, "dp_rank": dp, "modelname": m, "type": "vLLM",
            "store_backend": "Memcache", "block_size": 128, "medium_endpoints": ep, "replay_endpoint": rep,
        }))
        .unwrap()
    }

    fn unreg_req(id: &str, dp_rank: u32) -> UnregisterRequest {
        serde_json::from_value(serde_json::json!({
            "instance_id": id, "dp_rank": dp_rank, "modelname": "m", "block_size": 128, "type": "vLLM",
        }))
        .unwrap()
    }

    async fn reg_ep(
        r: &WorkerRegistry,
        id: &str,
        dp: u32,
        m: &str,
        npu: Option<&str>,
        rep: Option<&str>,
    ) {
        r.register(&reg_req(id, dp, m, npu, rep)).await.unwrap();
    }

    async fn reg_p(r: &WorkerRegistry, id: &str, dp: u32, m: &str, port: u16, rep: Option<&str>) {
        reg_ep(r, id, dp, m, Some(&format!("tcp://127.0.0.1:{port}")), rep).await;
    }

    fn bind_router(zctx: &zmq::Context, timeout_ms: i32) -> (zmq::Socket, String) {
        let mut held = Vec::new();
        loop {
            let s = zctx.socket(zmq::ROUTER).unwrap();
            let _ = (
                s.set_linger(0),
                s.set_rcvtimeo(timeout_ms),
                s.set_sndtimeo(1000),
            );
            s.bind("tcp://127.0.0.1:*").unwrap();
            let ep = s.get_last_endpoint().unwrap().unwrap();
            if !(39000..41000).contains(&ep.rsplit(':').next().unwrap().parse::<u16>().unwrap()) {
                return (s, ep);
            }
            held.push(s);
        }
    }

    async fn send_eof(router: zmq::Socket) -> zmq::Socket {
        tokio::task::spawn_blocking(move || {
            let req = router.recv_multipart(0).expect("expected replay request");
            let eof = u64::MAX.to_be_bytes();
            router
                .send_multipart([req[0].as_slice(), &[], &eof, &[]], 0)
                .unwrap();
            router
        })
        .await
        .unwrap()
    }

    async fn sub_eps(reg: &WorkerRegistry, id: &str, dp: u32) -> Vec<String> {
        let map = reg.zmq_subscribers.read().await;
        map.keys()
            .filter(|k| k.0 == id && k.1 == dp)
            .map(|k| k.2.clone())
            .collect()
    }

    #[tokio::test]
    async fn duplicate_registration_preserves_generation_and_repairs_missing_subscriber() {
        let (reg, id) = (WorkerRegistry::new(), "duplicate-dp");
        let url = "tcp://127.0.0.1:40503";
        let req = reg_req(id, 0, "m", Some(url), None);
        reg.register(&req).await.unwrap();
        let generation = reg.instances.read().await[id].endpoints[&0].generation;
        reg.register(&req).await.unwrap();
        assert_eq!(
            reg.instances.read().await[id].endpoints[&0].generation,
            generation
        );
        let key = (id.to_string(), 0, url.to_string());
        let stale = reg.zmq_subscribers.write().await.remove(&key).unwrap();
        stale.shutdown().await;
        assert!(!stale.is_running());
        reg.zmq_subscribers.write().await.insert(key.clone(), stale);
        reg.register(&req).await.unwrap();
        assert!(reg.zmq_subscribers.read().await[&key].is_running());

        for (_, sub) in reg.take_and_cancel_subscribers(id, 0).await {
            sub.shutdown().await;
        }
        reg.register(&req).await.unwrap();
        assert_eq!(sub_eps(&reg, id, 0).await, vec![url.to_string()]);
        reg.unregister(&unreg_req(id, 0)).await.unwrap();
    }

    #[tokio::test]
    async fn hbm_ip_index_dedups_and_cleans_on_ip_change_or_http_only() {
        let idx: HbmIpIndex = Arc::new(parking_lot::RwLock::new(HashMap::new()));
        let eps = HashMap::from([("npu".into(), "tcp://10.0.0.10:5557".into())]);
        for dp in [0, 0, 1] {
            add_hbm_ip_index_entries(&idx, &eps, "vllm-decode-1", dp);
        }
        assert_eq!(
            idx.read()["10.0.0.10"],
            vec![("vllm-decode-1".into(), 0), ("vllm-decode-1".into(), 1)]
        );

        let (reg, id) = (WorkerRegistry::new(), "vllm-decode-ip-change");
        reg_ep(&reg, id, 0, "m", Some("tcp://10.0.3.1:40501"), None).await;
        assert_eq!(reg.hbm_ip_index.read()["10.0.3.1"], vec![(id.into(), 0)]);
        reg_ep(&reg, id, 0, "m", Some("tcp://10.0.3.2:40501"), None).await;
        assert!(!reg.hbm_ip_index.read().contains_key("10.0.3.1"));
        assert_eq!(reg.hbm_ip_index.read()["10.0.3.2"], vec![(id.into(), 0)]);
        reg_ep(&reg, id, 0, "m", None, None).await;
        assert!(reg.hbm_ip_index.read().is_empty() && reg.zmq_subscribers.read().await.is_empty());
        reg.unregister(&unreg_req(id, 0)).await.unwrap();
    }

    #[tokio::test]
    async fn parallel_shutdown_and_bounded_replay_storm() {
        let reg = Arc::new(WorkerRegistry::new());
        assert_eq!(
            reg.replay_semaphore.available_permits(),
            MAX_CONCURRENT_REPLAYS
        );
        for dp in 0..12u32 {
            reg_p(
                &reg,
                &format!("dec-{}", dp / 4),
                dp % 4,
                "m",
                39000 + dp as u16,
                None,
            )
            .await;
        }
        for is_unreg in [false, true] {
            tokio::time::sleep(std::time::Duration::from_millis(30)).await;
            let (t0, mut js) = (std::time::Instant::now(), tokio::task::JoinSet::new());
            for dp in 0..12u32 {
                let r = Arc::clone(&reg);
                js.spawn(async move {
                    let id = format!("dec-{}", dp / 4);
                    if is_unreg {
                        r.unregister(&unreg_req(&id, dp % 4)).await.unwrap();
                    } else {
                        reg_p(&r, &id, dp % 4, "m", 39300 + dp as u16, None).await;
                    }
                });
            }
            while let Some(res) = js.join_next().await {
                res.unwrap();
            }
            assert!(t0.elapsed() < std::time::Duration::from_millis(800));
        }
        assert!(reg.list_workers().await.is_empty());

        // Bounded replay storm must not starve /metrics.
        for i in 0..48u16 {
            let rep = format!("tcp://127.0.0.1:{}", 39600 + i);
            reg_p(&reg, &format!("storm-{i}"), 0, "m", 39400 + i, Some(&rep)).await;
        }
        tokio::time::sleep(std::time::Duration::from_millis(80)).await;
        let t0 = std::time::Instant::now();
        assert!(reg
            .render_metrics()
            .await
            .contains("kv_conductor_registered_workers"));
        assert!(t0.elapsed() < std::time::Duration::from_millis(500));
        let mut js = tokio::task::JoinSet::new();
        for i in 0..48u16 {
            let r = Arc::clone(&reg);
            js.spawn(async move {
                let _ = r.unregister(&unreg_req(&format!("storm-{i}"), 0)).await;
            });
        }
        while js.join_next().await.is_some() {}
    }

    #[tokio::test]
    async fn stale_queued_replay_skips_unregister_partial_dp_and_changed_reg() {
        let (reg, zctx) = (Arc::new(WorkerRegistry::new()), zmq::Context::new());
        let [(r0, e0), (r1, e1), (r2, e2), (r3, e3), (r4, e4), (r5, e5)] =
            [0; 6].map(|_| bind_router(&zctx, 250));
        let permits = reg
            .replay_semaphore
            .acquire_many(MAX_CONCURRENT_REPLAYS as u32)
            .await
            .unwrap();

        // (a) Full unregister; (b) partial-DP unregister; (c) changed replay_ep;
        // (d) in-place store_backend change keeping replay_ep (gen bump);
        // (e) unregister+re-reg ABA; (f) idempotent same-DP/URL retry while queued.
        reg_p(&reg, "s-full", 0, "m", 39991, Some(&e0)).await;
        reg.unregister(&unreg_req("s-full", 0)).await.unwrap();
        reg_p(&reg, "s-part", 0, "m", 40100, Some(&e1)).await;
        reg_p(&reg, "s-part", 1, "m", 40101, None).await;
        reg.unregister(&unreg_req("s-part", 0)).await.unwrap();
        reg_p(&reg, "s-ep", 0, "ma", 40110, Some(&e2)).await;
        reg_p(&reg, "s-ep", 0, "ma", 40111, Some("tcp://127.0.0.1:40199")).await;
        reg_p(&reg, "s-mod", 0, "ma", 40120, Some(&e3)).await;
        let mut r_changed = reg_req("s-mod", 0, "ma", Some("tcp://127.0.0.1:40120"), Some(&e3));
        r_changed.store_backend = "Mooncake".to_string();
        reg.register(&r_changed).await.unwrap();
        reg_p(&reg, "s-aba", 0, "m", 40121, Some(&e4)).await;
        reg.unregister(&unreg_req("s-aba", 0)).await.unwrap();
        reg_p(&reg, "s-aba", 0, "m", 40121, Some(&e4)).await;
        reg_p(&reg, "s-idem", 0, "m", 40122, Some(&e5)).await;
        reg_p(&reg, "s-idem", 0, "m", 40122, Some(&e5)).await;

        drop(permits);
        tokio::time::sleep(std::time::Duration::from_millis(80)).await;
        for (tag, r) in [("full", &r0), ("part", &r1), ("ep", &r2), ("mod", &r3)] {
            assert!(r.recv_multipart(0).is_err(), "stale replay ({tag})");
        }
        // ABA & idempotent-retry cases: each replays exactly once (never lost, never duplicated).
        for (tag, router) in [("aba", r4), ("idem", r5)] {
            let router = send_eof(router).await;
            let dup = tokio::task::spawn_blocking(move || router.recv_multipart(0))
                .await
                .unwrap();
            assert!(dup.is_err(), "duplicate replay ({tag})");
        }
        for (id, dp) in [
            ("s-part", 1),
            ("s-ep", 0),
            ("s-mod", 0),
            ("s-aba", 0),
            ("s-idem", 0),
        ] {
            let _ = reg.unregister(&unreg_req(id, dp)).await;
        }
    }

    #[tokio::test]
    async fn concurrent_same_dp_lifecycle_races_leave_consistent_state() {
        let reg = Arc::new(WorkerRegistry::new());
        // (a) Race register vs unregister on same (inst, dp) across 8 iterations (R-3).
        for i in 0..8u32 {
            let e1 = format!("tcp://10.0.1.1:{}", 40200 + i);
            let e2 = format!("tcp://10.0.1.1:{}", 40300 + i);
            reg_ep(&reg, "race", 0, "m", Some(&e1), None).await;
            let (req, unreg) = (
                reg_req("race", 0, "m", Some(&e2), None),
                unreg_req("race", 0),
            );
            let (a, b) = tokio::join!(reg.register(&req), reg.unregister(&unreg));
            assert!(a.is_ok() && b.is_ok());
            let present = reg.instances.read().await.contains_key("race");
            assert_eq!(sub_eps(&reg, "race", 0).await.len(), usize::from(present));
            assert_eq!(reg.hbm_ip_index.read().contains_key("10.0.1.1"), present);
        }
        let _ = reg.unregister(&unreg_req("race", 0)).await;

        // (b) Race register(epA) vs register(epB) on same (inst, dp) -> single sub & IP (R-3).
        reg_ep(&reg, "ep-race", 0, "m", Some("tcp://10.0.2.1:40401"), None).await;
        let ra = reg_req("ep-race", 0, "m", Some("tcp://10.0.2.2:40402"), None);
        let rb = reg_req("ep-race", 0, "m", Some("tcp://10.0.2.3:40403"), None);
        let (a, b) = tokio::join!(reg.register(&ra), reg.register(&rb));
        assert!(a.is_ok() && b.is_ok());
        let win =
            reg.instances.read().await["ep-race"].endpoints[&0].medium_endpoints["npu"].clone();
        let ips: Vec<_> = reg.hbm_ip_index.read().keys().cloned().collect();
        assert_eq!(sub_eps(&reg, "ep-race", 0).await, vec![win.clone()]);
        assert_eq!(ips, vec![extract_ip_from_endpoint(&win).unwrap()]);
        reg.unregister(&unreg_req("ep-race", 0)).await.unwrap();
        assert!(reg.hbm_ip_index.read().is_empty() && reg.zmq_subscribers.read().await.is_empty());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn multi_dp_startup_replay_per_dp_and_deduplicates_rereg_and_shared_url() {
        let (reg, ctx) = (Arc::new(WorkerRegistry::new()), zmq::Context::new());
        let [(r_dp0, ep0), (r_dp1, ep1), (r_dp2, ep2)] = [0; 3].map(|_| bind_router(&ctx, 2000));

        // Distinct per-DP replay endpoints: BOTH dp=0 and dp=1 trigger initial startup replay.
        reg_ep(&reg, "mdp", 0, "m", None, Some(&ep0)).await;
        reg_ep(&reg, "mdp", 1, "m", None, Some(&ep1)).await;
        let (r_dp0, r_dp1) = tokio::join!(send_eof(r_dp0), send_eof(r_dp1));

        // Re-registering dp=0 and adding dp=2 with shared ep0 must NOT duplicate replay.
        r_dp0.set_rcvtimeo(120).unwrap();
        reg_ep(&reg, "mdp", 0, "m", None, Some(&ep0)).await;
        reg_ep(&reg, "mdp", 2, "m", None, Some(&ep0)).await;
        let dup = tokio::task::spawn_blocking(move || r_dp0.recv_multipart(0))
            .await
            .unwrap();
        assert!(dup.is_err(), "duplicate replay on {ep0}: {dup:?}");

        // Unregistering + re-registering dp=1 replays once to recover its HBM.
        reg.unregister(&unreg_req("mdp", 1)).await.unwrap();
        reg_ep(&reg, "mdp", 1, "m", None, Some(&ep1)).await;
        let _r_dp1 = send_eof(r_dp1).await;

        // In-place replay_endpoint switch (ep1 -> ep2) without unregister replays ep2.
        reg_ep(&reg, "mdp", 1, "m", None, Some(&ep2)).await;
        let _r_dp2 = send_eof(r_dp2).await;

        // Replay default_media never mixes Npu with Cpu/Disk (safe for v0 & v1 identity).
        let mixed = HashMap::from([(
            "tcp://10.0.0.1:5557".to_string(),
            vec![StorageMedium::Npu, StorageMedium::Cpu, StorageMedium::Disk],
        )]);
        assert_eq!(
            replay_default_media(false, &mixed),
            vec![StorageMedium::Npu]
        );
        assert_eq!(
            replay_default_media(true, &mixed),
            vec![StorageMedium::Cpu, StorageMedium::Disk]
        );
        assert_eq!(
            replay_default_media(true, &HashMap::new()),
            vec![StorageMedium::Cpu]
        );
        for dp in [0, 1, 2] {
            let _ = reg.unregister(&unreg_req("mdp", dp)).await;
        }
    }
}
