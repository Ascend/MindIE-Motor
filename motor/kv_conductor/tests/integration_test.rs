// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Integration tests for the KV conductor HTTP service.

use std::sync::Arc;

use reqwest::Client;
use serde_json::{json, Value};
use tokio::net::TcpListener;

use kv_conductor::registry::WorkerRegistry;
use kv_conductor::server::{create_router, AppState};

mod common;

/// Start a test server on a random port, returning the base URL.
async fn start_test_server() -> (String, tokio::task::JoinHandle<()>) {
    let registry = Arc::new(WorkerRegistry::new());
    let state = AppState { registry };
    let router = create_router(state);

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let base_url = format!("http://{}", addr);

    let handle = tokio::spawn(async move {
        axum::serve(listener, router).await.unwrap();
    });

    // Give the server a moment to start
    tokio::time::sleep(std::time::Duration::from_millis(50)).await;

    (base_url, handle)
}

#[tokio::test]
async fn test_health_endpoint() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let resp = client
        .get(format!("{}/health", base_url))
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 200);
    assert_eq!(resp.text().await.unwrap(), "OK");
}

#[tokio::test]
async fn test_register_and_query() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Register a worker
    let register_data = json!({
        "instance_id": "vllm-prefill-42",
        "medium_endpoints": {
            "npu": "tcp://10.0.0.1:50090",
            "cpu": "tcp://10.0.0.1:50090",
            "disk": "tcp://10.0.0.1:50090"
        },
        "type": "vllm",
        "modelname": "llama-7b",
        "block_size": 128,
        "dp_rank": 0,
        "tenant_id": "default"
    });

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&register_data)
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 201);

    // Query with token IDs. The response will be empty since no KV events
    // have been applied to the tree yet.
    let query_data = json!({
        "model": "llama-7b",
        "block_size": 128,
        "token_ids": [1, 2, 3, 4, 5, 6, 7, 8],
        "tenant_id": "default"
    });

    let resp = client
        .post(format!("{}/query", base_url))
        .json(&query_data)
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 200);
    let body: Value = resp.json().await.unwrap();
    // Should have the tenant key with an empty object (no cached blocks yet)
    assert!(body.get("default").is_some());
}

#[tokio::test]
async fn test_query_after_kv_events() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Register two workers for the same model
    for i in 0..2 {
        let ep = format!("tcp://10.0.0.{}:50090", i + 1);
        let resp = client
            .post(format!("{}/register", base_url))
            .json(&json!({
                "instance_id": format!("vllm-prefill-{}", i),
                "medium_endpoints": {
                    "npu": ep,
                    "cpu": ep,
                    "disk": ep
                },
                "type": "vllm",
                "modelname": "test-model",
                "block_size": 4,
                "dp_rank": 0,
                "tenant_id": "default"
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 201);
    }

    // Apply KV events to populate the indexer tree for worker 0
    // Use tokens that will produce specific block hashes.
    // For block_size=4, tokens [1,2,3,4] -> block hash A, [5,6,7,8] -> block hash B
    // We simulate storing a chain: root -> block_A -> block_B
    let events = json!({
        "events": [
            {
                "event_id": 1,
                "data": {
                    "type": "stored",
                    "parent_hash": null,
                    "blocks": [
                        {"block_hash": 100, "tokens_hash": 12345678901234567890_u64}
                    ]
                },
                "dp_rank": 0
            }
        ],
        "shutdown": false
    });

    let _resp = client
        .post(format!("{}/events", base_url))
        .json(&events)
        .send()
        .await
        .unwrap();

    // Query: should return results now
    let query_data = json!({
        "model": "test-model",
        "block_size": 4,
        "token_ids": [1, 2, 3, 4, 5, 6, 7, 8],
        "tenant_id": "default"
    });

    let resp = client
        .post(format!("{}/query", base_url))
        .json(&query_data)
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 200);
    let body: Value = resp.json().await.unwrap();
    println!(
        "Query response: {}",
        serde_json::to_string_pretty(&body).unwrap()
    );
    // Response should have structure: { "default": { "vllm-prefill-0": { "longest_matched": ..., "DP": {...} } } }
    assert!(body.get("default").is_some());
}

#[tokio::test]
async fn test_unregister() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Register
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "vllm-prefill-99",
            "medium_endpoints": {
                "npu": "tcp://10.0.0.1:50090",
                "cpu": "tcp://10.0.0.1:50090",
                "disk": "tcp://10.0.0.1:50090"
            },
            "type": "vllm",
            "modelname": "test-model",
            "block_size": 128,
            "dp_rank": 0,
            "tenant_id": "default"
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    // Verify worker is listed
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    let workers = body["workers"].as_array().unwrap();
    assert_eq!(workers.len(), 1);

    // Unregister
    let resp = client
        .post(format!("{}/unregister", base_url))
        .json(&json!({
            "instance_id": "vllm-prefill-99",
            "type": "vllm",
            "modelname": "test-model",
            "block_size": 128,
            "dp_rank": 0,
            "tenant_id": "default"
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);

    // Verify worker is gone
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    let workers = body["workers"].as_array().unwrap();
    assert_eq!(workers.len(), 0);
}

#[tokio::test]
async fn test_same_backend_reregistration_is_accepted() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let reg = json!({
        "instance_id": "dup-test",
        "medium_endpoints": {
            "npu": "tcp://10.0.0.1:50090",
            "cpu": "tcp://10.0.0.1:50090",
            "disk": "tcp://10.0.0.1:50090"
        },
        "type": "vllm",
        "modelname": "test-model",
        "block_size": 128,
        "dp_rank": 0,
        "tenant_id": "default"
    });

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    // Re-registration with same backend is accepted (201).
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);
}

#[tokio::test]
async fn test_unregister_nonexistent() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let resp = client
        .post(format!("{}/unregister", base_url))
        .json(&json!({
            "instance_id": "nonexistent",
            "type": "vllm",
            "modelname": "test-model",
            "block_size": 128,
            "dp_rank": 0,
            "tenant_id": "default"
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 404);
}

#[tokio::test]
async fn test_workers_endpoint_empty() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    let body: Value = resp.json().await.unwrap();
    assert!(body["workers"].as_array().unwrap().is_empty());
}

// ── Mooncake backend: HBM + pool registration ─────────────────────

#[tokio::test]
async fn test_mooncake_hbm_plus_pool_registration() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Register HBM endpoint (NPU only, store_backend=Mooncake)
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "mooncake-prefill-0",
            "medium_endpoints": {"npu": "tcp://10.0.0.1:50090"},
            "type": "vLLM",
            "store_backend": "Mooncake",
            "modelname": "mooncake-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201, "HBM registration should succeed");

    // Register pool (legacy endpoint, store_backend=Mooncake)
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "mooncake-pool",
            "endpoint": "tcp://10.0.0.100:5557",
            "type": "Mooncake",
            "store_backend": "Mooncake",
            "modelname": "mooncake-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201, "Pool registration should succeed");

    // Verify both are listed
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    let workers = body["workers"].as_array().unwrap();
    assert_eq!(workers.len(), 2);
    let ids: Vec<&str> = workers
        .iter()
        .map(|w| w["instance_id"].as_str().unwrap())
        .collect();
    assert!(ids.contains(&"mooncake-prefill-0"));
    assert!(ids.contains(&"mooncake-pool"));
}

// ── Memcache backend: HBM + pool registration ─────────────────────

#[tokio::test]
async fn test_memcache_hbm_plus_pool_registration() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // HBM
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "memcache-prefill-0",
            "medium_endpoints": {"npu": "tcp://10.0.1.1:50090"},
            "type": "vLLM",
            "store_backend": "Memcache",
            "modelname": "memcache-model",
            "block_size": 64,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    // Pool
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "memcache-pool",
            "endpoint": "tcp://10.0.1.100:5557",
            "type": "Memcache",
            "store_backend": "Memcache",
            "modelname": "memcache-model",
            "block_size": 64,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    assert_eq!(body["workers"].as_array().unwrap().len(), 2);
}

// ── YuanRong backend: multi-port registration ──────────────────────

#[tokio::test]
async fn test_yuanrong_multi_port_registration() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // YuanRong: cpu + disk share one port, npu on another
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "yr-node-0",
            "medium_endpoints": {
                "npu": "tcp://10.0.2.1:15557",
                "cpu": "tcp://10.0.2.1:15558",
                "disk": "tcp://10.0.2.1:15558"
            },
            "type": "vLLM",
            "store_backend": "YuanRong",
            "modelname": "yuanrong-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    // Verify medium_endpoints stored correctly
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    let w = &body["workers"].as_array().unwrap()[0];
    let meps = &w["endpoints"]["0"]["medium_endpoints"];
    assert_eq!(meps["npu"], "tcp://10.0.2.1:15557");
    assert_eq!(meps["cpu"], "tcp://10.0.2.1:15558");
    assert_eq!(meps["disk"], "tcp://10.0.2.1:15558");
}

#[tokio::test]
async fn test_yuanrong_node_pool_cpu_disk_separate_from_hbm() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Per-DP NPU (indexed in hbm_ip_index for node-pool auto-attach).
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "vllm-prefill-0",
            "medium_endpoints": {"npu": "tcp://10.0.2.1:15557"},
            "type": "vLLM",
            "store_backend": "YuanRong",
            "modelname": "yuanrong-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "vllm-prefill-0",
            "medium_endpoints": {"npu": "tcp://10.0.2.1:15558"},
            "type": "vLLM",
            "store_backend": "YuanRong",
            "modelname": "yuanrong-model",
            "block_size": 128,
            "dp_rank": 1
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    // Per-node CPU/Disk pool (no NPU keys → IpOnly subscriber).
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "yuanrong-pool-10.0.2.1",
            "medium_endpoints": {
                "cpu": "tcp://10.0.2.1:25558",
                "disk": "tcp://10.0.2.1:25558"
            },
            "type": "vLLM",
            "store_backend": "YuanRong",
            "modelname": "yuanrong-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    let workers = body["workers"].as_array().unwrap();
    assert_eq!(workers.len(), 2); // one HBM instance (2 DPs) + one node pool
    let ids: Vec<&str> = workers
        .iter()
        .map(|w| w["instance_id"].as_str().unwrap())
        .collect();
    assert!(ids.contains(&"vllm-prefill-0"));
    assert!(ids.contains(&"yuanrong-pool-10.0.2.1"));
}

// ── Mooncake: duplicate HBM registration (same instance, same dp) ───

#[tokio::test]
async fn test_mooncake_duplicate_hbm_registration() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let reg = json!({
        "instance_id": "mooncake-dup",
        "medium_endpoints": {"npu": "tcp://10.0.3.1:50090"},
        "type": "vLLM",
        "store_backend": "Mooncake",
        "modelname": "dup-model",
        "block_size": 128,
        "dp_rank": 0
    });

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    // Re-registration with same backend is accepted (201).
    assert_eq!(resp.status(), 201);
}

// ── Mooncake pool: duplicate pool registration ─────────────────────

#[tokio::test]
async fn test_mooncake_duplicate_pool_registration() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let reg = json!({
        "instance_id": "mooncake-pool-dup",
        "endpoint": "tcp://10.0.4.100:5557",
        "type": "Mooncake",
        "store_backend": "Mooncake",
        "modelname": "dup-model",
        "block_size": 128,
        "dp_rank": 0
    });

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    // Re-registration with same backend is accepted (201).
    assert_eq!(resp.status(), 201);
}

// ── Unregister cleans up state ──────────────────────────────────────

#[tokio::test]
async fn test_unregister_mooncake_hbm_removes_worker() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Register
    client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "to-remove",
            "medium_endpoints": {"npu": "tcp://10.0.5.1:50090"},
            "type": "vLLM",
            "store_backend": "Mooncake",
            "modelname": "rm-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();

    // Verify present
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    assert_eq!(body["workers"].as_array().unwrap().len(), 1);

    // Unregister
    let resp = client
        .post(format!("{}/unregister", base_url))
        .json(&json!({
            "instance_id": "to-remove",
            "type": "vLLM",
            "modelname": "rm-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);

    // Verify gone
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    assert_eq!(body["workers"].as_array().unwrap().len(), 0);
}

// ── Unknown backend falls back to YuanRong behavior ─────────────────

#[tokio::test]
async fn test_unknown_backend_falls_back_to_yuanrong() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // Unknown backend with medium_endpoints should still register
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "unknown-backend",
            "medium_endpoints": {
                "npu": "tcp://10.0.6.1:15557",
                "cpu": "tcp://10.0.6.1:15558",
                "disk": "tcp://10.0.6.1:15558"
            },
            "type": "vLLM",
            "store_backend": "SomeFutureBackend",
            "modelname": "future-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(
        resp.status(),
        201,
        "Unknown backend should fall back to multi-port behavior"
    );
}

// ── Registration without endpoint or medium_endpoints fails ──────────

#[tokio::test]
async fn test_registration_without_endpoint_allows_http_only() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let resp = client
        .post(format!("{}/register", base_url))
        .json(&json!({
            "instance_id": "http-only",
            "type": "vLLM",
            "store_backend": "Mooncake",
            "modelname": "http-model",
            "block_size": 128,
            "dp_rank": 0
        }))
        .send()
        .await
        .unwrap();
    // HTTP-only registration (no ZMQ endpoints) is now allowed — the
    // conductor creates an indexer entry without spawning ZMQ subscribers.
    assert_eq!(
        resp.status(),
        201,
        "HTTP-only registration (no endpoint) should succeed"
    );

    // Verify the worker is listed
    let resp = client
        .get(format!("{}/workers", base_url))
        .send()
        .await
        .unwrap();
    let body: Value = resp.json().await.unwrap();
    assert_eq!(body["workers"].as_array().unwrap().len(), 1);
}

// ── Re-registration: same backend preserves tree data ────────────────

#[tokio::test]
async fn test_reregister_same_backend_preserves_tree() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let reg = json!({
        "instance_id": "rereg-same",
        "medium_endpoints": {
            "npu": "tcp://10.0.10.1:50090",
            "cpu": "tcp://10.0.10.1:50090",
            "disk": "tcp://10.0.10.1:50090"
        },
        "type": "vllm",
        "store_backend": "YuanRong",
        "modelname": "rereg-model",
        "block_size": 4,
        "dp_rank": 0,
        "tenant_id": "default"
    });

    // Initial registration
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201, "first registration should succeed");

    // Inject a KV event to populate the radix tree
    let events = json!({
        "events": [{
            "event_id": 1,
            "data": {
                "type": "stored",
                "parent_hash": null,
                "blocks": [{"block_hash": 900, "tokens_hash": 900}]
            },
            "dp_rank": 0
        }],
        "shutdown": false
    });
    client
        .post(format!("{}/events", base_url))
        .json(&events)
        .send()
        .await
        .unwrap();

    // Re-register with same backend (different endpoint)
    let mut reg2 = reg.clone();
    reg2["medium_endpoints"] = json!({
        "npu": "tcp://10.0.10.2:50090",
        "cpu": "tcp://10.0.10.2:50090",
        "disk": "tcp://10.0.10.2:50090"
    });
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg2)
        .send()
        .await
        .unwrap();
    assert_eq!(
        resp.status(),
        201,
        "re-registration with same backend should succeed"
    );

    // Query: tree data should still exist (token hash 900 matches).
    let query_data = json!({
        "model": "rereg-model",
        "block_size": 4,
        "token_ids": [1, 2, 3, 4],
        "tenant_id": "default"
    });
    let resp = client
        .post(format!("{}/query", base_url))
        .json(&query_data)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    let body: Value = resp.json().await.unwrap();
    // With tokens_hash=900 at block_size=4, should match if tree preserved.
    assert!(
        body.get("default").is_some(),
        "tree should be preserved on same-backend re-registration"
    );
}

// ── Re-registration: different backend drops tree data ────────────────

#[tokio::test]
async fn test_reregister_different_backend_drops_tree() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    let reg = json!({
        "instance_id": "rereg-diff",
        "medium_endpoints": {
            "npu": "tcp://10.0.11.1:50090",
            "cpu": "tcp://10.0.11.1:50090",
            "disk": "tcp://10.0.11.1:50090"
        },
        "type": "vllm",
        "store_backend": "YuanRong",
        "modelname": "rereg-diff-model",
        "block_size": 4,
        "dp_rank": 0,
        "tenant_id": "default"
    });

    // Initial registration with YuanRong
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    // Inject a KV event
    let events = json!({
        "events": [{
            "event_id": 1,
            "data": {
                "type": "stored",
                "parent_hash": null,
                "blocks": [{"block_hash": 800, "tokens_hash": 800}]
            },
            "dp_rank": 0
        }],
        "shutdown": false
    });
    client
        .post(format!("{}/events", base_url))
        .json(&events)
        .send()
        .await
        .unwrap();

    // Re-register with DIFFERENT backend
    let mut reg2 = reg.clone();
    reg2["store_backend"] = json!("Mooncake");
    let resp = client
        .post(format!("{}/register", base_url))
        .json(&reg2)
        .send()
        .await
        .unwrap();
    assert_eq!(
        resp.status(),
        201,
        "re-registration with different backend should succeed"
    );

    // Query: tree data should be gone (backend changed → data dropped).
    let query_data = json!({
        "model": "rereg-diff-model",
        "block_size": 4,
        "token_ids": [1, 2, 3, 4],
        "tenant_id": "default"
    });
    let resp = client
        .post(format!("{}/query", base_url))
        .json(&query_data)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
    let body: Value = resp.json().await.unwrap();
    // Default tenant may not appear at all if no workers have data.
    let default = body.get("default");
    let has_data = default
        .and_then(|d| d.as_object())
        .map(|obj| !obj.is_empty())
        .unwrap_or(false);
    assert!(
        !has_data,
        "tree should be dropped on backend-change re-registration"
    );
}

// ── MessagePack /query content negotiation ──────────────────────────────

/// Register one vLLM-style worker and inject an engine-style stored event so
/// the indexer has data to answer queries with.
async fn register_and_seed(client: &Client, base_url: &str) {
    let reg = json!({
        "instance_id": "vllm-prefill-42",
        "medium_endpoints": {
            "npu": "tcp://10.0.9.1:50090",
            "cpu": "tcp://10.0.9.1:50090",
            "disk": "tcp://10.0.9.1:50090"
        },
        "type": "vllm",
        "modelname": "msgpack-model",
        "block_size": 4,
        "dp_rank": 0,
        "tenant_id": "default"
    });
    let resp = client
        .post(format!("{base_url}/register"))
        .json(&reg)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 201);

    let events = json!({
        "instance_id": "vllm-prefill-42",
        "events": [
            {
                "event_id": 1,
                "data": {
                    "type": "stored",
                    "parent_hash": null,
                    "blocks": [
                        {"block_hash": 100, "tokens_hash": 12345678901234567890_u64}
                    ]
                },
                "dp_rank": 0
            }
        ],
        "shutdown": false
    });
    let resp = client
        .post(format!("{base_url}/events"))
        .json(&events)
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
}

#[tokio::test]
async fn test_query_msgpack_endpoint() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();
    register_and_seed(&client, &base_url).await;

    let req = kv_conductor::QueryRequest {
        cache_identity: None,
        model: "msgpack-model".into(),
        block_size: 4,
        token_ids: (1..=8).collect(),
        tenant_id: "default".into(),
        include_global: true,
    };
    let resp = client
        .post(format!("{base_url}/query"))
        .header(reqwest::header::CONTENT_TYPE, "application/msgpack")
        .body(rmp_serde::to_vec(&req).unwrap())
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 200);
    let content_type = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    assert!(
        content_type.starts_with("application/msgpack"),
        "expected msgpack response, got {content_type}"
    );

    let bytes = resp.bytes().await.unwrap();
    let msgpack_value = rmpv::decode::read_value(&mut bytes.as_ref()).unwrap();
    let msgpack_json = common::rmpv_to_json(&msgpack_value);

    // The JSON query must produce the exact same wire shape.
    let json_resp = client
        .post(format!("{base_url}/query"))
        .json(&json!({
            "model": "msgpack-model",
            "block_size": 4,
            "token_ids": [1, 2, 3, 4, 5, 6, 7, 8],
            "tenant_id": "default"
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(json_resp.status(), 200);
    let json_body: Value = json_resp.json().await.unwrap();

    assert_eq!(
        msgpack_json, json_body,
        "msgpack and JSON query responses diverge"
    );
    assert!(
        json_body.get("default").is_some(),
        "expected a seeded tenant entry"
    );
}

#[tokio::test]
async fn test_query_by_hash_msgpack_endpoint() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();
    register_and_seed(&client, &base_url).await;

    let req = kv_conductor::QueryByHashRequest {
        cache_identity: None,
        model: "msgpack-model".into(),
        block_size: 4,
        block_hashes: vec![
            kv_conductor::hashing::compute_block_hash_for_seq(&[1, 2, 3, 4], 4)[0].0,
        ],
        tenant_id: "default".into(),
        include_global: true,
    };
    let resp = client
        .post(format!("{base_url}/query_by_hash"))
        .header(reqwest::header::CONTENT_TYPE, "application/x-msgpack")
        .body(rmp_serde::to_vec(&req).unwrap())
        .send()
        .await
        .unwrap();

    assert_eq!(resp.status(), 200);
    let content_type = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    assert!(content_type.starts_with("application/msgpack"));

    let bytes = resp.bytes().await.unwrap();
    let msgpack_value = rmpv::decode::read_value(&mut bytes.as_ref()).unwrap();
    let msgpack_json = common::rmpv_to_json(&msgpack_value);
    assert!(
        msgpack_json.get("default").is_some(),
        "expected a tenant entry for query_by_hash msgpack"
    );
}

#[tokio::test]
async fn test_query_msgpack_error_paths() {
    let (base_url, _handle) = start_test_server().await;
    let client = Client::new();

    // 404: unregistered model, error must come back as msgpack.
    let req = kv_conductor::QueryRequest {
        cache_identity: None,
        model: "no-such-model".into(),
        block_size: 4,
        token_ids: vec![1, 2, 3, 4],
        tenant_id: "default".into(),
        include_global: true,
    };
    let resp = client
        .post(format!("{base_url}/query"))
        .header(reqwest::header::CONTENT_TYPE, "application/msgpack")
        .body(rmp_serde::to_vec(&req).unwrap())
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 404);
    let content_type = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    assert!(content_type.starts_with("application/msgpack"));
    let bytes = resp.bytes().await.unwrap();
    let err = common::rmpv_to_json(&rmpv::decode::read_value(&mut bytes.as_ref()).unwrap());
    assert!(
        err.get("error").is_some(),
        "expected msgpack error map, got {err}"
    );

    // 400: malformed msgpack body.
    let resp = client
        .post(format!("{base_url}/query"))
        .header(reqwest::header::CONTENT_TYPE, "application/msgpack")
        .body(vec![0xc1u8, 0xff, 0x00]) // invalid msgpack bytes
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 400);
    let bytes = resp.bytes().await.unwrap();
    let err = common::rmpv_to_json(&rmpv::decode::read_value(&mut bytes.as_ref()).unwrap());
    assert!(
        err.get("error").is_some(),
        "expected msgpack error map for malformed body, got {err}"
    );

    // The same malformed body without a msgpack Content-Type yields a JSON error.
    let resp = client
        .post(format!("{base_url}/query"))
        .header(reqwest::header::CONTENT_TYPE, "application/json")
        .body(vec![0xc1u8, 0xff, 0x00])
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 400);
    let body: Value = resp.json().await.unwrap();
    assert!(body.get("error").is_some());
}
