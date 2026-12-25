// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Axum HTTP server for the KV conductor.
//!
//! Provides the following endpoints:
//! - `POST /register`       — Register a worker instance
//! - `POST /unregister`     — Unregister a worker instance
//! - `POST /query`          — Query KV cache matched blocks by token IDs
//! - `POST /query_by_hash`  — Query KV cache matched blocks by pre-computed hashes
//! - `POST /events`         — Ingest KV cache events from workers
//! - `GET /health`          — Health check
//! - `GET /workers`         — List registered workers (debug)
//! - `GET /metrics`         — Prometheus metrics endpoint

use std::sync::Arc;
use std::time::Instant;

use axum::{
    body::Bytes,
    extract::{Request, State},
    http::{header, HeaderMap, HeaderValue, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use tower_http::cors::{Any, CorsLayer};
use tower_http::trace::TraceLayer;

/// Maximum request body size (64 MB). Large queries (402400+ token IDs)
/// exceed axum's default 2 MB limit.
const MAX_BODY_BYTES: usize = 64 * 1024 * 1024;

use crate::error::KvConductorError;
use crate::metrics::{MetricEventSource, QueryEndpoint, QueryErrorKind, QueryResultKind};
use crate::protocols::*;
use crate::registry::WorkerRegistry;

/// Shared application state.
#[derive(Clone)]
pub struct AppState {
    pub registry: Arc<WorkerRegistry>,
}

/// Control-plane authentication state attached to the router as a middleware layer.
#[derive(Clone)]
struct AuthState {
    api_key: Option<Arc<str>>,
}

/// Compare two secrets without leaking their length-independent prefix through timing.
fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut diff = 0u8;
    for (a, b) in left.iter().zip(right.iter()) {
        diff |= a ^ b;
    }
    diff == 0
}

/// Reject control-plane requests that do not carry the configured bearer token.
///
/// `/health` and `/metrics` stay public so Kubernetes probes and Prometheus
/// scraping keep working without credentials.
async fn require_api_key(State(auth): State<AuthState>, request: Request, next: Next) -> Response {
    let path = request.uri().path();
    if path == "/health" || path == "/metrics" {
        return next.run(request).await;
    }
    let Some(expected) = auth.api_key.as_deref() else {
        return next.run(request).await;
    };
    let provided = request
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .unwrap_or_default();
    if constant_time_eq(provided.as_bytes(), expected.as_bytes()) {
        next.run(request).await
    } else {
        (
            StatusCode::UNAUTHORIZED,
            Json(serde_json::json!({"error": "missing or invalid control-plane API key"})),
        )
            .into_response()
    }
}

/// Create the axum Router with all endpoints (no control-plane authentication).
pub fn create_router(state: AppState) -> Router {
    create_router_with_auth(state, None)
}

/// Create the axum Router, requiring `Authorization: Bearer <api_key>` when a key is given.
pub fn create_router_with_auth(state: AppState, api_key: Option<String>) -> Router {
    let cors = CorsLayer::new()
        .allow_origin(Any)
        .allow_methods(Any)
        .allow_headers(Any);

    let auth = AuthState {
        api_key: api_key.map(Arc::from),
    };

    let mut router = Router::new()
        .route("/register", post(register_handler))
        .route("/unregister", post(unregister_handler))
        .route("/query", post(query_handler))
        .route("/query_by_hash", post(query_by_hash_handler))
        .route("/events", post(events_handler))
        .route("/health", get(health_handler))
        .route("/workers", get(workers_handler))
        .route("/metrics", get(metrics_handler));

    // Raise the global body limit — DeepSeek V4 queries carry 400K+ token
    // IDs (~2.4 MB JSON body), beyond axum's 2 MB default.
    router = router.layer(axum::extract::DefaultBodyLimit::max(MAX_BODY_BYTES));

    router
        .layer(middleware::from_fn_with_state(auth, require_api_key))
        .layer(TraceLayer::new_for_http())
        .layer(cors)
        .with_state(state)
}

// ---------------------------------------------------------------------------
// Handlers
// ---------------------------------------------------------------------------

/// POST /register
async fn register_handler(
    State(state): State<AppState>,
    Json(req): Json<RegisterRequest>,
) -> (StatusCode, Json<serde_json::Value>) {
    tracing::info!(
        instance_id = %req.instance_id,
        dp_rank = req.dp_rank,
        model = %req.modelname,
        "register request"
    );

    match state.registry.register(&req).await {
        Ok(()) => (
            StatusCode::CREATED,
            Json(serde_json::json!({"status": "ok"})),
        ),
        Err(e) => (
            error_status(&e),
            Json(serde_json::json!({"error": e.to_string()})),
        ),
    }
}

/// POST /unregister
async fn unregister_handler(
    State(state): State<AppState>,
    Json(req): Json<UnregisterRequest>,
) -> (StatusCode, Json<serde_json::Value>) {
    tracing::info!(
        instance_id = %req.instance_id,
        dp_rank = req.dp_rank,
        "unregister request"
    );

    match state.registry.unregister(&req).await {
        Ok(()) => (StatusCode::OK, Json(serde_json::json!({"status": "ok"}))),
        Err(KvConductorError::InstanceNotFound { instance_id }) => (
            StatusCode::NOT_FOUND,
            Json(serde_json::json!({"error": format!("instance {} not found", instance_id)})),
        ),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({"error": e.to_string()})),
        ),
    }
}

/// Parse the query request body into `T`, honoring the `Content-Type` header.
///
/// MessagePack bodies (`application/msgpack`) are decoded via `rmp_serde`;
/// everything else is treated as JSON (the historical default). Callers must
/// answer in the same encoding — sniff `is_msgpack_content_type` once before
/// calling and reuse the flag for the response.
fn parse_query_body<T: serde::de::DeserializeOwned>(
    headers: &HeaderMap,
    body: &Bytes,
) -> Result<T, String> {
    if is_msgpack_content_type(headers) {
        rmp_serde::from_slice::<T>(body).map_err(|e| format!("invalid msgpack request body: {e}"))
    } else {
        serde_json::from_slice::<T>(body).map_err(|e| format!("invalid JSON request body: {e}"))
    }
}

/// Render the query error/empty-result responses in the request's encoding.
fn query_error_response(status: StatusCode, message: &str, msgpack: bool) -> Response {
    if msgpack {
        let mut buf = Vec::with_capacity(32 + message.len());
        encode_error_msgpack(message, &mut buf);
        (status, [(header::CONTENT_TYPE, "application/msgpack")], buf).into_response()
    } else {
        (status, Json(serde_json::json!({ "error": message }))).into_response()
    }
}

fn empty_tenant_response(tenant_id: &str, msgpack: bool) -> Response {
    if msgpack {
        let mut buf = Vec::with_capacity(16 + tenant_id.len());
        encode_empty_tenant_msgpack(tenant_id, &mut buf);
        (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "application/msgpack")],
            buf,
        )
            .into_response()
    } else {
        (StatusCode::OK, Json(serde_json::json!({ tenant_id: {} }))).into_response()
    }
}

fn ok_query_response(response: QueryResponse, msgpack: bool) -> Response {
    if msgpack {
        let mut buf = Vec::with_capacity(256);
        encode_query_response_msgpack(&response, &mut buf);
        (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "application/msgpack")],
            buf,
        )
            .into_response()
    } else {
        (
            StatusCode::OK,
            Json(serde_json::to_value(response).unwrap_or_default()),
        )
            .into_response()
    }
}

fn response_has_match(response: &QueryResponse) -> bool {
    response
        .tenants
        .values()
        .any(|instances| instances.values().any(|imd| imd.longest_matched > 0))
}

fn error_status(error: &KvConductorError) -> StatusCode {
    match error {
        KvConductorError::InvalidIdentity(_) => StatusCode::BAD_REQUEST,
        _ => StatusCode::INTERNAL_SERVER_ERROR,
    }
}

fn query_result_response(
    result: Result<QueryResponse, KvConductorError>,
    msgpack: bool,
    registry: &WorkerRegistry,
    endpoint: QueryEndpoint,
    started: Instant,
) -> Response {
    let metrics = registry.metrics();
    let (mut response, kind) = match result {
        Ok(response) => {
            let kind = if response_has_match(&response) {
                QueryResultKind::Hit
            } else {
                QueryResultKind::Miss
            };
            (ok_query_response(response, msgpack), kind)
        }
        Err(KvConductorError::NoIndexer {
            model_name,
            tenant_id,
        }) => {
            metrics.record_query_error(endpoint, QueryErrorKind::NoIndexer);
            let message = format!("no indexer for model={model_name} tenant={tenant_id}");
            (
                query_error_response(StatusCode::NOT_FOUND, &message, msgpack),
                QueryResultKind::NoIndexer,
            )
        }
        Err(KvConductorError::NoWorkers { tenant_id, .. }) => (
            empty_tenant_response(&tenant_id, msgpack),
            QueryResultKind::Empty,
        ),
        Err(error) => {
            let status = error_status(&error);
            let (reason, kind) = if status == StatusCode::BAD_REQUEST {
                (QueryErrorKind::BadRequest, QueryResultKind::BadRequest)
            } else {
                (QueryErrorKind::Internal, QueryResultKind::Error)
            };
            metrics.record_query_error(endpoint, reason);
            (
                query_error_response(status, &error.to_string(), msgpack),
                kind,
            )
        }
    };
    if registry.identity_config().enabled() && response.status() == StatusCode::OK {
        response
            .headers_mut()
            .insert("x-kv-identity-protocol", HeaderValue::from_static("1"));
    }
    metrics.record_query_result(endpoint, kind, started.elapsed().as_secs_f64());
    response
}

/// POST /query
///
/// Request body: `{ "model": "...", "block_size": 128, "token_ids": [...], "tenant_id": "default" }`
///
/// Response: `{ "<tenant_id>": { "<instance_id>": { "longest_matched": N,
/// "cpu_global_hit": N, "disk_global_hit": N,
/// "DP": { "<rank>": { "matched_tokens": N, "npu_blocks": N,
/// "cpu_blocks": N, "disk_blocks": N, "npu_end": N, "cpu_end": N,
/// "disk_end": N, "cpu_global_hit": N, "disk_global_hit": N } } } } }`
///
/// Both JSON (default) and MessagePack (`Content-Type: application/msgpack`)
/// encodings are accepted; the response is returned in the request's encoding.
async fn query_handler(State(state): State<AppState>, headers: HeaderMap, body: Bytes) -> Response {
    let t0 = Instant::now();
    let msgpack = is_msgpack_content_type(&headers);
    let metrics = state.registry.metrics();
    let req = match parse_query_body::<QueryRequest>(&headers, &body) {
        Ok(parsed) => parsed,
        Err(message) => {
            metrics.record_query_error(QueryEndpoint::Query, QueryErrorKind::BadRequest);
            metrics.record_query_result(
                QueryEndpoint::Query,
                QueryResultKind::BadRequest,
                t0.elapsed().as_secs_f64(),
            );
            return query_error_response(StatusCode::BAD_REQUEST, &message, msgpack);
        }
    };

    tracing::debug!(
        model = %req.model,
        tenant = %req.tenant_id,
        num_tokens = req.token_ids.len(),
        msgpack,
        "query request"
    );

    query_result_response(
        state.registry.query(&req).await,
        msgpack,
        &state.registry,
        QueryEndpoint::Query,
        t0,
    )
}

/// POST /query_by_hash
///
/// Same semantics as `/query` but accepts pre-computed block hashes instead
/// of raw token IDs, avoiding redundant XXH3 computation. Supports the same
/// JSON / MessagePack content negotiation as `/query`.
async fn query_by_hash_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let t0 = Instant::now();
    let msgpack = is_msgpack_content_type(&headers);
    let metrics = state.registry.metrics();
    let req = match parse_query_body::<QueryByHashRequest>(&headers, &body) {
        Ok(parsed) => parsed,
        Err(message) => {
            metrics.record_query_error(QueryEndpoint::QueryByHash, QueryErrorKind::BadRequest);
            metrics.record_query_result(
                QueryEndpoint::QueryByHash,
                QueryResultKind::BadRequest,
                t0.elapsed().as_secs_f64(),
            );
            return query_error_response(StatusCode::BAD_REQUEST, &message, msgpack);
        }
    };

    tracing::debug!(
        model = %req.model,
        tenant = %req.tenant_id,
        num_hashes = req.block_hashes.len(),
        msgpack,
        "query_by_hash request"
    );

    query_result_response(
        state.registry.query_by_hash(&req).await,
        msgpack,
        &state.registry,
        QueryEndpoint::QueryByHash,
        t0,
    )
}

/// POST /events
///
/// Ingest a batch of KV cache events from a worker.
async fn events_handler(
    State(state): State<AppState>,
    Json(mut batch): Json<KvEventBatch>,
) -> (StatusCode, Json<serde_json::Value>) {
    if state.registry.identity_config().enabled() {
        state
            .registry
            .metrics()
            .record_event_batch(MetricEventSource::Http, false);
        let error = KvConductorError::InvalidIdentity(
            "HTTP /events does not carry the identity evidence required by v1".into(),
        );
        return (
            error_status(&error),
            Json(serde_json::json!({"error": error.to_string()})),
        );
    }
    tracing::debug!(
        instance_id = %batch.instance_id,
        num_events = batch.events.len(),
        shutdown = batch.shutdown,
        "events request"
    );

    if batch.events.is_empty() {
        return (
            StatusCode::OK,
            Json(serde_json::json!({"status": "ok", "events_applied": 0})),
        );
    }

    // Process events grouped by dp_rank without cloning.
    // Sort in-place by dp_rank, then pass contiguous slices to apply_events.
    batch.events.sort_by_key(|e| e.dp_rank);

    let mut total_applied = 0usize;
    let mut errors: Vec<String> = Vec::new();

    let mut i = 0;
    while i < batch.events.len() {
        let dp_rank = batch.events[i].dp_rank;
        let mut j = i + 1;
        while j < batch.events.len() && batch.events[j].dp_rank == dp_rank {
            j += 1;
        }

        match state
            .registry
            .apply_events(
                &batch.instance_id,
                dp_rank,
                &batch.events[i..j],
                batch.model_name.as_deref(),
                batch.tenant_id.as_deref(),
            )
            .await
        {
            Ok(n) => total_applied += n,
            Err(e) => {
                tracing::warn!(
                    instance_id = %batch.instance_id,
                    dp_rank,
                    error = %e,
                    "failed to apply events"
                );
                errors.push(format!("dp_rank={}: {}", dp_rank, e));
            }
        }
        i = j;
    }

    // Handle shutdown flag: the instance reports it is shutting down. Full
    // cleanup is done by an explicit /unregister call; here we just log.
    if batch.shutdown {
        tracing::info!(
            instance_id = %batch.instance_id,
            "shutdown flag set in events batch"
        );
        // The instance will be fully cleaned up by an explicit /unregister call.
        // Here we just log the intent.
    }

    if !errors.is_empty() {
        state
            .registry
            .metrics()
            .record_event_batch(MetricEventSource::Http, false);
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({
                "status": "partial",
                "events_applied": total_applied,
                "errors": errors,
            })),
        );
    }

    state
        .registry
        .metrics()
        .record_event_batch(MetricEventSource::Http, true);
    (
        StatusCode::OK,
        Json(serde_json::json!({
            "status": "ok",
            "events_applied": total_applied,
        })),
    )
}

/// GET /health
async fn health_handler() -> &'static str {
    "OK"
}

/// GET /workers
async fn workers_handler(State(state): State<AppState>) -> Json<serde_json::Value> {
    let workers = state.registry.list_workers().await;
    let indexer = state.registry.indexer_summary();

    Json(serde_json::json!({
        "workers": workers,
        "indexer": indexer,
    }))
}

/// GET /metrics
async fn metrics_handler(State(state): State<AppState>) -> Response {
    let body = state.registry.render_metrics().await;
    (
        StatusCode::OK,
        [(
            header::CONTENT_TYPE,
            "text/plain; version=0.0.4; charset=utf-8",
        )],
        body,
    )
        .into_response()
}

#[cfg(test)]
mod auth_tests {
    use super::constant_time_eq;

    #[test]
    fn matching_secrets_compare_equal() {
        assert!(constant_time_eq(b"secret-key", b"secret-key"));
    }

    #[test]
    fn different_secrets_do_not_match() {
        assert!(!constant_time_eq(b"secret-key", b"secret-kez"));
    }

    #[test]
    fn different_lengths_do_not_match() {
        assert!(!constant_time_eq(b"secret-key", b"secret"));
    }
}
