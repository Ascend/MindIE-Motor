// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Public `/query` API accepts an owned request and reports a missing instance.

use kv_conductor::protocols::QueryRequest;
use kv_conductor::registry::WorkerRegistry;

#[tokio::test]
async fn query_accepts_owned_request() {
    let registry = WorkerRegistry::new();
    let req = QueryRequest {
        model: "missing-model".to_string(),
        block_size: 16,
        token_ids: vec![1, 2, 3],
        tenant_id: "default".to_string(),
        include_global: false,
        cache_identity: None,
    };

    assert!(registry.query(req).await.is_err());
}
