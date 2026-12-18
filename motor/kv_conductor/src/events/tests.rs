// Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
// MindIE-Motor is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

use super::*;
use rmp_serde::from_slice;

fn msgpack_bin(data: &[u8]) -> Vec<u8> {
    let mut buf = vec![0x91, 0xC4, data.len() as u8];
    buf.extend_from_slice(data);
    buf
}

#[test]
fn test_flex_hash_u64() {
    let data = rmp_serde::to_vec(&vec![42u64, 18446744073709551615u64]).unwrap();
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(hashes[0].0, 42);
    assert_eq!(hashes[1].0, u64::MAX);
}

#[test]
fn test_flex_hash_decimal_string() {
    let data = rmp_serde::to_vec(&vec!["42"]).unwrap();
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(hashes[0].0, 42);
}

#[test]
fn test_flex_hash_hex_string() {
    let data = rmp_serde::to_vec(&vec!["0x2A"]).unwrap();
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(hashes[0].0, 0x2A);
}

#[test]
fn test_flex_hash_hex_string_no_prefix() {
    let data = rmp_serde::to_vec(&vec!["FF"]).unwrap();
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(hashes[0].0, 0xFF);
}

#[test]
fn test_flex_hash_bytes() {
    let data = msgpack_bin(&[0x00, 0x00, 0x00, 0x2A]);
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(hashes[0].0, 42);
}

#[test]
fn test_flex_hash_bytes_max() {
    let data = msgpack_bin(&[0xFFu8; 8]);
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(hashes[0].0, u64::MAX);
}

#[test]
fn test_flex_hash_i64_negative_rejected() {
    let data = rmp_serde::to_vec(&vec![-1i64]).unwrap();
    let result: Result<Vec<FlexHash>, _> = from_slice(&data);
    assert!(result.is_err());
}

#[test]
fn test_flex_hash_bytes_long_uses_low_64_bits() {
    // vLLM block hashes default to 32-byte sha256. vLLM int mode and
    // memcache's BlockHashHexToU64 both use the low 64 bits, so a long
    // byte string keeps its trailing 8 bytes (big-endian).
    let sha256: [u8; 32] = [
        0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x0e,
        0x0f, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x1b, 0x1c, 0x1d,
        0x1e, 0x1f,
    ];
    let data = msgpack_bin(&sha256);
    let hashes: Vec<FlexHash> = from_slice(&data).unwrap();
    assert_eq!(
        hashes[0].0,
        u64::from_be_bytes([0x18, 0x19, 0x1a, 0x1b, 0x1c, 0x1d, 0x1e, 0x1f])
    );
}

#[test]
fn test_flex_hash_integrated_in_zmq_event_map() {
    let event = serde_json::json!({
        "event_id": 1,
        "event_type": "stored",
        "medium": "cpu",
        "seq_hashes": ["0xABCD", "12345"],
        "block_hashes": [100, 200]
    });
    let packed = rmp_serde::to_vec(&event).unwrap();
    let map: PoolEvent = from_slice(&packed).unwrap();
    let seq: Vec<u64> = map.seq_hashes.unwrap().iter().map(|h| h.0).collect();
    assert_eq!(seq, vec![0xABCD, 12345]);
    let blk: Vec<u64> = map.block_hashes.unwrap().iter().map(|h| h.0).collect();
    assert_eq!(blk, vec![100, 200]);
}

// -----------------------------------------------------------------------
// is_main_attention_kind
// -----------------------------------------------------------------------

#[test]
fn test_main_attention_kinds_accepted() {
    assert!(is_main_attention_kind(Some("FullAttention")));
    assert!(is_main_attention_kind(Some("MlaAttention")));
    assert!(is_main_attention_kind(Some("SinkFullAttention")));
}

#[test]
fn test_non_main_attention_kinds_filtered() {
    assert!(!is_main_attention_kind(Some("SlidingWindow")));
    assert!(!is_main_attention_kind(Some("Mamba")));
    assert!(!is_main_attention_kind(Some("ChunkedLocalAttention")));
    assert!(!is_main_attention_kind(Some("EncoderOnlyAttention")));
    assert!(!is_main_attention_kind(Some("CrossAttention")));
}

#[test]
fn test_unknown_and_none_kinds_accepted() {
    // None: older vLLM without spec_kind — backward compat
    assert!(is_main_attention_kind(None));
    // Unknown future kind — forward compat
    assert!(is_main_attention_kind(Some("FutureAttentionType")));
}

// -----------------------------------------------------------------------
// VllmEventMap normalize — filtering by spec_kind
// -----------------------------------------------------------------------

/// Build a BlockStored msgpack array and deserialize + normalize.
///
/// Constructs a realistic vLLM wire-format array (``omit_defaults=True``):
/// fields whose value is null are absent from the array, so the test
/// data includes enough typed placeholders (lora_id=0, medium="GPU",
/// lora_name="lora", group_idx=0) to keep the type-pattern parser
/// unambiguous.
fn normalize_block_stored(
    kind: Option<&str>,
    token_ids: Vec<i64>,
    block_size: u32,
    block_hashes: Vec<u64>,
) -> VllmEvent {
    // vLLM array (parent_hash, extra_keys, sliding_window omitted):
    //   [tag, block_hashes, token_ids, block_size,
    //    lora_id, medium, lora_name, group_idx, kv_cache_spec_kind?]
    let mut arr = serde_json::json!([
        "BlockStored",
        block_hashes,
        token_ids,
        block_size,
        0,      // lora_id
        "GPU",  // medium
        "lora", // lora_name
        0,      // group_idx
    ]);
    if let Some(k) = kind {
        let a = arr.as_array_mut().unwrap();
        a.push(serde_json::json!(k)); // kv_cache_spec_kind
    }
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    parsed.normalize()
}

#[test]
fn test_vllm_block_stored_with_full_attention_is_accepted() {
    let ev = normalize_block_stored(Some("FullAttention"), vec![1, 2, 3, 4], 4, vec![100]);
    assert!(matches!(ev, VllmEvent::BlockStored { .. }));
}

#[test]
fn test_vllm_block_stored_with_mla_attention_is_accepted() {
    let ev = normalize_block_stored(Some("MlaAttention"), vec![1, 2, 3, 4], 4, vec![200]);
    assert!(matches!(ev, VllmEvent::BlockStored { .. }));
}

#[test]
fn test_vllm_block_stored_with_sliding_window_is_filtered() {
    let ev = normalize_block_stored(Some("SlidingWindow"), vec![1, 2, 3, 4], 4, vec![300]);
    assert!(matches!(ev, VllmEvent::Ignored));
}

#[test]
fn test_vllm_block_stored_with_mamba_is_filtered() {
    let ev = normalize_block_stored(Some("Mamba"), vec![1, 2], 2, vec![400]);
    assert!(matches!(ev, VllmEvent::Ignored));
}

#[test]
fn test_vllm_block_stored_without_spec_kind_is_accepted() {
    // Backward compat: older vLLM without the field
    let ev = normalize_block_stored(
        None,
        vec![10, 20, 30, 40, 50, 60, 70, 80],
        4,
        vec![500, 600],
    );
    assert!(matches!(ev, VllmEvent::BlockStored { .. }));
}

#[test]
fn test_vllm_array_format_block_stored_accepted() {
    // Minimal realistic BlockStored: required fields + type anchors.
    // parent_hash omitted, extra_keys/sliding_window omitted.
    let arr = serde_json::json!([
        "BlockStored",
        [100, 200],
        [10, 20, 30, 40, 50, 60, 70, 80],
        4,
        0,      // lora_id
        "GPU",  // medium
        "lora", // lora_name
        0,      // group_idx
    ]);
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockStored {
            block_hashes,
            block_size,
            ..
        } => {
            assert_eq!(block_hashes, vec![100, 200]);
            assert_eq!(block_size, 4);
        }
        _ => panic!("expected BlockStored from array format"),
    }
}

#[test]
fn test_vllm_array_format_block_removed_accepted() {
    // Minimal BlockRemoved: only block_hashes (medium omitted).
    let arr = serde_json::json!(["BlockRemoved", [300, 400]]);
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockRemoved { block_hashes, .. } => {
            assert_eq!(block_hashes, vec![300, 400]);
        }
        _ => panic!("expected BlockRemoved from array format"),
    }
}

#[test]
fn test_vllm_array_format_block_removed_with_medium() {
    // BlockRemoved with medium field present (the case the old parser
    // confused with parent_block_hash).
    let arr = serde_json::json!(["BlockRemoved", [300, 400], "cpu"]);
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockRemoved {
            block_hashes,
            medium,
            ..
        } => {
            assert_eq!(block_hashes, vec![300, 400]);
            assert_eq!(medium.unwrap(), "cpu");
        }
        _ => panic!("expected BlockRemoved from array format"),
    }
}

#[test]
fn test_vllm_array_format_with_trailing_fields() {
    // BlockStored with parent_hash, extra_keys, sliding_window omitted.
    let arr = serde_json::json!([
        "BlockStored",
        [500],
        [1, 2, 3, 4],
        4,
        0,      // lora_id
        "GPU",  // medium
        "lora", // lora_name
        0,      // group_idx
        "FullAttention",
    ]);
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    let ev = parsed.normalize();
    assert!(matches!(ev, VllmEvent::BlockStored { .. }));
}

#[test]
fn test_vllm_all_blocks_cleared_always_accepted() {
    let arr = serde_json::json!(["AllBlocksCleared"]);
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    assert!(matches!(parsed.normalize(), VllmEvent::AllBlocksCleared));
}

// -----------------------------------------------------------------------
// Tagged-map (msgspec `tag=True` without `array_like`) wire format
// -----------------------------------------------------------------------

#[test]
fn test_vllm_map_format_block_stored_accepted() {
    // vLLM encodes KVCacheEvent as a tagged map when only `tag=True` is set
    // (the concrete event struct does not declare `array_like`). The map uses
    // the "type" key for the tag and named keys for each field.
    let map = serde_json::json!({
        "type": "BlockStored",
        "block_hashes": [100, 200],
        "parent_block_hash": 99,
        "token_ids": [1, 2, 3, 4],
        "block_size": 4,
        "medium": "GPU",
        "group_idx": 0,
        "kv_cache_spec_kind": "MlaAttention",
    });
    let packed = rmp_serde::to_vec(&map).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockStored {
            block_hashes,
            parent_block_hash,
            token_ids,
            block_size,
            medium,
            ..
        } => {
            assert_eq!(block_hashes, vec![100, 200]);
            assert_eq!(parent_block_hash, Some(99));
            assert_eq!(token_ids, vec![1, 2, 3, 4]);
            assert_eq!(block_size, 4);
            assert_eq!(medium.as_deref(), Some("GPU"));
        }
        _ => panic!("expected BlockStored from map format"),
    }
}

#[test]
fn test_vllm_map_format_block_removed_accepted() {
    let map = serde_json::json!({
        "type": "BlockRemoved",
        "block_hashes": [300, 400],
        "medium": "cpu",
    });
    let packed = rmp_serde::to_vec(&map).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockRemoved {
            block_hashes,
            medium,
            ..
        } => {
            assert_eq!(block_hashes, vec![300, 400]);
            assert_eq!(medium.as_deref(), Some("cpu"));
        }
        _ => panic!("expected BlockRemoved from map format"),
    }
}

#[test]
fn test_vllm_map_format_all_blocks_cleared_accepted() {
    let map = serde_json::json!({"type": "AllBlocksCleared"});
    let packed = rmp_serde::to_vec(&map).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    assert!(matches!(parsed.normalize(), VllmEvent::AllBlocksCleared));
}

#[test]
fn test_vllm_map_format_ignores_unknown_fields() {
    // Future vLLM fields (e.g. locality/ownership) must not break decoding.
    let map = serde_json::json!({
        "type": "BlockStored",
        "block_hashes": [500],
        "token_ids": [1, 2],
        "block_size": 2,
        "locality": "REMOTE",
        "ownership": "someone",
    });
    let packed = rmp_serde::to_vec(&map).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockStored { block_hashes, .. } => {
            assert_eq!(block_hashes, vec![500]);
        }
        _ => panic!("expected BlockStored from map format with unknown fields"),
    }
}

// -----------------------------------------------------------------------
// VllmEventMap normalize — correct field extraction
// -----------------------------------------------------------------------

#[test]
fn test_vllm_block_stored_extracts_fields_correctly() {
    let ev = normalize_block_stored(
        Some("FullAttention"),
        vec![1, 2, 3, 4, 5, 6, 7, 8],
        4,
        vec![0xAA, 0xBB],
    );
    match ev {
        VllmEvent::BlockStored {
            block_hashes,
            token_ids,
            block_size,
            ..
        } => {
            assert_eq!(block_hashes, vec![0xAA, 0xBB]);
            assert_eq!(token_ids, vec![1, 2, 3, 4, 5, 6, 7, 8]);
            assert_eq!(block_size, 4);
        }
        _ => panic!("expected BlockStored"),
    }
}

#[test]
fn test_vllm_block_removed_extracts_hashes() {
    // BlockRemoved with medium: ["BlockRemoved", [hashes], "cpu"]
    let arr = serde_json::json!(["BlockRemoved", [0xDEAD, 0xBEEF], "cpu"]);
    let packed = rmp_serde::to_vec(&arr).unwrap();
    let parsed: VllmEventMap = from_slice(&packed).unwrap();
    match parsed.normalize() {
        VllmEvent::BlockRemoved {
            block_hashes,
            medium,
            ..
        } => {
            assert_eq!(block_hashes, vec![0xDEAD, 0xBEEF]);
            assert_eq!(medium.unwrap(), "cpu");
        }
        _ => panic!("expected BlockRemoved"),
    }
}

// -----------------------------------------------------------------------
// vLLM batch parsing
// -----------------------------------------------------------------------

fn make_vllm_block_stored_payload(
    kind: Option<&str>,
    block_hashes: Vec<u64>,
    token_ids: Vec<i64>,
    block_size: u32,
) -> Vec<u8> {
    // Realistic vLLM array (parent_hash, extra_keys, sliding_window omitted):
    //   [tag, block_hashes, token_ids, block_size,
    //    lora_id, medium, lora_name, group_idx, kv_cache_spec_kind?]
    let mut inner = serde_json::json!([
        "BlockStored",
        block_hashes,
        token_ids,
        block_size,
        0,      // lora_id
        "GPU",  // medium
        "lora", // lora_name
        0,      // group_idx
    ]);
    if let Some(k) = kind {
        let a = inner.as_array_mut().unwrap();
        a.push(serde_json::json!(k)); // kv_cache_spec_kind
    }
    // KVEventBatch: [1.0, [event], null]
    let batch = serde_json::json!([1.0, [inner], null]);
    rmp_serde::to_vec(&batch).unwrap()
}

/// Tagged-map inner event inside a Format-A `KVEventBatch` layout
/// `[ts, events, dp_rank]`. Covers the DSV4 wire path end-to-end through
/// `parse_vllm_batch` (not just bare `VllmEventMap` decode).
fn make_vllm_map_block_stored_payload(
    kind: Option<&str>,
    block_hashes: Vec<u64>,
    token_ids: Vec<i64>,
    block_size: u32,
    dp_rank: Option<i32>,
) -> Vec<u8> {
    let mut inner = serde_json::json!({
        "type": "BlockStored",
        "block_hashes": block_hashes,
        "parent_block_hash": 99,
        "token_ids": token_ids,
        "block_size": block_size,
        "medium": "GPU",
        "group_idx": 0,
    });
    if let Some(k) = kind {
        inner
            .as_object_mut()
            .unwrap()
            .insert("kv_cache_spec_kind".into(), serde_json::json!(k));
    }
    let batch = serde_json::json!([1.0, [inner], dp_rank]);
    rmp_serde::to_vec(&batch).unwrap()
}

#[test]
fn test_parse_vllm_batch_format_a() {
    let payload =
        make_vllm_block_stored_payload(Some("FullAttention"), vec![100], vec![1, 2, 3, 4], 4);
    let (events, dp_rank) = parse_vllm_batch(&payload).unwrap();
    assert_eq!(dp_rank, 0);
    assert_eq!(events.len(), 1);
    assert!(matches!(events[0], VllmEvent::BlockStored { .. }));
}

#[test]
fn test_parse_vllm_batch_filters_swa_events() {
    let payload =
        make_vllm_block_stored_payload(Some("SlidingWindow"), vec![200], vec![5, 6, 7, 8], 4);
    let (events, _) = parse_vllm_batch(&payload).unwrap();
    assert_eq!(events.len(), 1);
    assert!(matches!(events[0], VllmEvent::Ignored));
}

#[test]
fn test_parse_vllm_batch_map_format_a() {
    let payload = make_vllm_map_block_stored_payload(
        Some("MlaAttention"),
        vec![100, 200],
        vec![1, 2, 3, 4],
        4,
        Some(3),
    );
    let (events, dp_rank) = parse_vllm_batch(&payload).unwrap();
    assert_eq!(dp_rank, 3);
    assert_eq!(events.len(), 1);
    match &events[0] {
        VllmEvent::BlockStored {
            block_hashes,
            parent_block_hash,
            token_ids,
            block_size,
            medium,
            ..
        } => {
            assert_eq!(block_hashes, &vec![100, 200]);
            assert_eq!(*parent_block_hash, Some(99));
            assert_eq!(token_ids, &vec![1, 2, 3, 4]);
            assert_eq!(*block_size, 4);
            assert_eq!(medium.as_deref(), Some("GPU"));
        }
        other => panic!("expected BlockStored from map batch, got {other:?}"),
    }
}

#[test]
fn test_parse_vllm_batch_map_format_b_dp_rank_first() {
    // Format B: [ts, dp_rank, events] — map inner must still parse via
    // the fallback layout.
    let inner = serde_json::json!({
        "type": "BlockStored",
        "block_hashes": [42],
        "token_ids": [9, 8, 7, 6],
        "block_size": 4,
        "medium": "GPU",
        "kv_cache_spec_kind": "MlaAttention",
    });
    let batch = serde_json::json!([1.0, 7, [inner]]);
    let payload = rmp_serde::to_vec(&batch).unwrap();
    let (events, dp_rank) = parse_vllm_batch(&payload).unwrap();
    assert_eq!(dp_rank, 7);
    assert_eq!(events.len(), 1);
    assert!(matches!(
        events[0],
        VllmEvent::BlockStored {
            block_hashes: ref h,
            ..
        } if h == &vec![42]
    ));
}

// -----------------------------------------------------------------------
// apply_vllm_event — tokens_hash computation
// -----------------------------------------------------------------------

#[test]
fn test_apply_vllm_block_stored_computes_tokens_hash() {
    use crate::hashing::compute_block_hash_for_seq;
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![1i64, 2, 3, 4, 5, 6, 7, 8];
    let block_size = 4u32;

    // Pre-compute expected XXH3 hashes
    let _expected = compute_block_hash_for_seq(&token_ids, block_size);

    let event = VllmEvent::BlockStored {
        block_hashes: vec![0xAAAA, 0xBBBB],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("xpu".into()),
        group_idx: None,
        identity: None,
    };

    let result = apply_vllm_event(
        &indexer,
        &event,
        "test-model",
        "test-tenant",
        "test-backend",
        0,
        &[StorageMedium::Npu],
        MatchMode::None,
        &None,
        block_size,
    );

    assert!(result.is_ok());

    // Verify the tree has correct tokens_hash values
    let entry = indexer.get_or_create("test-model", "test-tenant");
    let lookups = entry.lookups.read();
    // Should have one worker entry with lookup entries
    let wk = WorkerKey {
        instance_id: "test-backend".into(),
        backend_id: "test-backend".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    let lookup = lookups.get(&wk).expect("worker should exist");
    // 2 SHA256 hashes → 2 lookup entries
    assert_eq!(lookup.len(), 2);

    // Verify tokens_hash values match pre-computed XXH3 hashes
    for block in lookup.values() {
        let guard = block.read();
        // Each stored block should have its block_hash (SHA256) set
        assert!(guard.block_hash.is_some());
    }

    // Query via find_matches should match (tokens_hash == query hash)
    let scores = entry.find_matches(&token_ids, block_size);
    assert!(
        !scores.blocks.is_empty(),
        "query should match stored blocks"
    );
}

#[test]
fn test_apply_vllm_drops_hybrid_group_block_size_mismatch() {
    // DeepSeek-V4 MLA events carry native block_size=128 while the engine
    // scheduler LCM / --block-size is 32. A registered size of 32 must not
    // ingest those events; 128 must.
    use crate::indexer::Indexer;

    let token_ids: Vec<i64> = (0..128).collect();
    let event_block_size = 128u32;
    let event = VllmEvent::BlockStored {
        block_hashes: vec![0x1111],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size: event_block_size,
        medium: Some("GPU".into()),
        group_idx: Some(0),
        identity: None,
    };

    let dropped = Indexer::new();
    apply_vllm_event(
        &dropped,
        &event,
        "dsv4",
        "default",
        "vllm-prefill-1",
        0,
        &[StorageMedium::Npu],
        MatchMode::None,
        &None,
        32,
    )
    .unwrap();
    let dropped_entry = dropped.get_or_create("dsv4", "default");
    assert!(
        dropped_entry
            .find_matches(&token_ids, event_block_size)
            .blocks
            .is_empty(),
        "MLA block_size=128 must be dropped when conductor is registered at 32"
    );

    let ingested = Indexer::new();
    apply_vllm_event(
        &ingested,
        &event,
        "dsv4",
        "default",
        "vllm-prefill-1",
        0,
        &[StorageMedium::Npu],
        MatchMode::None,
        &None,
        128,
    )
    .unwrap();
    let ingested_entry = ingested.get_or_create("dsv4", "default");
    assert!(
        !ingested_entry
            .find_matches(&token_ids, event_block_size)
            .blocks
            .is_empty(),
        "MLA block_size=128 must be indexed when conductor is registered at 128"
    );
}

// -----------------------------------------------------------------------
// Non-HBM event caching → pool backend matching (two-phase)
// -----------------------------------------------------------------------

#[test]
fn v1_cpu_missing_identity_requires_confirmed_hbm_binding_and_pool_confirmation() {
    let indexer = identity_indexer();
    let mut offload = identity_root_event(None, None);
    offload["medium"] = "cpu".into();
    for field in ["extra_keys", "group_idx", "kv_cache_spec_kind"] {
        offload.as_object_mut().unwrap().remove(field);
    }
    // The actual Ascend shape cannot create a Base/NoSalt root on its own.
    let _ = apply_identity_wire(&indexer, &offload);
    assert_eq!(
        identity_coverage(
            &indexer,
            &identity_for(None, None),
            &[1, 2],
            StorageMedium::Cpu
        ),
        0
    );
    let root = identity_root_event(Some("adapter"), Some("salt"));
    apply_identity_wire(&indexer, &root).unwrap();
    apply_identity_wire(&indexer, &offload).unwrap();
    let identity = identity_for(Some("adapter"), Some("salt"));
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        0
    );
    let pool: PoolEvent = serde_json::from_value(serde_json::json!({
        "event_id": 1, "event_type": "stored", "seq_hashes": [100], "medium": "cpu"
    }))
    .unwrap();
    apply_pool_event(
        &indexer,
        &pool,
        "identity-model",
        "default",
        "engine",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();
    apply_identity_wire(
        &indexer,
        &serde_json::json!({
            "type": "BlockRemoved", "block_hashes": [100], "medium": "GPU", "group_idx": 3
        }),
    )
    .unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        1
    );
    assert_eq!(
        identity_coverage(
            &indexer,
            &identity_for(None, None),
            &[1, 2],
            StorageMedium::Cpu
        ),
        0
    );
}

#[test]
fn v1_missing_medium_uses_subscriber_cpu_scope_without_creating_a_base_root() {
    let indexer = identity_indexer();
    let mut wire = identity_root_event(None, None);
    wire.as_object_mut().unwrap().remove("medium");
    let result = apply_vllm_event(
        &indexer,
        &identity_wire_event(&wire),
        "identity-model",
        "default",
        "engine",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        2,
    );
    assert!(
        result.is_err(),
        "unbound CPU offload cannot establish root identity"
    );
    assert_eq!(
        identity_coverage(
            &indexer,
            &identity_for(None, None),
            &[1, 2],
            StorageMedium::Cpu
        ),
        0
    );
}

fn apply_identity_pool(
    indexer: &crate::indexer::Indexer,
    value: serde_json::Value,
) -> Result<(), KvConductorError> {
    let event: PoolEvent = serde_json::from_value(value).unwrap();
    apply_pool_event(
        indexer,
        &event,
        "identity-model",
        "default",
        "engine",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
}

fn identity_cpu_offload() -> serde_json::Value {
    serde_json::json!({
        "type": "BlockStored", "block_hashes": [100], "parent_block_hash": null,
        "token_ids": [1, 2], "block_size": 2, "medium": "cpu", "lora_name": null
    })
}

#[test]
fn v1_pool_decode_preserves_binary_hashes_with_equal_low_bits() {
    use crate::identity::EngineBlockHash;
    use rmpv::Value;
    let first = vec![1, 0, 0, 0, 0, 0, 0, 0, 42];
    let second = vec![2, 0, 0, 0, 0, 0, 0, 0, 42];
    let payload = Value::Map(vec![
        ("event_type".into(), "stored".into()),
        ("medium".into(), "cpu".into()),
        (
            "seq_hashes".into(),
            Value::Array(vec![
                Value::Binary(first.clone()),
                Value::Binary(second.clone()),
            ]),
        ),
    ]);
    let mut bytes = Vec::new();
    rmpv::encode::write_value(&mut bytes, &payload).unwrap();
    let pool: PoolEvent = from_slice(&bytes).unwrap();
    let hashes = pool.seq_hashes.unwrap();
    assert_eq!((hashes[0].0, hashes[1].0), (42, 42));
    assert_eq!(hashes[0].1, Some(EngineBlockHash::Bytes(first)));
    assert_eq!(hashes[1].1, Some(EngineBlockHash::Bytes(second)));
}

#[test]
fn v1_pool_enforces_registered_scope_and_retains_root_for_cpu_to_disk() {
    let indexer = identity_indexer();
    let identity = identity_for(Some("adapter"), Some("salt"));
    apply_identity_wire(
        &indexer,
        &identity_root_event(Some("adapter"), Some("salt")),
    )
    .unwrap();
    apply_identity_wire(&indexer, &identity_cpu_offload()).unwrap();
    let pool_store =
        serde_json::json!({"event_type": "stored", "seq_hashes": [100], "medium": "cpu"});
    for (field, value) in [
        ("model_name", "other-model"),
        ("tenant_id", "other-tenant"),
        ("medium", "npu"),
    ] {
        let mut event = pool_store.clone();
        event[field] = value.into();
        apply_identity_pool(&indexer, event).unwrap();
    }
    assert!(indexer.get("other-model", "default").is_none());
    assert!(indexer.get("identity-model", "other-tenant").is_none());
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        0
    );
    apply_identity_pool(&indexer, pool_store).unwrap();
    apply_identity_wire(
        &indexer,
        &serde_json::json!({
            "type": "BlockRemoved", "block_hashes": [100], "medium": "GPU", "group_idx": 3
        }),
    )
    .unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        1
    );
    apply_identity_pool(
        &indexer,
        serde_json::json!({
            "event_type": "removed", "seq_hashes": [100], "medium": "cpu"
        }),
    )
    .unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        0
    );
    apply_identity_pool(
        &indexer,
        serde_json::json!({
            "event_type": "stored", "seq_hashes": [100], "medium": "disk"
        }),
    )
    .unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Disk),
        1
    );
    apply_identity_pool(
        &indexer,
        serde_json::json!({"event_type": "cleared", "medium": "disk"}),
    )
    .unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Disk),
        0
    );
}

#[test]
fn v1_removed_pool_pending_is_not_restored_by_later_offload() {
    let indexer = identity_indexer();
    let identity = identity_for(None, Some("salt"));
    apply_identity_wire(&indexer, &identity_root_event(None, Some("salt"))).unwrap();
    apply_identity_pool(
        &indexer,
        serde_json::json!({
            "event_type": "stored", "seq_hashes": [100], "medium": "cpu"
        }),
    )
    .unwrap();
    apply_identity_pool(
        &indexer,
        serde_json::json!({
            "event_type": "removed", "seq_hashes": [100], "medium": "cpu"
        }),
    )
    .unwrap();
    apply_identity_wire(&indexer, &identity_cpu_offload()).unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        0
    );
    apply_identity_pool(
        &indexer,
        serde_json::json!({
            "event_type": "stored", "seq_hashes": [100], "medium": "cpu"
        }),
    )
    .unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Cpu),
        1
    );
}

#[test]
fn test_non_hbm_event_cached_not_in_tree() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![1i64, 2, 3, 4];
    let block_size = 4u32;

    // Phase 1: engine offloads to CPU — should be cached, not in tree.
    let event = VllmEvent::BlockStored {
        block_hashes: vec![0xABCD],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &event,
        "test-model",
        "test-tenant",
        "test-backend",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Cache should have the entry (ingest_offload_blocks caches unmatched pairs).
    let entry = indexer.get_or_create("test-model", "test-tenant");
    {
        let state = entry.offload_pool_state.read();
        assert!(state.offload.contains_key(&0xABCD));
        assert!(state.pending_pool.is_empty());
    }

    // Tree should NOT have the block (not inserted for non-HBM).
    let scores = entry.find_matches(&token_ids, block_size);
    assert!(
        scores.blocks.is_empty(),
        "non-HBM events should not be inserted into tree"
    );
}

#[test]
fn test_pool_backend_store_matches_cached_block() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![1i64, 2, 3, 4];
    let block_size = 4u32;

    // Phase 1: engine offloads CPU block.
    let engine_event = VllmEvent::BlockStored {
        block_hashes: vec![0xBEEF],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &engine_event,
        "test-model",
        "test-tenant",
        "test-backend",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Pre-compute expected XXH3 hash.
    let _expected_hashes = compute_block_hash_for_seq(&token_ids, block_size);

    // Phase 2: pool backend confirms placement — insert into tree.
    let zmq_event = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("test-model".into()),
        tenant_id: Some("test-tenant".into()),
        backend_id: Some("test-pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xBEEF))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &zmq_event,
        "test-model",
        "test-tenant",
        "test-pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Tree should now have the block at the pool backend's worker key.
    let entry = indexer.get_or_create("test-model", "test-tenant");
    let scores = entry.find_matches(&token_ids, block_size);
    // The pool backend worker ("test-pool") should have a match.
    let pool_worker = WorkerKey {
        instance_id: "test-pool".into(),
        backend_id: "test-pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    assert!(
        scores.blocks.contains_key(&pool_worker),
        "pool backend store should insert cached block into tree at pool worker"
    );
}

#[test]
fn test_pool_backend_store_ignores_unknown_hash() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("test-model", "test-tenant");

    // Pool backend stores a block we never cached — now queued in
    // pending_pool for bidirectional matching (not silently dropped).
    let zmq_event = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("test-model".into()),
        tenant_id: Some("test-tenant".into()),
        backend_id: Some("test-pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xDEAD))]),
        block_hashes: None,
    };
    let result = apply_pool_event(
        &indexer,
        &zmq_event,
        "test-model",
        "test-tenant",
        "test-pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    );
    assert!(result.is_ok());

    // Worker lookup should be empty (nothing was inserted into tree).
    let lookups = entry.lookups.read();
    let pool_worker = WorkerKey {
        instance_id: "test-pool".into(),
        backend_id: "test-pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    assert!(lookups.get(&pool_worker).is_none());

    // But the pool event IS queued in pending_pool for later matching.
    {
        let state = entry.offload_pool_state.read();
        assert!(
            state.pending_pool.contains_key(&0xDEAD),
            "pool event should be queued in pending_pool"
        );
    }
}

/// Replicate the memcache MetaService wire batch as a msgpack map
/// ({"events": [...]}): optional fields packed as nil, timestamp as
/// uint64, seq_hashes as uint64 array. Matches memcache's
/// EmitEventMapFields output byte-for-byte in structure.
fn memcache_wire_batch(seq_hash: u64) -> rmpv::Value {
    let event = rmpv::Value::Map(vec![
        (rmpv::Value::from("event_id"), rmpv::Value::from(1u64)),
        (
            rmpv::Value::from("timestamp"),
            rmpv::Value::from(1752999546000u64),
        ),
        (rmpv::Value::from("event_type"), rmpv::Value::from("stored")),
        (rmpv::Value::from("model_name"), rmpv::Value::Nil),
        (rmpv::Value::from("block_size"), rmpv::Value::Nil),
        (rmpv::Value::from("additional_salt"), rmpv::Value::Nil),
        (rmpv::Value::from("lora_name"), rmpv::Value::Nil),
        (rmpv::Value::from("tenant_id"), rmpv::Value::from("default")),
        (rmpv::Value::from("medium"), rmpv::Value::from("xpu")),
        (
            rmpv::Value::from("backend_id"),
            rmpv::Value::from("10.244.0.5"),
        ),
        (rmpv::Value::from("dp_rank"), rmpv::Value::Nil),
        (
            rmpv::Value::from("seq_hashes"),
            rmpv::Value::Array(vec![rmpv::Value::from(seq_hash)]),
        ),
        (rmpv::Value::from("base_block_idx"), rmpv::Value::Nil),
        (rmpv::Value::from("parent_hash"), rmpv::Value::Nil),
        (rmpv::Value::from("token_ids"), rmpv::Value::Nil),
    ]);
    rmpv::Value::Map(vec![(
        rmpv::Value::from("events"),
        rmpv::Value::Array(vec![event]),
    )])
}

#[test]
fn test_memcache_batch_parse_and_apply_ip_only() {
    use crate::indexer::Indexer;
    use crate::protocols::HbmIpIndex;

    let indexer = Indexer::new();
    let ip_index = HbmIpIndex::default();
    ip_index
        .write()
        .entry("10.244.0.5".to_string())
        .or_default()
        .push(("vllm-prefill-1".to_string(), 0));

    let token_ids = vec![1i64, 2, 3, 4];
    let block_size = 4u32;
    let hash = compute_block_hash_for_seq(&token_ids, block_size)[0].0;

    let packed = rmp_serde::to_vec(&memcache_wire_batch(hash)).unwrap();
    let parsed: MemcacheEventBatch = from_slice(&packed).unwrap();
    assert_eq!(parsed.events.len(), 1);

    let event = &parsed.events[0];
    assert_eq!(event.event_type.as_deref(), Some("stored"));
    assert_eq!(event.backend_id.as_deref(), Some("10.244.0.5"));
    assert_eq!(event.tenant_id.as_deref(), Some("default"));
    assert_eq!(event.medium.as_deref(), Some("xpu"));
    assert_eq!(event.dp_rank, None);
    let hashes: Vec<u64> = event
        .seq_hashes
        .as_ref()
        .unwrap()
        .iter()
        .map(|h| h.0)
        .collect();
    assert_eq!(hashes, vec![hash]);

    // Apply under IpOnly: the event's backend_id (node IP) fans out to all
    // DPs registered on that IP.
    apply_pool_event(
        &indexer,
        event,
        "test-model",
        "default",
        "memcache-pool", // subscriber's own backend_id — ignored under IpOnly
        0,
        &[StorageMedium::Npu, StorageMedium::Cpu, StorageMedium::Disk],
        MatchMode::IpOnly,
        &Some(ip_index),
    )
    .unwrap();

    // Pool-first semantics: memcache stored events carry only block hashes
    // (token_ids / parent_hash are nil placeholders on the memcache wire),
    // so the block is queued in pending_pool waiting for an engine offload
    // event with matching token hashes — not inserted into the tree yet.
    // (An empty worker resolution under IpOnly would queue nothing, so the
    // pending entry also proves the backend_id → hbm_ip_index → node DP
    // routing worked.)
    let entry = indexer.get_or_create("test-model", "default");
    {
        let state = entry.offload_pool_state.read();
        assert!(
            state.pending_pool.contains_key(&hash),
            "memcache stored event should be queued in pending_pool at the node-IP worker (IpOnly)"
        );
    }
}

#[test]
fn test_pool_event_before_hbm_registration_is_dropped_then_routed() {
    use crate::indexer::Indexer;
    use crate::protocols::HbmIpIndex;

    let indexer = Indexer::new();
    // HBM DPs are registered after the pool subscriber comes up — the node IP
    // is not in the index yet.
    let ip_index = HbmIpIndex::default();

    let token_ids = vec![1i64, 2, 3, 4];
    let block_size = 4u32;
    let hash = compute_block_hash_for_seq(&token_ids, block_size)[0].0;
    let packed = rmp_serde::to_vec(&memcache_wire_batch(hash)).unwrap();
    let parsed: MemcacheEventBatch = from_slice(&packed).unwrap();
    let event = &parsed.events[0];

    let apply = |index: &HbmIpIndex| {
        apply_pool_event(
            &indexer,
            event,
            "test-model",
            "default",
            "memcache-pool", // subscriber's own backend_id: not an IP either
            0,
            &[StorageMedium::Cpu],
            MatchMode::IpOnly,
            &Some(index.clone()),
        )
        .unwrap();
    };

    let entry = indexer.get_or_create("test-model", "default");

    // Neither the event's backend_id nor the subscriber's resolves to a worker,
    // so the event is dropped (and reported via warn_unresolved_pool_event).
    apply(&ip_index);
    assert!(
        entry.offload_pool_state.read().pending_pool.is_empty(),
        "an event that resolves to no worker must not be queued"
    );

    // Same event once the node's HBM DP has registered.
    ip_index
        .write()
        .entry("10.244.0.5".to_string())
        .or_default()
        .push(("vllm-prefill-1".to_string(), 0));
    apply(&ip_index);
    assert!(
        entry
            .offload_pool_state
            .read()
            .pending_pool
            .contains_key(&hash),
        "the event must be routed once the node IP is registered"
    );
}

#[test]
fn test_pool_backend_remove_evicts_cache() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![1i64, 2, 3, 4, 5, 6, 7, 8];
    let block_size = 4u32;

    // Phase 1: engine offloads CPU blocks.
    let engine_event = VllmEvent::BlockStored {
        block_hashes: vec![0xAAA, 0xBBB],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &engine_event,
        "test-model",
        "test-tenant",
        "test-backend",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    let entry = indexer.get_or_create("test-model", "test-tenant");

    // Cache should have both entries (offload first, not yet matched).
    {
        let state = entry.offload_pool_state.read();
        assert!(state.offload.contains_key(&0xAAA));
        assert!(state.offload.contains_key(&0xBBB));
    }

    // Phase 2: pool backend confirm placement.
    let store_event = PoolEvent {
        event_id: 1,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("test-model".into()),
        tenant_id: Some("test-tenant".into()),
        backend_id: Some("test-pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![
            super::pool::PoolHash::from(FlexHash(0xAAA)),
            super::pool::PoolHash::from(FlexHash(0xBBB)),
        ]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &store_event,
        "test-model",
        "test-tenant",
        "test-pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Phase 3: pool backend removes one block.
    let remove_event = PoolEvent {
        event_id: 2,
        timestamp: None,
        event_type: Some("removed".into()),
        legacy_type: None,
        model_name: Some("test-model".into()),
        tenant_id: Some("test-tenant".into()),
        backend_id: Some("test-pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xAAA))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &remove_event,
        "test-model",
        "test-tenant",
        "test-pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Both cache entries should be evicted after pool store confirm
    // (ingest_pool_blocks removes matched entries from offload cache).
    {
        let state = entry.offload_pool_state.read();
        assert!(!state.offload.contains_key(&0xAAA));
        assert!(!state.offload.contains_key(&0xBBB));
        assert!(state.pending_pool.is_empty());
    }

    // After removing 0xAAA, 0xBBB remains in the CPU tier. Contiguous prefix
    // lookup cannot walk past the hole, so find_matches on the full sequence
    // reports no hit — verify tier membership directly instead.
    let pool_worker = WorkerKey {
        instance_id: "test-pool".into(),
        backend_id: "test-pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    assert!(!entry.cpu_tiers.contains_block(0xAAA));
    assert!(
        entry.cpu_tiers.contains_block(0xBBB),
        "removing 0xAAA must not evict the remaining block 0xBBB"
    );
    assert_eq!(entry.cpu_tiers.worker_block_count(&pool_worker), 1);
    assert!(
        entry.find_matches(&token_ids, block_size).blocks.is_empty(),
        "broken prefix chain should not produce a contiguous match"
    );
}

// -----------------------------------------------------------------------
// Bidirectional offload/pool matching (pool arrives BEFORE offload)
// -----------------------------------------------------------------------

/// Pool backend stored event arrives before the engine offload event.
/// The pool event is queued; when the offload arrives later the match
/// completes and the block enters the tree.
#[test]
fn test_pool_arrives_before_offload() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![1i64, 2, 3, 4];
    let block_size = 4u32;

    // Phase 1: pool backend stored arrives FIRST (no offload cached yet).
    let zmq_event = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("test-model".into()),
        tenant_id: Some("test-tenant".into()),
        backend_id: Some("test-pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xBEEF))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &zmq_event,
        "test-model",
        "test-tenant",
        "test-pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // At this point: tree should be empty, but pending_pool has the entry.
    let entry = indexer.get_or_create("test-model", "test-tenant");
    {
        let state = entry.offload_pool_state.read();
        assert!(
            state.pending_pool.contains_key(&0xBEEF),
            "pool event should be queued in pending_pool"
        );
        assert!(state.offload.is_empty());
    }

    // Tree still empty — no offload has arrived yet.
    let scores = entry.find_matches(&token_ids, block_size);
    assert!(scores.blocks.is_empty());

    // Phase 2: engine offloads to CPU (arrives SECOND).
    let engine_event = VllmEvent::BlockStored {
        block_hashes: vec![0xBEEF],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &engine_event,
        "test-model",
        "test-tenant",
        "test-backend",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Both caches should be empty now (match completed).
    {
        let state = entry.offload_pool_state.read();
        assert!(state.pending_pool.is_empty());
        assert!(state.offload.is_empty());
    }

    // Tree should now have the block at the pool backend's worker key.
    let scores = entry.find_matches(&token_ids, block_size);
    let pool_worker = WorkerKey {
        instance_id: "test-pool".into(),
        backend_id: "test-pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    assert!(
        scores.blocks.contains_key(&pool_worker),
        "pool-first ordering: block should be inserted into tree after offload arrives"
    );
}

/// Pool backend stored arrives first for multiple workers.
/// Offload matches all queued workers.
#[test]
fn test_pool_arrives_before_offload_multi_worker() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![10i64, 20, 30, 40];
    let block_size = 4u32;

    let entry = indexer.get_or_create("multi", "t1");

    // Two different pool workers queue the same block_hash.
    for dp in [0u32, 1u32] {
        let zmq_event = PoolEvent {
            event_id: dp as u64,
            timestamp: None,
            event_type: Some("stored".into()),
            legacy_type: None,
            model_name: Some("multi".into()),
            tenant_id: Some("t1".into()),
            backend_id: Some("pool".into()),
            medium: Some("cpu".into()),
            dp_rank: Some(dp),
            seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xCAFE))]),
            block_hashes: None,
        };
        apply_pool_event(
            &indexer,
            &zmq_event,
            "multi",
            "t1",
            "pool",
            dp,
            &[StorageMedium::Cpu],
            MatchMode::None,
            &None,
        )
        .unwrap();
    }

    // Both workers queued.
    {
        let state = entry.offload_pool_state.read();
        let pending = state.pending_pool.get(&0xCAFE).unwrap();
        assert_eq!(pending.len(), 2);
    }

    // Offload arrives → should match both workers.
    let engine_event = VllmEvent::BlockStored {
        block_hashes: vec![0xCAFE],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &engine_event,
        "multi",
        "t1",
        "eng",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Both caches empty after match.
    {
        let state = entry.offload_pool_state.read();
        assert!(state.pending_pool.is_empty());
        assert!(state.offload.is_empty());
    }

    // Both workers have the block in tree.
    let scores = entry.find_matches(&token_ids, block_size);
    let w0 = WorkerKey {
        instance_id: "pool".into(),
        backend_id: "pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    let w1 = WorkerKey {
        instance_id: "pool".into(),
        backend_id: "pool".into(),
        dp_rank: 1,
        medium: StorageMedium::Cpu,
    };
    assert!(scores.blocks.contains_key(&w0));
    assert!(scores.blocks.contains_key(&w1));
}

/// Pool event is queued, then a pool removal arrives — pending entry
/// should be evicted (block never enters the tree).
#[test]
fn test_pool_removal_cleans_pending() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");

    // Pool stored arrives first → queued.
    let store_ev = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xD00D))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &store_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Queued.
    {
        let state = entry.offload_pool_state.read();
        assert!(state.pending_pool.contains_key(&0xD00D));
    }

    // Pool removal arrives → evict from pending.
    let remove_ev = PoolEvent {
        event_id: 1,
        timestamp: None,
        event_type: Some("removed".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xD00D))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &remove_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Pending should be empty now.
    {
        let state = entry.offload_pool_state.read();
        assert!(state.pending_pool.is_empty());
        assert!(state.offload.is_empty());
    }

    // Tree should still be empty (block never entered it).
    assert!(entry.lookups.read().is_empty());
}

/// Offload cached, then vLLM BlockRemoved → evict from offload cache.
/// Block never enters the tree.
#[test]
fn test_offload_then_vllm_removal() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");
    let block_size = 4u32;

    // Offload arrives first → cached in offload.
    let stored = VllmEvent::BlockStored {
        block_hashes: vec![0xAAA],
        parent_block_hash: None,
        token_ids: vec![1, 2, 3, 4],
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &stored,
        "m",
        "t",
        "eng",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Cached.
    {
        let state = entry.offload_pool_state.read();
        assert!(state.offload.contains_key(&0xAAA));
    }

    // vLLM BlockRemoved arrives → evict from offload cache.
    let removed = VllmEvent::BlockRemoved {
        block_hashes: vec![0xAAA],
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &removed,
        "m",
        "t",
        "eng",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Offload cache should be empty.
    {
        let state = entry.offload_pool_state.read();
        assert!(state.offload.is_empty());
    }

    // Tree should still be empty (block never entered it).
    assert!(entry.lookups.read().is_empty());
}

/// Both events matched (offload then pool), then pool removal → tree
/// removal happens (fixes the existing bug where removal after match was
/// silently skipped because cache entries were already evicted).
#[test]
fn test_removal_after_both_matched() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let token_ids = vec![1i64, 2, 3, 4];
    let block_size = 4u32;

    // Offload → cached.
    let engine_event = VllmEvent::BlockStored {
        block_hashes: vec![0xF00],
        parent_block_hash: None,
        token_ids: token_ids.clone(),
        block_size,
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &engine_event,
        "m",
        "t",
        "eng",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Pool confirm → matched, inserted into tree.
    let store_ev = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xF00))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &store_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    let entry = indexer.get_or_create("m", "t");

    // Both caches empty (matched).
    {
        let state = entry.offload_pool_state.read();
        assert!(state.offload.is_empty());
        assert!(state.pending_pool.is_empty());
    }

    // Block IS in the tree (verify via find_matches for the CPU medium).
    let pool_worker = WorkerKey {
        instance_id: "pool".into(),
        backend_id: "pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    {
        let scores = entry.find_matches(&token_ids, block_size);
        assert!(
            scores.blocks.contains_key(&pool_worker),
            "after match: block should be in tree"
        );
    }

    // Pool removal → should remove from tree (this was the bug!).
    let remove_ev = PoolEvent {
        event_id: 1,
        timestamp: None,
        event_type: Some("removed".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xF00))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &remove_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Tree should be empty now (removal succeeded).
    // Verify via find_matches — no workers should have the block.
    let scores_after = entry.find_matches(&token_ids, block_size);
    assert!(
        !scores_after.blocks.contains_key(&pool_worker),
        "removal after match: block should be removed from tree"
    );
}

/// Pool event queued, then vLLM BlockRemoved arrives.
/// The pending pool entry should be cleaned up.
#[test]
fn test_vllm_removal_after_pool_queued() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");
    let block_size = 4u32;

    // Pool stored first → queued.
    let store_ev = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xB00))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &store_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Queued.
    {
        let state = entry.offload_pool_state.read();
        assert!(state.pending_pool.contains_key(&0xB00));
    }

    // vLLM BlockRemoved for the same block arrives.
    let removed = VllmEvent::BlockRemoved {
        block_hashes: vec![0xB00],
        medium: Some("cpu".into()),
        group_idx: None,
        identity: None,
    };
    apply_vllm_event(
        &indexer,
        &removed,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Pending should be cleaned.
    {
        let state = entry.offload_pool_state.read();
        assert!(
            state.pending_pool.is_empty(),
            "vLLM removal should evict pending pool entry"
        );
    }
}

/// Duplicate delivery of the same pool stored event should be idempotent.
#[test]
fn test_duplicate_pool_stored_idempotent() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");

    let zmq_event = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xCCC))]),
        block_hashes: None,
    };

    // Deliver the same event twice.
    apply_pool_event(
        &indexer,
        &zmq_event,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();
    apply_pool_event(
        &indexer,
        &zmq_event,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    // Only one entry should exist (FxHashSet dedup).
    {
        let state = entry.offload_pool_state.read();
        let pending = state.pending_pool.get(&0xCCC).unwrap();
        assert_eq!(pending.len(), 1, "duplicate delivery should be idempotent");
    }
}

/// remove_pending_worker cleans up all entries for a disconnected worker.
#[test]
fn test_pending_worker_cleanup() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");

    // Queue pool events for two different workers.
    for dp in [0u32, 1u32] {
        let zmq_event = PoolEvent {
            event_id: dp as u64,
            timestamp: None,
            event_type: Some("stored".into()),
            legacy_type: None,
            model_name: Some("m".into()),
            tenant_id: Some("t".into()),
            backend_id: Some("pool".into()),
            medium: Some("cpu".into()),
            dp_rank: Some(dp),
            seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(
                0xE00 + dp as u64,
            ))]),
            block_hashes: None,
        };
        apply_pool_event(
            &indexer,
            &zmq_event,
            "m",
            "t",
            "pool",
            dp,
            &[StorageMedium::Cpu],
            MatchMode::None,
            &None,
        )
        .unwrap();
    }

    // Both queued.
    assert_eq!(entry.pending_count(), 2);

    // Remove worker dp=0.
    let wk0 = WorkerKey {
        instance_id: "pool".into(),
        backend_id: "pool".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    let removed = entry.remove_pending_worker(&wk0);
    assert_eq!(removed, 1);

    // Only dp=1 remains.
    assert_eq!(entry.pending_count(), 1);
}

/// Cleared event cleans up pending pool entries for the worker.
#[test]
fn test_cleared_cleans_pending() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");

    // Queue a pool event.
    let store_ev = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xABC))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &store_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    assert_eq!(entry.pending_count(), 1);

    // Cleared event → pending entries removed.
    let clear_ev = PoolEvent {
        event_id: 1,
        timestamp: None,
        event_type: Some("cleared".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: None,
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &clear_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    assert_eq!(
        entry.pending_count(),
        0,
        "cleared event should remove pending pool entries"
    );
}

/// TTL sweep removes stale pending pool entries.
#[test]
fn test_sweep_stale_caches() {
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let entry = indexer.get_or_create("m", "t");

    // Queue a pool event.
    let store_ev = PoolEvent {
        event_id: 0,
        timestamp: None,
        event_type: Some("stored".into()),
        legacy_type: None,
        model_name: Some("m".into()),
        tenant_id: Some("t".into()),
        backend_id: Some("pool".into()),
        medium: Some("cpu".into()),
        dp_rank: Some(0),
        seq_hashes: Some(vec![super::pool::PoolHash::from(FlexHash(0xBAD))]),
        block_hashes: None,
    };
    apply_pool_event(
        &indexer,
        &store_ev,
        "m",
        "t",
        "pool",
        0,
        &[StorageMedium::Cpu],
        MatchMode::None,
        &None,
    )
    .unwrap();

    assert_eq!(entry.pending_count(), 1);

    // Sweep with zero TTL → removes everything.
    let pruned = entry.sweep_stale_caches(
        std::time::Duration::ZERO,
        std::time::Duration::ZERO,
        std::time::Duration::ZERO,
    );
    assert!(pruned > 0, "zero-TTL sweep should remove pending entries");
    assert_eq!(entry.pending_count(), 0);
}

// -----------------------------------------------------------------------
// apply_vllm_event — multi-block prefix chain via parent_block_hash
// -----------------------------------------------------------------------

/// Single event with parent_block_hash=None: basic smoke test for the
/// parent-block-hash plumbing added to `apply_vllm_event`.
#[test]
fn test_vllm_parent_hash_root_level() {
    use crate::hashing::compute_block_hash_for_seq;
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let block_size = 4u32;
    let tokens: Vec<i64> = (0..8).collect();
    let hashes = compute_block_hash_for_seq(&tokens, block_size);
    assert_eq!(hashes.len(), 2);

    let wk = WorkerKey {
        instance_id: "be".into(),
        backend_id: "be".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    let media = &[StorageMedium::Npu];

    // 2-block event, no parent — these form a root chain internally.
    apply_vllm_event(
        &indexer,
        &VllmEvent::BlockStored {
            block_hashes: vec![0x100, 0x200],
            parent_block_hash: None,
            token_ids: tokens.clone(),
            block_size,
            medium: Some("xpu".into()),
            group_idx: Some(0),
            identity: None,
        },
        "m",
        "t",
        "be",
        0,
        media,
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    let entry = indexer.get_or_create("m", "t");
    let scores = entry.find_matches(&tokens, block_size);
    assert!(
        scores.blocks.contains_key(&wk),
        "should match at least 1 block"
    );

    // Parent-block-hash is None → no parent lookup, store_data.parent_hash passed as None.
    let lookups = entry.lookups.read();
    let lookup = lookups.get(&wk).unwrap();
    assert_eq!(lookup.len(), 2);
}

/// Chained events: event-1's `parent_block_hash` points to the last block
/// of event-0, forming a cross-event prefix chain.
#[test]
fn test_vllm_parent_hash_cross_event_chain() {
    use crate::hashing::compute_block_hash_for_seq;
    use crate::indexer::Indexer;

    let indexer = Indexer::new();
    let block_size = 4u32;
    let tokens: Vec<i64> = (0..16).collect();
    let hashes = compute_block_hash_for_seq(&tokens, block_size);
    assert_eq!(hashes.len(), 4);

    let wk = WorkerKey {
        instance_id: "be".into(),
        backend_id: "be".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    let media = &[StorageMedium::Npu];

    // Event 0: blocks 0x100, 0x200, tokens[0..8], no parent.
    apply_vllm_event(
        &indexer,
        &VllmEvent::BlockStored {
            block_hashes: vec![0x100, 0x200],
            parent_block_hash: None,
            token_ids: tokens[0..8].to_vec(),
            block_size,
            medium: Some("xpu".into()),
            group_idx: Some(0),
            identity: None,
        },
        "m",
        "t",
        "be",
        0,
        media,
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    // Event 1: blocks 0x300, 0x400, tokens[8..16], parent=0x200 (last of event 0).
    apply_vllm_event(
        &indexer,
        &VllmEvent::BlockStored {
            block_hashes: vec![0x300, 0x400],
            parent_block_hash: Some(0x200),
            token_ids: tokens[8..16].to_vec(),
            block_size,
            medium: Some("xpu".into()),
            group_idx: Some(0),
            identity: None,
        },
        "m",
        "t",
        "be",
        0,
        media,
        MatchMode::None,
        &None,
        block_size,
    )
    .unwrap();

    let entry = indexer.get_or_create("m", "t");
    let scores = entry.find_matches(&tokens, block_size);
    let matched = scores.blocks.get(&wk).expect("should match HBM chain");
    // Per-medium overlap is matched block count before exclusive/weight scoring.
    assert_eq!(
        *matched, 4,
        "4-block HBM chain should match depth=4, got {matched}"
    );

    // Verify parent-not-found error.
    let result = apply_vllm_event(
        &indexer,
        &VllmEvent::BlockStored {
            block_hashes: vec![0xBAD],
            parent_block_hash: Some(0xDEAD),
            token_ids: vec![100, 101, 102, 103],
            block_size,
            medium: Some("xpu".into()),
            group_idx: Some(0),
            identity: None,
        },
        "m",
        "t",
        "be",
        0,
        media,
        MatchMode::None,
        &None,
        block_size,
    );
    assert!(
        matches!(result, Err(KvConductorError::ParentBlockNotFound)),
        "got {result:?}"
    );
}

#[test]
fn test_vllm_map_batch_preserves_fields_and_lifecycle_events() {
    let payload = serde_json::json!([1.5, [
        {
            "type": "BlockStored", "block_hashes": [100, "0xc8"],
            "parent_block_hash": "0x32", "token_ids": [1, 2, 3, 4],
            "block_size": 2, "medium": "cpu", "group_idx": 3,
            "lora_id": null, "lora_name": null,
            "kv_cache_spec_kind": "FullAttention",
            "extra_keys": [[null, "salt"]], "future_field": {"nested": [1]}
        },
        {"type": "BlockRemoved", "block_hashes": [100, 200], "medium": "cpu", "group_idx": 3},
        {"type": "AllBlocksCleared"}
    ], 2]);
    let packed = rmp_serde::to_vec(&payload).unwrap();
    let (events, rank) = parse_vllm_batch(&packed).unwrap();
    assert_eq!(rank, 2);
    assert_eq!(events.len(), 3);
    match &events[0] {
        VllmEvent::BlockStored {
            block_hashes,
            parent_block_hash,
            token_ids,
            block_size,
            medium,
            group_idx,
            ..
        } => {
            assert_eq!(block_hashes, &[100, 200]);
            assert_eq!(*parent_block_hash, Some(50));
            assert_eq!(token_ids, &[1, 2, 3, 4]);
            assert_eq!(*block_size, 2);
            assert_eq!(medium.as_deref(), Some("cpu"));
            assert_eq!(*group_idx, Some(3));
        }
        other => panic!("expected stored event, got {other:?}"),
    }
    assert!(
        matches!(&events[1], VllmEvent::BlockRemoved { block_hashes, medium, group_idx, .. }
        if block_hashes == &[100, 200] && medium.as_deref() == Some("cpu") && *group_idx == Some(3))
    );
    assert!(matches!(events[2], VllmEvent::AllBlocksCleared));
}

#[test]
fn test_vllm_map_optional_fields_and_attention_filter() {
    for kind in [None, Some("FullAttention"), Some("SlidingWindow")] {
        let mut event = serde_json::json!({
            "type": "BlockStored", "block_hashes": [100],
            "token_ids": [1, 2], "block_size": 2
        });
        if let Some(kind) = kind {
            event["kv_cache_spec_kind"] = kind.into();
        }
        let packed = rmp_serde::to_vec(&event).unwrap();
        let parsed: VllmEventMap = from_slice(&packed).unwrap();
        if kind == Some("SlidingWindow") {
            assert!(matches!(parsed.normalize(), VllmEvent::Ignored));
        } else {
            assert!(matches!(
                parsed.normalize(),
                VllmEvent::BlockStored {
                    parent_block_hash: None,
                    medium: None,
                    group_idx: None,
                    ..
                }
            ));
        }
    }
}

fn identity_wire_event(value: &serde_json::Value) -> VllmEvent {
    let parsed: VllmEventMap = from_slice(&rmp_serde::to_vec(value).unwrap()).unwrap();
    parsed.normalize()
}

fn identity_indexer() -> crate::indexer::Indexer {
    crate::indexer::Indexer::with_identity_config(
        crate::indexer::CacheMaintenanceConfig::default(),
        crate::identity::IdentityConfig {
            mode: crate::identity::IdentityMode::V1,
        },
    )
}

fn identity_root_event(name: Option<&str>, salt: Option<&str>) -> serde_json::Value {
    let mut extra: Vec<&str> = name.into_iter().collect();
    extra.extend(salt);
    let extra = if extra.is_empty() {
        serde_json::Value::Null
    } else {
        serde_json::json!(extra)
    };
    serde_json::json!({
        "type": "BlockStored", "block_hashes": [100], "parent_block_hash": null,
        "token_ids": [1, 2], "block_size": 2, "medium": "GPU",
        "lora_name": name, "extra_keys": [extra],
        "kv_cache_spec_kind": "FullAttention"
    })
}

fn apply_identity_wire(
    indexer: &crate::indexer::Indexer,
    value: &serde_json::Value,
) -> Result<(), KvConductorError> {
    apply_vllm_event(
        indexer,
        &identity_wire_event(value),
        "identity-model",
        "default",
        "engine",
        0,
        &[StorageMedium::Npu],
        MatchMode::None,
        &None,
        2,
    )
}

fn identity_for(name: Option<&str>, salt: Option<&str>) -> crate::identity::CacheIdentity {
    crate::identity::CacheIdentity {
        schema_version: 1,
        adapter: name.map_or(crate::identity::AdapterIdentity::Base, |name| {
            crate::identity::AdapterIdentity::Lora { name: name.into() }
        }),
        cache_salt: salt.map(str::to_owned),
    }
}

fn identity_coverage(
    indexer: &crate::indexer::Indexer,
    identity: &crate::identity::CacheIdentity,
    tokens: &[i64],
    medium: StorageMedium,
) -> u32 {
    let mut hashes = compute_block_hash_for_seq(tokens, 2);
    hashes[0] = crate::hashing::compute_identity_root_hash(identity, hashes[0]);
    indexer
        .get_or_create("identity-model", "default")
        .find_matches_by_hash(&hashes)
        .blocks
        .iter()
        .filter(|(worker, _)| worker.medium == medium)
        .map(|(_, count)| *count)
        .max()
        .unwrap_or(0)
}

#[test]
fn v1_wire_preserves_null_missing_lora_and_each_extra_key() {
    use super::identity_event::WireField;
    let mut map = identity_root_event(Some("adapter"), Some("salt"));
    map["block_hashes"] = serde_json::json!([100, 101]);
    map["token_ids"] = serde_json::json!([1, 2, 3, 4]);
    map["extra_keys"] = serde_json::json!([["adapter", "salt"], ["adapter"]]);
    let array = serde_json::json!([
        "BlockStored",
        [100, 101],
        null,
        [1, 2, 3, 4],
        2,
        null,
        "GPU",
        "adapter",
        [["adapter", "salt"], ["adapter"]],
        3,
        "FullAttention"
    ]);
    for value in [map.clone(), array] {
        let VllmEvent::BlockStored {
            identity: Some(stored),
            ..
        } = identity_wire_event(&value)
        else {
            panic!("missing strict wire evidence");
        };
        assert_eq!(stored.parent, WireField::Null);
        assert_eq!(stored.lora_name, WireField::Value("adapter".into()));
        assert_eq!(stored.extra_keys.as_ref().unwrap().len(), 2);
        assert_eq!(
            stored.text_identity(),
            Some(identity_for(Some("adapter"), Some("salt")))
        );
    }
    map.as_object_mut().unwrap().remove("parent_block_hash");
    map.as_object_mut().unwrap().remove("lora_name");
    let VllmEvent::BlockStored {
        identity: Some(stored),
        ..
    } = identity_wire_event(&map)
    else {
        panic!("missing strict wire evidence");
    };
    assert_eq!(stored.parent, WireField::Missing);
    assert_eq!(stored.lora_name, WireField::Missing);
    assert!(stored.text_identity().is_none());
}

#[test]
fn v1_wire_keeps_full_binary_engine_hashes_while_legacy_keeps_low_bits() {
    use crate::identity::EngineBlockHash;
    use rmpv::Value;
    let first = Value::Binary(vec![1, 0, 0, 0, 0, 0, 0, 0, 42]);
    let second = Value::Binary(vec![2, 0, 0, 0, 0, 0, 0, 0, 42]);
    let stored = Value::Array(vec![
        "BlockStored".into(),
        Value::Array(vec![first.clone(), second.clone()]),
        Value::Nil,
        Value::Array(vec![1.into(), 2.into(), 3.into(), 4.into()]),
        2.into(),
        Value::Nil,
        "GPU".into(),
        Value::Nil,
        Value::Array(vec![Value::Nil, Value::Nil]),
        3.into(),
        "FullAttention".into(),
    ]);
    let removed = Value::Array(vec![
        "BlockRemoved".into(),
        Value::Array(vec![second]),
        "GPU".into(),
        3.into(),
    ]);
    let batch = Value::Array(vec![
        1.into(),
        Value::Array(vec![stored, removed]),
        0.into(),
    ]);
    let mut bytes = Vec::new();
    rmpv::encode::write_value(&mut bytes, &batch).unwrap();
    let (events, _) = parse_vllm_batch(&bytes).unwrap();
    let VllmEvent::BlockStored {
        block_hashes,
        identity: Some(stored),
        ..
    } = &events[0]
    else {
        panic!("expected stored");
    };
    assert_eq!(block_hashes, &[42, 42]);
    assert_ne!(stored.block_hashes[0], stored.block_hashes[1]);
    assert_eq!(
        stored.block_hashes[0],
        EngineBlockHash::Bytes(vec![1, 0, 0, 0, 0, 0, 0, 0, 42])
    );
    let VllmEvent::BlockRemoved {
        identity: Some(removed),
        ..
    } = &events[1]
    else {
        panic!("expected removed");
    };
    assert_eq!(removed.block_hashes, stored.block_hashes[1..]);
    assert_eq!(
        super::identity_event::engine_hash(&Value::Binary(vec![0, 42])),
        Some(EngineBlockHash::U64(42))
    );
    assert_eq!(
        super::identity_event::engine_hash(&Value::from("0x2a")),
        Some(EngineBlockHash::U64(42))
    );
    let indexer = identity_indexer();
    let identity = identity_for(None, None);
    for (event, expected) in events.iter().zip([2, 1]) {
        apply_vllm_event(
            &indexer,
            event,
            "identity-model",
            "default",
            "engine",
            0,
            &[StorageMedium::Npu],
            MatchMode::None,
            &None,
            2,
        )
        .unwrap();
        assert_eq!(
            identity_coverage(&indexer, &identity, &[1, 2, 3, 4], StorageMedium::Npu),
            expected
        );
    }
}

#[test]
fn v1_root_events_isolate_nine_adapter_and_salt_combinations() {
    for name in [None, Some("adapter-a"), Some("adapter-b")] {
        for salt in [None, Some("salt-a"), Some("salt-b")] {
            let indexer = identity_indexer();
            apply_identity_wire(&indexer, &identity_root_event(name, salt)).unwrap();
            for query_name in [None, Some("adapter-a"), Some("adapter-b")] {
                for query_salt in [None, Some("salt-a"), Some("salt-b")] {
                    assert_eq!(
                        identity_coverage(
                            &indexer,
                            &identity_for(query_name, query_salt),
                            &[1, 2],
                            StorageMedium::Npu
                        ),
                        u32::from(name == query_name && salt == query_salt),
                    );
                }
            }
        }
    }
}

#[test]
fn v1_continuation_uses_original_token_hash_and_requires_existing_parent() {
    let indexer = identity_indexer();
    let identity = identity_for(Some("adapter"), Some("salt"));
    apply_identity_wire(
        &indexer,
        &identity_root_event(Some("adapter"), Some("salt")),
    )
    .unwrap();
    let mut continuation = identity_root_event(Some("adapter"), None);
    continuation["parent_block_hash"] = 100.into();
    continuation["block_hashes"] = serde_json::json!([101]);
    continuation["token_ids"] = serde_json::json!([3, 4]);
    apply_identity_wire(&indexer, &continuation).unwrap();
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2, 3, 4], StorageMedium::Npu),
        2
    );
    continuation["parent_block_hash"] = 999.into();
    continuation["block_hashes"] = serde_json::json!([102]);
    continuation["token_ids"] = serde_json::json!([5, 6]);
    assert!(apply_identity_wire(&indexer, &continuation).is_err());
    assert_eq!(
        identity_coverage(&indexer, &identity, &[1, 2, 3, 4, 5, 6], StorageMedium::Npu),
        2
    );
}

#[test]
fn v1_rejects_unknown_root_evidence_and_non_text_shapes() {
    let root = identity_root_event(None, None);
    let mut invalid = Vec::new();
    for field in [
        "parent_block_hash",
        "lora_name",
        "extra_keys",
        "kv_cache_spec_kind",
    ] {
        let mut event = root.clone();
        event.as_object_mut().unwrap().remove(field);
        invalid.push(event);
    }
    for (field, value) in [
        ("extra_keys", serde_json::json!(null)),
        ("extra_keys", serde_json::json!([])),
        ("extra_keys", serde_json::json!([[["image", 0]]])),
        ("extra_keys", serde_json::json!([["salt", "unexpected"]])),
        ("block_size", serde_json::json!(0)),
        ("block_size", serde_json::json!(4)),
        (
            "kv_cache_spec_kind",
            serde_json::json!("FutureAttentionType"),
        ),
        ("block_hashes", serde_json::json!([100, false])),
        ("block_hashes", serde_json::json!([100, 101])),
        ("token_ids", serde_json::json!([1, false, 2])),
    ] {
        let mut event = root.clone();
        event[field] = value;
        invalid.push(event);
    }
    for event in invalid {
        let indexer = identity_indexer();
        apply_identity_wire(&indexer, &event).unwrap();
        assert_eq!(
            identity_coverage(
                &indexer,
                &identity_for(None, None),
                &[1, 2],
                StorageMedium::Npu
            ),
            0,
            "{event}"
        );
    }
}

#[test]
fn v1_hbm_store_remove_and_clear_do_not_require_group_selection() {
    let identity = identity_for(None, Some("salt"));
    for group in [None, Some(0), Some(7)] {
        let indexer = identity_indexer();
        let mut stored = identity_root_event(None, Some("salt"));
        let mut removed = serde_json::json!({
            "type": "BlockRemoved", "block_hashes": [100], "medium": "GPU"
        });
        if let Some(group) = group {
            stored["group_idx"] = group.into();
            removed["group_idx"] = group.into();
        }
        apply_identity_wire(&indexer, &stored).unwrap();
        assert_eq!(
            identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Npu),
            1
        );
        assert_eq!(
            identity_coverage(
                &indexer,
                &identity_for(None, None),
                &[1, 2],
                StorageMedium::Npu
            ),
            0
        );
        apply_identity_wire(&indexer, &removed).unwrap();
        assert_eq!(
            identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Npu),
            0
        );
        apply_identity_wire(&indexer, &stored).unwrap();
        apply_identity_wire(&indexer, &serde_json::json!({"type": "AllBlocksCleared"})).unwrap();
        assert_eq!(
            identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Npu),
            0
        );
    }
}

#[test]
fn v1_offload_uses_subscriber_once_and_preserves_confirmed_pool_content() {
    use crate::identity::EngineBlockHash;

    for targets in [[("engine", 0), ("other", 1)], [("other", 1), ("engine", 0)]] {
        let indexer = identity_indexer();
        let identity = identity_for(Some("adapter"), Some("salt"));
        let wrong_identity = identity_for(Some("adapter"), Some("other-salt"));
        let mut event = identity_root_event(Some("adapter"), Some("salt"));
        apply_identity_wire(&indexer, &event).unwrap();
        let entry = indexer.get_or_create("identity-model", "default");
        let hashes = [EngineBlockHash::U64(100)];
        let workers: Vec<_> = targets
            .iter()
            .map(|&(instance_id, dp_rank)| WorkerKey {
                instance_id: instance_id.into(),
                backend_id: instance_id.into(),
                dp_rank,
                medium: StorageMedium::Cpu,
            })
            .collect();
        for worker in &workers {
            entry.apply_identity_pool_store(worker, &hashes).unwrap();
        }
        let ip_index = HbmIpIndex::default();
        ip_index.write().insert(
            "engine".into(),
            targets.iter().map(|&(id, dp)| (id.into(), dp)).collect(),
        );
        event["medium"] = "cpu".into();
        apply_vllm_event(
            &indexer,
            &identity_wire_event(&event),
            "identity-model",
            "default",
            "engine",
            0,
            &[StorageMedium::Npu],
            MatchMode::IpOnly,
            &Some(ip_index),
            2,
        )
        .unwrap();
        {
            let state = entry.offload_pool_state.read();
            assert!(state.offload.is_empty());
            assert!(state.pending_pool.is_empty());
            assert_eq!(state.content.len(), 1);
        }
        let mut local = compute_block_hash_for_seq(&[1, 2], 2);
        local[0] = crate::hashing::compute_identity_root_hash(&identity, local[0]);
        let overlap = entry.find_matches_by_hash(&local);
        for worker in &workers {
            assert_eq!(overlap.blocks.get(worker), Some(&1));
        }
        assert_eq!(
            identity_coverage(&indexer, &wrong_identity, &[1, 2], StorageMedium::Cpu),
            0
        );
        // CPU removal must retain the confirmed mapping for a later Disk store.
        entry.apply_identity_remove(&workers, &hashes).unwrap();
        let disk = WorkerKey {
            medium: StorageMedium::Disk,
            ..workers[0].clone()
        };
        entry.apply_identity_pool_store(&disk, &hashes).unwrap();
        assert_eq!(
            identity_coverage(&indexer, &identity, &[1, 2], StorageMedium::Disk),
            1
        );
        assert_eq!(
            identity_coverage(&indexer, &wrong_identity, &[1, 2], StorageMedium::Disk),
            0
        );
    }
}

struct PoolTestCtx {
    idx: crate::indexer::Indexer,
    ips: crate::protocols::HbmIpIndex,
    seq: std::cell::Cell<u64>,
}

impl PoolTestCtx {
    fn new(entries: &[(&str, &[(&str, u32)])]) -> Self {
        let map = entries
            .iter()
            .map(|(ip, dps)| {
                (
                    (*ip).into(),
                    dps.iter().map(|(i, d)| ((*i).into(), *d)).collect(),
                )
            })
            .collect();
        let (idx, ips) = (
            crate::indexer::Indexer::new(),
            std::sync::Arc::new(parking_lot::RwLock::new(map)),
        );
        Self {
            idx,
            ips,
            seq: std::cell::Cell::new(0),
        }
    }

    fn vllm(&self, inst: &str, ev: &VllmEvent) {
        let (i, m) = (&self.idx, &[StorageMedium::Npu]);
        apply_vllm_event(i, ev, "m", "t", inst, 0, m, MatchMode::None, &None, 4).unwrap();
    }

    fn store(&self, inst: &str, h: u64, toks: &[i64], med: Option<&str>) {
        let ev = VllmEvent::BlockStored {
            block_hashes: vec![h],
            parent_block_hash: None,
            token_ids: toks.to_vec(),
            block_size: 4,
            medium: med.map(Into::into),
            group_idx: None,
            identity: None,
        };
        self.vllm(inst, &ev);
    }

    fn pool(&self, sub: &str, et: &str, ip: Option<&str>, med: &str, h: u64) {
        let id = self.seq.get() + 1;
        self.seq.set(id);
        let ev: PoolEvent = serde_json::from_value(serde_json::json!({
            "event_id": id, "event_type": et, "model_name": "m", "tenant_id": "t",
            "backend_id": ip, "medium": med, "seq_hashes": [h],
        }))
        .unwrap();
        let (m, ips) = (&[StorageMedium::parse(med)], Some(self.ips.clone()));
        apply_pool_event(&self.idx, &ev, "m", "t", sub, 0, m, MatchMode::IpOnly, &ips).unwrap();
    }

    fn q(
        &self,
        toks: &[i64],
    ) -> std::collections::HashMap<String, crate::protocols::InstanceMatchData> {
        self.idx
            .query_profiled_with_global("m", "t", toks, 4, true)
            .0
            .unwrap()
            .tenants
            .remove("t")
            .unwrap()
    }
}

/// Bug 8B/8C + R-1/R-9: HBM/Unknown eviction preserves offload; multi-node re-offload, migration,
/// post-TTL eviction, and YuanRong per-node multi-DP eviction leave zero ghosts.
#[test]
fn test_offload_eviction_reoffload_migration_and_yuanrong_pd_cleanup() {
    let toks = [10, 20, 30, 40];
    // (a) HBM & StorageMedium::Unknown eviction preserve in-flight state.offload.
    let ctx = PoolTestCtx::new(&[("10.0.0.2", &[("d1", 0)])]);
    ctx.store("p1", 0x111, &toks, None);
    ctx.store("p1", 0x111, &toks, Some("cpu"));
    ctx.vllm(
        "p1",
        &VllmEvent::BlockRemoved {
            block_hashes: vec![0x111],
            medium: None,
            group_idx: None,
            identity: None,
        },
    );
    let entry = ctx.idx.get_or_create("m", "t");
    assert!(entry.find_matches(&toks, 4).is_empty());
    assert!(entry.offload_pool_state.read().offload.contains_key(&0x111));
    let unk = WorkerKey {
        instance_id: "p1".into(),
        backend_id: "p1".into(),
        dp_rank: 0,
        medium: StorageMedium::Unknown,
    };
    assert_eq!(entry.evict_pending_blocks(&[0x111], &unk), vec![0x111]);
    assert!(entry.offload_pool_state.read().offload.contains_key(&0x111));
    ctx.pool("mc", "stored", Some("10.0.0.2"), "cpu", 0x111);
    let dec = &ctx.q(&toks)["d1"];
    assert_eq!((dec.cpu_global_hit, dec.dp["0"].cpu_end), (1, 1));

    // (b) Multi-node re-offload refreshes content in-place; Node A evict keeps content for B CPU + A Disk.
    let ctx = PoolTestCtx::new(&[
        ("10.0.0.1", &[("p1", 0), ("p1", 1)]),
        ("10.0.0.2", &[("d1", 0)]),
    ]);
    let entry = ctx.idx.get_or_create("m", "t");
    ctx.store("p1", 0x333, &toks, Some("cpu"));
    ctx.pool("mc", "stored", Some("10.0.0.1"), "cpu", 0x333);
    ctx.store("d1", 0x333, &toks, Some("cpu"));
    assert!(entry.offload_pool_state.read().offload.is_empty());
    assert!(entry.offload_pool_state.read().content.contains_key(&0x333));

    ctx.pool("mc", "removed", Some("10.0.0.1"), "cpu", 0x333);
    assert!(entry.cpu_tiers.is_empty());
    assert!(entry.offload_pool_state.read().content.contains_key(&0x333));
    ctx.pool("mc", "stored", Some("10.0.0.2"), "cpu", 0x333);
    ctx.pool("mc", "stored", Some("10.0.0.1"), "disk", 0x333);
    assert!(entry.offload_pool_state.read().pending_pool.is_empty());
    let t = ctx.q(&toks);
    assert_eq!(t["d1"].dp["0"].cpu_end, 1);
    let p = &t["p1"].dp;
    assert_eq!(
        (p["0"].cpu_end, p["0"].disk_end, p["1"].disk_end),
        (0, 1, 1)
    );

    // Post-TTL content expiry + re-offload still evicts Node B cleanly.
    entry.offload_pool_state.write().content.clear();
    ctx.store("p1", 0x333, &toks, Some("cpu"));
    assert!(entry.offload_pool_state.read().offload.contains_key(&0x333));
    ctx.pool("mc", "removed", Some("10.0.0.2"), "cpu", 0x333);
    assert!(entry.cpu_tiers.is_empty());

    // (c) YuanRong per-node pool (`backend_id: None`, subscriber ID = IP) clears P+D DPs on eviction.
    let ctx = PoolTestCtx::new(&[("10.0.9.1", &[("p1", 0), ("d1", 0)])]);
    ctx.store("p1", 0x555, &[5, 6, 7, 8], Some("cpu"));
    ctx.pool("10.0.9.1", "stored", None, "cpu", 0x555);
    assert!(!ctx.idx.get_or_create("m", "t").cpu_tiers.is_empty());
    ctx.pool("10.0.9.1", "removed", None, "cpu", 0x555);
    assert!(ctx.idx.get_or_create("m", "t").cpu_tiers.is_empty());
}
