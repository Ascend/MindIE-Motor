// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! ZMQ subscriber for KV event ingestion.
//!
//! Connects to engine-side ZMQ PUB sockets, receives multi-part msgpack
//! messages, and delegates event parsing and application to the [`events`]
//! module.  Supports Mooncake Master and Memcache MetaService (pool
//! backends) and vLLM engine (native msgspec) event formats.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use tokio_util::sync::CancellationToken;

use crate::backend::MatchMode;
use crate::error::KvConductorError;
use crate::events::{self, PoolEvent};
use crate::indexer::Indexer;
use crate::metrics::{ConductorMetrics, MetricEventSource, MetricEventStatus};
use crate::protocols::{HbmIpIndex, StorageMedium};

/// Wire format emitted by the publisher connected to a subscriber.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum EventSource {
    /// Native vLLM/SGLang engine events.
    Engine,
    /// Mooncake/Memcache/YuanRong pool events.
    Pool,
}

/// Select the wire format for a subscriber from the registered media.
pub(crate) fn event_source_for_media(media: &[StorageMedium]) -> EventSource {
    if media
        .iter()
        .any(|medium| matches!(medium, StorageMedium::Cpu | StorageMedium::Disk))
    {
        EventSource::Pool
    } else {
        EventSource::Engine
    }
}

/// Maximum backoff delay between reconnection attempts.
const MAX_RETRY_DELAY: Duration = Duration::from_secs(30);
/// Initial backoff delay.
const INITIAL_RETRY_DELAY: Duration = Duration::from_millis(100);

/// A ZMQ subscriber that connects to one KV event publisher endpoint.
///
/// Spawns a background task that reads multi-part ZMQ messages, parses them
/// as msgpack, normalizes events, and applies them to the indexer.
///
/// **Important:** Call [`shutdown`] and `.await` it before dropping to ensure
/// the background thread exits cleanly. Dropping without shutdown cancels
/// the token but does not block on thread termination.
pub struct ZmqSubscriber {
    cancel: CancellationToken,
    /// Set to `true` when the subscriber loop exits.
    stopped: Arc<AtomicBool>,
}

fn metric_source_for(event_source: EventSource) -> MetricEventSource {
    match event_source {
        EventSource::Engine => MetricEventSource::ZmqEngine,
        EventSource::Pool => MetricEventSource::ZmqPool,
    }
}

impl ZmqSubscriber {
    /// Create a new ZMQ subscriber and spawn a background task.
    #[allow(clippy::too_many_arguments)]
    pub fn connect(
        endpoint: String,
        model_name: String,
        tenant_id: String,
        indexer: Arc<Indexer>,
        block_size: u32,
        backend_id: String,
        dp_rank: u32,
        default_media: Vec<StorageMedium>,
        event_source: EventSource,
        match_mode: MatchMode,
        hbm_ip_index: Option<crate::protocols::HbmIpIndex>,
    ) -> Result<Self, KvConductorError> {
        Self::connect_with_metrics(
            endpoint,
            model_name,
            tenant_id,
            indexer,
            block_size,
            backend_id,
            dp_rank,
            default_media,
            event_source,
            match_mode,
            hbm_ip_index,
            None,
        )
    }

    /// Create a new ZMQ subscriber with optional metrics reporting.
    #[allow(clippy::too_many_arguments)]
    pub fn connect_with_metrics(
        endpoint: String,
        model_name: String,
        tenant_id: String,
        indexer: Arc<Indexer>,
        block_size: u32,
        backend_id: String,
        dp_rank: u32,
        default_media: Vec<StorageMedium>,
        event_source: EventSource,
        match_mode: MatchMode,
        hbm_ip_index: Option<crate::protocols::HbmIpIndex>,
        metrics: Option<Arc<ConductorMetrics>>,
    ) -> Result<Self, KvConductorError> {
        let cancel = CancellationToken::new();
        let cancel_clone = cancel.clone();
        let stopped = Arc::new(AtomicBool::new(false));
        let stopped_clone = stopped.clone();

        tracing::info!(
            %endpoint, %model_name, %tenant_id, %backend_id, dp_rank,
            block_size,
            event_source = ?event_source,
            "ZMQ subscriber starting"
        );

        tokio::task::spawn_blocking(move || {
            subscriber_loop_with_reconnect(
                endpoint,
                model_name,
                tenant_id,
                indexer,
                block_size,
                backend_id,
                dp_rank,
                default_media,
                event_source,
                match_mode,
                hbm_ip_index,
                metrics,
                cancel_clone,
            );
            stopped_clone.store(true, Ordering::Release);
        });

        Ok(Self { cancel, stopped })
    }

    /// Whether the background ZMQ subscriber loop is still running.
    pub fn is_running(&self) -> bool {
        !self.stopped.load(Ordering::Acquire)
    }

    /// Cancel the subscriber and wait for its background task to exit.
    ///
    /// Sets the cancellation token, then polls `stopped` until the
    /// `spawn_blocking` loop acknowledges completion (5 s timeout).
    pub async fn shutdown(&self) {
        self.cancel.cancel();
        let start = std::time::Instant::now();
        loop {
            if self.stopped.load(Ordering::Acquire) {
                return;
            }
            if start.elapsed() > Duration::from_secs(5) {
                tracing::warn!("subscriber shutdown timed out");
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// Create and configure a ZMQ SUB socket connected to `endpoint`.
    pub(crate) fn create_socket(
        _ctx: &zmq::Context,
        endpoint: &str,
    ) -> Result<zmq::Socket, KvConductorError> {
        let socket = _ctx
            .socket(zmq::SUB)
            .map_err(|e| KvConductorError::Internal(format!("ZMQ SUB socket: {e}")))?;

        socket
            .set_ipv6(true)
            .map_err(|e| KvConductorError::Internal(format!("ZMQ SUB IPv6: {e}")))?;
        socket
            .connect(endpoint)
            .map_err(|e| KvConductorError::Internal(format!("ZMQ connect to {endpoint}: {e}")))?;

        socket
            .set_subscribe(b"")
            .map_err(|e| KvConductorError::Internal(format!("ZMQ subscribe: {e}")))?;

        socket
            .set_rcvtimeo(500)
            .map_err(|e| KvConductorError::Internal(format!("ZMQ rcvtimeo: {e}")))?;

        Ok(socket)
    }
}

impl Drop for ZmqSubscriber {
    fn drop(&mut self) {
        self.cancel.cancel();
        // Don't block in Drop — the spawned task will notice the cancel
        // and set `stopped` on its own.  If the subscriber was removed
        // from the registry without awaiting `shutdown()`, the task
        // still cleans up eventually.
    }
}

// ---------------------------------------------------------------------------
// Connection / reconnection loop
// ---------------------------------------------------------------------------

/// Outer loop: reconnect on fatal errors with exponential backoff.
#[allow(clippy::too_many_arguments)]
fn subscriber_loop_with_reconnect(
    endpoint: String,
    model_name: String,
    tenant_id: String,
    indexer: Arc<Indexer>,
    block_size: u32,
    backend_id: String,
    dp_rank: u32,
    default_media: Vec<StorageMedium>,
    event_source: EventSource,
    match_mode: MatchMode,
    hbm_ip_index: Option<crate::protocols::HbmIpIndex>,
    metrics: Option<Arc<ConductorMetrics>>,
    cancel: CancellationToken,
) {
    let mut retry_delay = INITIAL_RETRY_DELAY;
    let ctx = zmq::Context::new();
    let metric_source = metric_source_for(event_source);

    loop {
        if cancel.is_cancelled() {
            break;
        }

        match ZmqSubscriber::create_socket(&ctx, &endpoint) {
            Ok(socket) => {
                tracing::info!(%endpoint, %backend_id, dp_rank, "ZMQ subscriber connected");
                retry_delay = INITIAL_RETRY_DELAY;

                subscriber_loop(
                    socket,
                    model_name.clone(),
                    tenant_id.clone(),
                    indexer.clone(),
                    block_size,
                    backend_id.clone(),
                    dp_rank,
                    default_media.clone(),
                    event_source,
                    match_mode,
                    hbm_ip_index.clone(),
                    metrics.clone(),
                    cancel.clone(),
                );

                if cancel.is_cancelled() {
                    break;
                }
            }
            Err(e) => {
                tracing::warn!(%endpoint, %backend_id, dp_rank, error = %e, "ZMQ connect failed");
            }
        }

        if cancel.is_cancelled() {
            break;
        }

        if let Some(ref m) = metrics {
            m.record_zmq_reconnect(metric_source);
        }

        tracing::warn!(
            %endpoint, %backend_id, dp_rank,
            delay_ms = retry_delay.as_millis(),
            "ZMQ reconnecting"
        );
        std::thread::sleep(retry_delay);
        retry_delay = (retry_delay * 2).min(MAX_RETRY_DELAY);
    }

    tracing::info!(%backend_id, dp_rank, "ZMQ subscriber reconnecting task shut down");
}

/// Background event loop: receive msgpack batches, normalize, apply to indexer.
#[allow(clippy::too_many_arguments)]
fn subscriber_loop(
    socket: zmq::Socket,
    model_name: String,
    tenant_id: String,
    indexer: Arc<Indexer>,
    _block_size: u32,
    backend_id: String,
    dp_rank: u32,
    default_media: Vec<StorageMedium>,
    event_source: EventSource,
    match_mode: MatchMode,
    hbm_ip_index: Option<crate::protocols::HbmIpIndex>,
    metrics: Option<Arc<ConductorMetrics>>,
    cancel: CancellationToken,
) {
    let mut batch_count: u64 = 0;
    let mut event_count: u64 = 0;
    let mut parse_errors: u64 = 0;
    let mut last_seq: Option<u64> = None;
    let metric_source = metric_source_for(event_source);

    loop {
        if cancel.is_cancelled() {
            tracing::info!(
                %backend_id, dp_rank,
                batches = batch_count, events = event_count, parse_errors,
                "ZMQ subscriber shutting down"
            );
            break;
        }

        // Receive 3-part ZMQ message atomically: [topic] [seq] [payload].
        // ZMQ PUB-SUB guarantees atomic delivery of multipart messages —
        // recv_multipart avoids protocol desync where a partial read
        // leaves leftover frames in the socket buffer.
        let parts = match socket.recv_multipart(zmq::DONTWAIT) {
            Ok(parts) => parts,
            Err(e) => {
                if zmq_errno_reasonable(&e) {
                    continue;
                }
                tracing::error!(%backend_id, dp_rank, "ZMQ recv error: {e}");
                break;
            }
        };

        if parts.len() < 3 {
            if let Some(ref m) = metrics {
                m.record_event(metric_source, MetricEventStatus::Dropped, 1);
            }
            tracing::warn!(
                %backend_id, dp_rank,
                part_count = parts.len(),
                "ZMQ recv: expected 3-part message, got {} parts — skipping",
                parts.len()
            );
            continue;
        }

        if parts[1].len() == 8 {
            if let Some(ref m) = metrics {
                if let Ok(seq_arr) = <[u8; 8]>::try_from(parts[1].as_slice()) {
                    let seq = u64::from_be_bytes(seq_arr);
                    m.observe_sequence(metric_source, &mut last_seq, seq);
                }
            }
        }

        process_payload(
            &parts[2],
            &indexer,
            &model_name,
            &tenant_id,
            &backend_id,
            _block_size,
            dp_rank,
            &default_media,
            event_source,
            match_mode,
            &hbm_ip_index,
            metrics.as_deref(),
            metric_source,
            &mut batch_count,
            &mut event_count,
            &mut parse_errors,
        );
    }
}

/// Dispatch a single msgpack payload to the correct format parser.
#[allow(clippy::too_many_arguments)]
fn process_payload(
    payload_msg: &[u8],
    indexer: &Indexer,
    model_name: &str,
    tenant_id: &str,
    backend_id: &str,
    block_size: u32,
    dp_rank: u32,
    default_media: &[StorageMedium],
    event_source: EventSource,
    match_mode: MatchMode,
    hbm_ip_index: &Option<crate::protocols::HbmIpIndex>,
    metrics: Option<&ConductorMetrics>,
    metric_source: MetricEventSource,
    batch_count: &mut u64,
    event_count: &mut u64,
    parse_errors: &mut u64,
) {
    let payload_bytes: &[u8] = payload_msg;

    // Log the first byte so we can see which msgpack type is arriving.
    let source = match event_source {
        EventSource::Engine => "engine",
        EventSource::Pool => "pool",
    };
    let (_, backend) = subscriber_source_backend(backend_id);
    tracing::trace!(
        %backend_id, dp_rank,
        source,
        backend,
        len = payload_bytes.len(),
        b0 = format!("0x{:02x}", payload_bytes.first().copied().unwrap_or(0)),
        b1 = format!("0x{:02x}", payload_bytes.get(1).copied().unwrap_or(0)),
        "kv_event received"
    );

    // Dispatch on the msgpack first byte: Memcache publishes a fixmap
    // (`{"events": [...]}`), while vLLM and Mooncake publish arrays
    // (`[ts, events, dp_rank]`). Parsing Memcache batches directly by shape
    // avoids futile vLLM/Mooncake attempts (and their log noise) on every
    // Memcache batch.
    let is_memcache_map = matches!(
        payload_bytes.first(),
        Some(0x80..=0x8f) | Some(0xde) | Some(0xdf)
    );

    if event_source == EventSource::Pool && is_memcache_map {
        // Format 3 — Memcache KvEvent batch: {"events": [PoolEvent, ...]}
        if let Ok(batch) = rmp_serde::from_slice::<events::MemcacheEventBatch>(payload_bytes) {
            *batch_count += 1;
            let mut batch_had_error = false;
            if let Some(m) = metrics {
                m.record_event(
                    metric_source,
                    MetricEventStatus::Received,
                    batch.events.len() as u64,
                );
            }
            tracing::debug!(
                %backend_id, dp_rank,
                num_events = batch.events.len(),
                event_backend_id = %batch
                    .events
                    .first()
                    .and_then(|e| e.backend_id.as_deref())
                    .unwrap_or(""),
                "kv_event parsed backend=memcache"
            );
            for zmq_event in &batch.events {
                *event_count += 1;
                // Log the event's own backend_id (the originating LocalService's
                // Pod IP) — distinct from the subscriber's `backend_id` context.
                tracing::trace!(
                    %backend_id, dp_rank,
                    event_backend_id = %zmq_event.backend_id.as_deref().unwrap_or(""),
                    event_type = %zmq_event.event_type.as_deref().unwrap_or("unknown"),
                    medium = %zmq_event.medium.as_deref().unwrap_or(""),
                    "kv_event event_parsed backend=memcache"
                );
                if let Err(e) = events::apply_pool_event(
                    indexer,
                    zmq_event,
                    model_name,
                    tenant_id,
                    backend_id,
                    dp_rank,
                    default_media,
                    match_mode,
                    hbm_ip_index,
                ) {
                    *parse_errors += 1;
                    batch_had_error = true;
                    if let Some(m) = metrics {
                        m.record_event(metric_source, MetricEventStatus::ApplyError, 1);
                    }
                    tracing::warn!(%backend_id, dp_rank, event_id = zmq_event.event_id, "{e}");
                } else if let Some(m) = metrics {
                    m.record_event(metric_source, MetricEventStatus::Applied, 1);
                }
            }
            if let Some(m) = metrics {
                m.record_event_batch(metric_source, !batch_had_error);
            }
        } else {
            *parse_errors += 1;
            if let Some(m) = metrics {
                m.record_event(metric_source, MetricEventStatus::ParseError, 1);
                m.record_event_batch(metric_source, false);
            }
            log_unparsed_payload(backend_id, dp_rank, payload_bytes, "kv_event dropped");
        }
    } else if event_source == EventSource::Engine {
        // Format 1 — vLLM msgspec batch: [ts, events: [...], dp_rank]
        if let Some((vllm_events, _bdp)) = events::parse_vllm_batch(payload_bytes) {
            *batch_count += 1;
            let mut batch_had_error = false;
            if let Some(m) = metrics {
                m.record_event(
                    metric_source,
                    MetricEventStatus::Received,
                    vllm_events.len() as u64,
                );
            }
            for vllm_event in &vllm_events {
                *event_count += 1;
                if let Err(e) = events::apply_vllm_event(
                    indexer,
                    vllm_event,
                    model_name,
                    tenant_id,
                    backend_id,
                    dp_rank,
                    default_media,
                    match_mode,
                    hbm_ip_index,
                    block_size,
                ) {
                    *parse_errors += 1;
                    batch_had_error = true;
                    if let Some(m) = metrics {
                        m.record_event(metric_source, MetricEventStatus::ApplyError, 1);
                    }
                    tracing::warn!(%backend_id, dp_rank, "kv_event apply_error backend=vllm: {e}");
                } else if let Some(m) = metrics {
                    m.record_event(metric_source, MetricEventStatus::Applied, 1);
                }
            }
            if let Some(m) = metrics {
                m.record_event_batch(metric_source, !batch_had_error);
            }
        } else {
            *parse_errors += 1;
            if let Some(m) = metrics {
                m.record_event(metric_source, MetricEventStatus::ParseError, 1);
                m.record_event_batch(metric_source, false);
            }
            log_unparsed_payload(
                backend_id,
                dp_rank,
                payload_bytes,
                "engine kv_event dropped",
            );
        }
    } else if event_source == EventSource::Pool {
        // Format 2 — Mooncake/YuanRong pool backend batch: (timestamp_ms, events_vec, dp_rank).
        if let Ok((_timestamp, events_vec, bdp)) =
            rmp_serde::from_slice::<(i64, Vec<PoolEvent>, u32)>(payload_bytes)
        {
            *batch_count += 1;
            let mut batch_had_error = false;
            if let Some(m) = metrics {
                m.record_event(
                    metric_source,
                    MetricEventStatus::Received,
                    events_vec.len() as u64,
                );
            }
            tracing::debug!(
                %backend_id, dp_rank, bdp,
                num_events = events_vec.len(),
                "kv_event parsed backend=mooncake/yuanrong"
            );
            for zmq_event in &events_vec {
                *event_count += 1;
                if let Err(e) = events::apply_pool_event(
                    indexer,
                    zmq_event,
                    model_name,
                    tenant_id,
                    backend_id,
                    dp_rank,
                    default_media,
                    match_mode,
                    hbm_ip_index,
                ) {
                    *parse_errors += 1;
                    batch_had_error = true;
                    if let Some(m) = metrics {
                        m.record_event(metric_source, MetricEventStatus::ApplyError, 1);
                    }
                    tracing::warn!(%backend_id, dp_rank, event_id = zmq_event.event_id, "{e}");
                } else if let Some(m) = metrics {
                    m.record_event(metric_source, MetricEventStatus::Applied, 1);
                }
            }
            if let Some(m) = metrics {
                m.record_event_batch(metric_source, !batch_had_error);
            }
        }
        // All array formats rejected
        else {
            *parse_errors += 1;
            if let Some(m) = metrics {
                m.record_event(metric_source, MetricEventStatus::ParseError, 1);
                m.record_event_batch(metric_source, false);
            }
            log_unparsed_payload(backend_id, dp_rank, payload_bytes, "kv_event dropped");
        }
    }
}

/// Infer the event source/backend from the subscriber's `backend_id` context
/// (e.g. `vllm-prefill-2` → engine/vllm, `memcache-pool` → pool/memcache).
fn subscriber_source_backend(backend_id: &str) -> (&'static str, &'static str) {
    if backend_id.starts_with("vllm-") || backend_id.starts_with("sglang-") {
        ("engine", "vllm")
    } else if backend_id.starts_with("memcache") {
        ("pool", "memcache")
    } else if backend_id.starts_with("mooncake") {
        ("pool", "mooncake")
    } else {
        ("pool", "pool")
    }
}

/// Log an unparsable ZMQ payload with a hex preview and msgpack type hint.
fn log_unparsed_payload(backend_id: &str, dp_rank: u32, payload_bytes: &[u8], message: &str) {
    let (source, backend) = subscriber_source_backend(backend_id);
    let preview: String = payload_bytes
        .iter()
        .take(32)
        .map(|b| format!("{:02x}", b))
        .collect::<Vec<_>>()
        .join(" ");
    // Decode the msgpack type marker for diagnostics.
    let type_hint = match payload_bytes.first().copied() {
        Some(0x93) => "3-element fixarray",
        Some(0x92) => "2-element fixarray",
        Some(0x91) => "1-element fixarray",
        Some(0x80..=0x8f) => "fixmap",
        Some(0xdc) | Some(0xdd) => "array",
        Some(0xde) | Some(0xdf) => "map",
        _ => "unknown",
    };
    tracing::warn!(
        %backend_id, dp_rank,
        source,
        backend,
        payload_len = payload_bytes.len(),
        type_hint,
        preview = %preview,
        "{message}"
    );
}

fn zmq_errno_reasonable(e: &zmq::Error) -> bool {
    matches!(e, zmq::Error::EAGAIN | zmq::Error::EINTR)
}

// ---------------------------------------------------------------------------
// Replay on registration
// ---------------------------------------------------------------------------

/// Connect to a vLLM engine's replay endpoint and request all buffered
/// KV events, applying them to the indexer.
///
/// vLLM's `ZmqEventPublisher` binds a ZMQ ROUTER on `replay_endpoint`.
/// The protocol:
///   1. DEALER sends  `[b"", start_seq: u64 BE]`
///   2. ROUTER replies `[b"", seq: u64 BE, msgpack_payload]` per buffered batch
///   3. End-of-stream: seq == 0xFFFFFFFFFFFFFFFF (-1 as signed i64)
///
/// Called during `/register` when the registration payload includes
/// a `replay_endpoint` field. Invoked via `spawn_blocking` from the
/// registration handler (offloaded to a dedicated thread).
#[allow(clippy::too_many_arguments)]
pub fn replay_events(
    replay_endpoint: &str,
    model_name: &str,
    tenant_id: &str,
    _block_size: u32,
    indexer: &Indexer,
    backend_id: &str,
    event_source: EventSource,
    match_mode: MatchMode,
    hbm_ip_index: &Option<HbmIpIndex>,
) {
    replay_events_with_metrics(
        replay_endpoint,
        model_name,
        tenant_id,
        _block_size,
        indexer,
        backend_id,
        event_source,
        match_mode,
        hbm_ip_index,
        None,
    );
}

/// Replay buffered KV events with optional metrics reporting.
#[allow(clippy::too_many_arguments)]
pub fn replay_events_with_metrics(
    replay_endpoint: &str,
    model_name: &str,
    tenant_id: &str,
    _block_size: u32,
    indexer: &Indexer,
    backend_id: &str,
    event_source: EventSource,
    match_mode: MatchMode,
    hbm_ip_index: &Option<HbmIpIndex>,
    metrics: Option<&ConductorMetrics>,
) {
    let ctx = zmq::Context::new();
    let socket = match ctx.socket(zmq::DEALER) {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(%replay_endpoint, "replay: failed to create DEALER socket: {e}");
            return;
        }
    };
    if let Err(e) = socket.set_ipv6(true) {
        tracing::warn!(%replay_endpoint, "replay: failed to enable IPv6: {e}");
        return;
    }
    if let Err(e) = socket.connect(replay_endpoint) {
        tracing::warn!(%replay_endpoint, "replay: connect failed: {e}");
        return;
    }
    let _ = socket.set_rcvtimeo(2000);
    let _ = socket.set_sndtimeo(2000);

    let start_seq: u64 = 0;
    let seq_be = start_seq.to_be_bytes();
    if socket.send(&b""[..], zmq::SNDMORE).is_err() || socket.send(&seq_be[..], 0).is_err() {
        tracing::warn!(%replay_endpoint, "replay: send request failed");
        return;
    }
    tracing::info!(%replay_endpoint, %backend_id, "replay: requested from seq=0");

    let mut batch_count: u64 = 0;
    let mut event_count: u64 = 0;
    let mut last_seq: Option<u64> = None;
    loop {
        let delim = match socket.recv_msg(0) {
            Ok(m) => m,
            Err(_) => break,
        };
        let seq_msg = match socket.recv_msg(0) {
            Ok(m) => m,
            Err(_) => break,
        };
        let payload_msg = match socket.recv_msg(0) {
            Ok(m) => m,
            Err(_) => break,
        };
        drop(delim);

        let seq_bytes: &[u8] = &seq_msg;
        if seq_bytes.len() != 8 {
            if let Some(m) = metrics {
                m.record_event(MetricEventSource::Replay, MetricEventStatus::Dropped, 1);
            }
            tracing::warn!(%replay_endpoint, "replay: bad seq len {}", seq_bytes.len());
            break;
        }
        let seq = u64::from_be_bytes(seq_bytes.try_into().unwrap());
        if seq == u64::MAX {
            tracing::info!(%replay_endpoint, batches = batch_count, events = event_count,
                           "replay: complete");
            break;
        }
        if let Some(m) = metrics {
            m.observe_sequence(MetricEventSource::Replay, &mut last_seq, seq);
        }

        let payload_bytes: &[u8] = &payload_msg;

        // Pool replay uses the same wire-format dispatch as live pool ingestion.
        // Untagged pool maps must not be accepted as unknown vLLM events.
        if event_source == EventSource::Pool {
            let mut parse_errors = 0;
            process_payload(
                payload_bytes,
                indexer,
                model_name,
                tenant_id,
                backend_id,
                _block_size,
                0,
                &[],
                event_source,
                match_mode,
                hbm_ip_index,
                metrics,
                MetricEventSource::Replay,
                &mut batch_count,
                &mut event_count,
                &mut parse_errors,
            );
            continue;
        }

        // Engine replay: vLLM first, then the legacy pool batch fallback.
        if let Some((vllm_events, bdp)) = events::parse_vllm_batch(payload_bytes) {
            batch_count += 1;
            let mut batch_had_error = false;
            if let Some(m) = metrics {
                m.record_event(
                    MetricEventSource::Replay,
                    MetricEventStatus::Received,
                    vllm_events.len() as u64,
                );
            }
            for vllm_event in &vllm_events {
                event_count += 1;
                if let Err(e) = events::apply_vllm_event(
                    indexer,
                    vllm_event,
                    model_name,
                    tenant_id,
                    backend_id,
                    bdp,
                    &[],
                    match_mode,
                    hbm_ip_index,
                    _block_size,
                ) {
                    batch_had_error = true;
                    if let Some(m) = metrics {
                        m.record_event(MetricEventSource::Replay, MetricEventStatus::ApplyError, 1);
                    }
                    tracing::warn!(%replay_endpoint, "replay vLLM event apply error: {e}");
                } else if let Some(m) = metrics {
                    m.record_event(MetricEventSource::Replay, MetricEventStatus::Applied, 1);
                }
            }
            if let Some(m) = metrics {
                m.record_event_batch(MetricEventSource::Replay, !batch_had_error);
            }
        } else if let Ok((_ts, events_vec, bdp)) =
            rmp_serde::from_slice::<(i64, Vec<PoolEvent>, u32)>(payload_bytes)
        {
            batch_count += 1;
            let mut batch_had_error = false;
            if let Some(m) = metrics {
                m.record_event(
                    MetricEventSource::Replay,
                    MetricEventStatus::Received,
                    events_vec.len() as u64,
                );
            }
            for zmq_event in &events_vec {
                event_count += 1;
                if let Err(e) = events::apply_pool_event(
                    indexer,
                    zmq_event,
                    model_name,
                    tenant_id,
                    backend_id,
                    bdp,
                    &[],
                    match_mode,
                    hbm_ip_index,
                ) {
                    batch_had_error = true;
                    if let Some(m) = metrics {
                        m.record_event(MetricEventSource::Replay, MetricEventStatus::ApplyError, 1);
                    }
                    tracing::warn!(%replay_endpoint, event_id = zmq_event.event_id,
                                   "replay apply error: {e}");
                } else if let Some(m) = metrics {
                    m.record_event(MetricEventSource::Replay, MetricEventStatus::Applied, 1);
                }
            }
            if let Some(m) = metrics {
                m.record_event_batch(MetricEventSource::Replay, !batch_had_error);
            }
        } else {
            if let Some(m) = metrics {
                m.record_event(MetricEventSource::Replay, MetricEventStatus::ParseError, 1);
                m.record_event_batch(MetricEventSource::Replay, false);
            }
            tracing::warn!(%replay_endpoint, "replay msgpack parse error: unknown format");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{event_source_for_media, EventSource};
    use crate::protocols::StorageMedium;

    #[test]
    fn cpu_and_disk_subscribers_use_pool_wire_format() {
        assert_eq!(
            event_source_for_media(&[StorageMedium::Cpu]),
            EventSource::Pool
        );
        assert_eq!(
            event_source_for_media(&[StorageMedium::Disk]),
            EventSource::Pool
        );
        assert_eq!(
            event_source_for_media(&[StorageMedium::Npu]),
            EventSource::Engine
        );
    }
}
