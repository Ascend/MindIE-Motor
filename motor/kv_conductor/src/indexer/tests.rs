// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

use super::*;

#[test]
fn test_indexer_get_or_create_and_query() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-a", "tenant-1");

    // Compute the actual hash for the test token sequence
    let tokens: Vec<i64> = vec![10, 20, 30, 40];
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert!(!hashes.is_empty());
    let tokens_hash = hashes[0];

    // Insert a worker with NPU blocks using the real hash
    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };

    let store = KvCacheEventData::Stored(KvCacheStoreData {
        parent_hash: None,
        start_position: None,
        blocks: vec![KvCacheStoredBlockData {
            block_hash: 100,
            tokens_hash: tokens_hash.0,
        }],
    });
    entry.apply_event(&wk_npu, &store).unwrap();

    // Query with the same tokens
    let resp = indexer.query("model-a", "tenant-1", &tokens, 4).unwrap();
    let tenant = &resp.tenants["tenant-1"];
    let imd = &tenant["inst-1"];
    let dp0 = &imd.dp["0"];
    assert!(dp0.npu_blocks > 0, "should have NPU match");
    assert_eq!(dp0.cpu_blocks, 0);
    assert_eq!(dp0.disk_blocks, 0);
    assert_eq!(
        dp0.matched_tokens,
        (dp0.npu_blocks + dp0.cpu_blocks + dp0.disk_blocks) * 4
    );
    assert_eq!(imd.longest_matched, dp0.matched_tokens);
}

#[test]
fn test_per_tier_aggregation() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-b", "t1");

    // Two different token sequences → different block hashes
    let tokens_a: Vec<i64> = vec![10, 20, 30, 40];
    let tokens_b: Vec<i64> = vec![50, 60, 70, 80];
    let hash_a = compute_block_hash_for_seq(&tokens_a, 4)[0];
    let hash_b = compute_block_hash_for_seq(&tokens_b, 4)[0];

    // Worker 1: NPU blocks
    let wk1 = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk1,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hash_a.0,
                }],
            }),
        )
        .unwrap();

    // Worker 2: CPU blocks (different instance, different tokens)
    let wk2 = WorkerKey {
        instance_id: "inst-2".into(),
        backend_id: "mooncake-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk2,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hash_b.0,
                }],
            }),
        )
        .unwrap();

    // Query with tokens_a — should match inst-1 (NPU) only
    let resp = indexer.query("model-b", "t1", &tokens_a, 4).unwrap();
    let tenant = &resp.tenants["t1"];

    let imd1 = &tenant["inst-1"];
    let dp0 = &imd1.dp["0"];
    assert!(
        dp0.npu_blocks > 0,
        "inst-1 should have NPU match for tokens_a"
    );
    assert_eq!(dp0.cpu_blocks, 0, "inst-1 should have no CPU match");

    // Query with tokens_b — should match inst-2 (CPU) only
    let resp = indexer.query("model-b", "t1", &tokens_b, 4).unwrap();
    let tenant = &resp.tenants["t1"];

    let imd2 = &tenant["inst-2"];
    let dp2 = &imd2.dp["0"];
    assert_eq!(dp2.npu_blocks, 0, "inst-2 should have no NPU match");
    assert!(
        dp2.cpu_blocks > 0,
        "inst-2 should have CPU match for tokens_b"
    );
}

#[test]
fn test_cpu_continuation_from_hbm_breakpoint() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-c", "t1");

    let tokens: Vec<i64> = (0..12).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 3);

    // HBM holds first two blocks.
    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 100,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[1].0,
                    },
                ],
            }),
        )
        .unwrap();

    // CPU holds the tail continuing from HBM's last seq_hash=200.
    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(200),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 300,
                    tokens_hash: hashes[2].0,
                }],
            }),
        )
        .unwrap();

    let overlap = entry.find_matches(&tokens, 4);
    assert_eq!(
        overlap.blocks.get(&wk_npu).copied().unwrap_or(0),
        2,
        "HBM should match first 2 blocks"
    );
    assert_eq!(
        overlap.blocks.get(&wk_cpu).copied().unwrap_or(0),
        1,
        "CPU should continue 1 block from HBM breakpoint"
    );

    // Exclusive: npu=2, cpu=1; default weights 1/1/0 → matched = 3 blocks.
    let resp = indexer.query("model-c", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 2);
    assert_eq!(dp0.cpu_blocks, 1);
    assert_eq!(dp0.disk_blocks, 0);
    assert_eq!(dp0.matched_tokens, 3 * 4);
    assert_eq!(resp.tenants["t1"]["inst-1"].longest_matched, 12);
}

#[test]
fn test_hbm_cpu_continuation_requires_same_instance_and_dp() {
    // IpOnly fans the same CPU tail onto every DP on the node. Resuming from
    // another DP's HBM breakpoint would start at that DP's npu_end, so
    // exclusive cpu_blocks = cpu_end - 0 would swallow the foreign NPU prefix.
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-cross-dp", "t1");

    let tokens: Vec<i64> = (0..12).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 3);

    let wk_npu = WorkerKey {
        instance_id: "inst-a".into(),
        backend_id: "inst-a".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 100,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[1].0,
                    },
                ],
            }),
        )
        .unwrap();

    let cpu_tail = KvCacheEventData::Stored(KvCacheStoreData {
        parent_hash: Some(200),
        start_position: None,
        blocks: vec![KvCacheStoredBlockData {
            block_hash: 300,
            tokens_hash: hashes[2].0,
        }],
    });
    for (instance_id, dp_rank) in [("inst-a", 0), ("inst-a", 1), ("inst-b", 0)] {
        let wk_cpu = WorkerKey {
            instance_id: instance_id.into(),
            backend_id: "pool-cpu".into(),
            dp_rank,
            medium: StorageMedium::Cpu,
        };
        entry.apply_event(&wk_cpu, &cpu_tail).unwrap();
    }

    let resp = indexer.query("model-cross-dp", "t1", &tokens, 4).unwrap();
    let tenant = &resp.tenants["t1"];
    let dp0 = &tenant["inst-a"].dp["0"];
    assert_eq!(dp0.npu_blocks, 2);
    assert_eq!(dp0.cpu_blocks, 1);
    assert_eq!(dp0.matched_tokens, 3 * 4);

    let other_dp_cpu = tenant["inst-a"]
        .dp
        .get("1")
        .map(|d| d.cpu_blocks)
        .unwrap_or(0);
    assert_eq!(
        other_dp_cpu, 0,
        "DP1 must not resume from DP0 HBM into exclusive cpu_blocks"
    );

    let other_inst_cpu = tenant
        .get("inst-b")
        .and_then(|imd| imd.dp.get("0"))
        .map(|d| d.cpu_blocks)
        .unwrap_or(0);
    assert_eq!(
        other_inst_cpu, 0,
        "another instance must not resume from inst-a HBM"
    );
}

#[test]
fn test_cpu_replica_reported_when_hbm_hits_same_dp() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-d", "t1");

    let tokens: Vec<i64> = vec![1, 2, 3, 4];
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 1);

    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    // Same DP also has a full CPU root chain for the same prefix.
    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-d", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 1);
    // Same-prefix CPU replica is exclusive-attributed to NPU.
    assert_eq!(dp0.cpu_blocks, 0);
    assert_eq!(dp0.npu_end, 1);
    assert_eq!(dp0.cpu_end, 1);
    assert_eq!(dp0.matched_tokens, 4);
}

#[test]
fn test_cpu_root_used_when_no_hbm_on_dp() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-e", "t1");

    let tokens: Vec<i64> = vec![9, 8, 7, 6];
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let wk_cpu = WorkerKey {
        instance_id: "inst-cpu-only".into(),
        backend_id: "pool-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 300,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-e", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-cpu-only"].dp["0"];
    assert_eq!(dp0.npu_blocks, 0);
    assert_eq!(dp0.cpu_blocks, 1);
    assert_eq!(dp0.matched_tokens, 4);
}

#[test]
fn test_disk_continuation_from_cpu_breakpoint() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-f", "t1");

    let tokens: Vec<i64> = (0..12).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 3);

    // HBM: first block
    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    // CPU: second block, continuing from HBM seq=100
    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-cpu".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(100),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hashes[1].0,
                }],
            }),
        )
        .unwrap();

    // Disk: third block, continuing from CPU seq=200
    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(200),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 300,
                    tokens_hash: hashes[2].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-f", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 1);
    assert_eq!(dp0.cpu_blocks, 1);
    assert_eq!(dp0.disk_blocks, 1);
    // Unweighted coverage = exclusive sum × block_size.
    assert_eq!(dp0.matched_tokens, 3 * 4);
}

#[test]
fn test_overlapping_npu_cpu_disk_replicas_do_not_inflate_matched_tokens() {
    // Same prefix on NPU + CPU + Disk: exclusive attribution keeps only NPU.
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-overlap", "t1");

    let tokens: Vec<i64> = (0..8).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 2);

    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 100,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[1].0,
                    },
                ],
            }),
        )
        .unwrap();

    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-cpu".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 100,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[1].0,
                    },
                ],
            }),
        )
        .unwrap();

    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 100,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[1].0,
                    },
                ],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-overlap", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 2);
    assert_eq!(dp0.cpu_blocks, 0);
    assert_eq!(dp0.disk_blocks, 0);
    assert_eq!(dp0.matched_tokens, 2 * 4);
    assert!(
        dp0.matched_tokens <= tokens.len() as u32,
        "matched_tokens {} exceeds input {}",
        dp0.matched_tokens,
        tokens.len()
    );
}

#[test]
fn test_shorter_hbm_breakpoint_does_not_overcount_cpu_overlap() {
    // Two NPU workers on the same DP with different depths; CPU holds the
    // tail after the shorter breakpoint. Coverage must stay at the true
    // prefix end (2), not npu_max + cpu_segment.
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-short-break", "t1");

    let tokens: Vec<i64> = (0..8).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 2);

    let wk_npu_short = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "npu-short".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu_short,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let wk_npu_long = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "npu-long".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu_long,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 100,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[1].0,
                    },
                ],
            }),
        )
        .unwrap();

    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-cpu".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(100),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hashes[1].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer
        .query("model-short-break", "t1", &tokens, 4)
        .unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 2);
    // CPU continuation ends at the same absolute position as the longer NPU
    // hit, so exclusive cpu_blocks is 0.
    assert_eq!(dp0.cpu_blocks, 0);
    assert_eq!(dp0.matched_tokens, 2 * 4);
}

#[test]
fn test_disk_continuation_from_hbm_when_cpu_miss() {
    // vLLM lookup: after NPU hit, Disk can hit even if CPU miss (then promote).
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-h", "t1");

    let tokens: Vec<i64> = (0..8).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 2);

    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    // Disk tail continues from HBM; CPU has nothing.
    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(100),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 300,
                    tokens_hash: hashes[1].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-h", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 1);
    assert_eq!(dp0.cpu_blocks, 0);
    assert_eq!(dp0.disk_blocks, 1);
    // Unweighted coverage includes exclusive disk extension.
    assert_eq!(dp0.matched_tokens, 2 * 4);
}

#[test]
fn test_disk_replica_reported_when_cpu_hits_same_dp() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-g", "t1");

    let tokens: Vec<i64> = vec![1, 2, 3, 4];
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-cpu".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    // Same DP also has a Disk root chain — reported as a real segment.
    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-g", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.cpu_blocks, 1);
    // Same-prefix Disk replica is exclusive-attributed to CPU.
    assert_eq!(dp0.disk_blocks, 0);
    assert_eq!(dp0.matched_tokens, 4);
}

#[test]
fn test_disk_replica_reported_when_hbm_hits_same_dp() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-i", "t1");

    let tokens: Vec<i64> = vec![1, 2, 3, 4];
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-i", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 1);
    // Same-prefix Disk replica is exclusive-attributed to NPU.
    assert_eq!(dp0.disk_blocks, 0);
    assert_eq!(dp0.matched_tokens, 4);
}

/// Longer Disk root replica: exclusive disk_blocks captures the extension
/// beyond NPU; unweighted matched_tokens covers the full prefix.
#[test]
fn test_lower_tier_longer_replica_extends_coverage() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-long-replica", "t1");

    let tokens: Vec<i64> = (0..12).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 3);

    // NPU: only the first block.
    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    // Disk: full 3-block root chain.
    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![
                    KvCacheStoredBlockData {
                        block_hash: 200,
                        tokens_hash: hashes[0].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 201,
                        tokens_hash: hashes[1].0,
                    },
                    KvCacheStoredBlockData {
                        block_hash: 202,
                        tokens_hash: hashes[2].0,
                    },
                ],
            }),
        )
        .unwrap();

    let resp = indexer
        .query("model-long-replica", "t1", &tokens, 4)
        .unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 1);
    assert_eq!(
        dp0.disk_blocks, 2,
        "exclusive Disk blocks are the extension beyond NPU"
    );
    assert_eq!(
        dp0.matched_tokens,
        3 * 4,
        "unweighted coverage extends to the longer replica"
    );
}

#[test]
fn test_no_indexer_error() {
    let indexer = Indexer::new();
    let err = indexer.query("no-such-model", "default", &[1, 2, 3, 4], 4);
    assert!(err.is_err());
    assert!(matches!(
        err.unwrap_err(),
        KvConductorError::NoIndexer { .. }
    ));
}

#[test]
fn test_hbm_cleared_removes_empty_worker_lookup() {
    let entry = IndexerEntry::new();
    let worker = WorkerKey {
        instance_id: "cleared-worker".into(),
        backend_id: "cleared-worker".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &worker,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 1,
                    tokens_hash: 11,
                }],
            }),
        )
        .unwrap();
    assert!(entry.lookups.read().contains_key(&worker));

    entry
        .apply_event(&worker, &KvCacheEventData::Cleared)
        .unwrap();

    assert!(!entry.lookups.read().contains_key(&worker));
}

#[test]
fn test_maintenance_expires_offload_and_removes_empty_entry() {
    let indexer = Indexer::with_config(CacheMaintenanceConfig {
        offload_ttl: std::time::Duration::ZERO,
        ..CacheMaintenanceConfig::default()
    });
    let entry = indexer.get_or_create("stale-model", "stale-tenant");
    entry.ingest_offload_blocks(&[(1, 11, None)]);
    assert_eq!(entry.pending_count(), 1);

    let protected = FxHashSet::default();
    indexer.maintenance(&protected);

    assert!(indexer.get("stale-model", "stale-tenant").is_none());
}

#[test]
fn test_maintenance_keeps_registered_empty_entry() {
    let indexer = Indexer::new();
    indexer.get_or_create("active-model", "active-tenant");
    let mut protected = FxHashSet::default();
    protected.insert(IndexerKey {
        model_name: "active-model".into(),
        tenant_id: "active-tenant".into(),
    });

    indexer.maintenance(&protected);

    assert!(indexer.get("active-model", "active-tenant").is_some());
}

#[test]
fn test_exclusive_sum_is_unweighted_matched_tokens() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-coverage", "t1");

    let tokens: Vec<i64> = (0..12).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 3);

    let wk_npu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "inst-1".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    entry
        .apply_event(
            &wk_npu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let wk_cpu = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-cpu".into(),
        dp_rank: 0,
        medium: StorageMedium::Cpu,
    };
    entry
        .apply_event(
            &wk_cpu,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(100),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 200,
                    tokens_hash: hashes[1].0,
                }],
            }),
        )
        .unwrap();

    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: Some(200),
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 300,
                    tokens_hash: hashes[2].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-coverage", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 1);
    assert_eq!(dp0.cpu_blocks, 1);
    assert_eq!(dp0.disk_blocks, 1);
    assert_eq!(
        dp0.matched_tokens,
        (dp0.npu_blocks + dp0.cpu_blocks + dp0.disk_blocks) * 4
    );
}

#[test]
fn test_disk_only_coverage_matched_tokens() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-disk-only", "t1");

    let tokens: Vec<i64> = vec![1, 2, 3, 4];
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let wk_disk = WorkerKey {
        instance_id: "inst-1".into(),
        backend_id: "pool-disk".into(),
        dp_rank: 0,
        medium: StorageMedium::Disk,
    };
    entry
        .apply_event(
            &wk_disk,
            &KvCacheEventData::Stored(KvCacheStoreData {
                parent_hash: None,
                start_position: None,
                blocks: vec![KvCacheStoredBlockData {
                    block_hash: 100,
                    tokens_hash: hashes[0].0,
                }],
            }),
        )
        .unwrap();

    let resp = indexer.query("model-disk-only", "t1", &tokens, 4).unwrap();
    let dp0 = &resp.tenants["t1"]["inst-1"].dp["0"];
    assert_eq!(dp0.npu_blocks, 0);
    assert_eq!(dp0.cpu_blocks, 0);
    assert_eq!(dp0.disk_blocks, 1);
    assert_eq!(dp0.matched_tokens, 4);
}

fn global_test_worker(instance: &str, medium: StorageMedium) -> WorkerKey {
    WorkerKey {
        instance_id: instance.into(),
        backend_id: instance.into(),
        dp_rank: 0,
        medium,
    }
}

fn stored_range(
    start: usize,
    count: usize,
    hashes: &[LocalBlockHash],
    parent: Option<u64>,
) -> KvCacheStoreData {
    KvCacheStoreData {
        parent_hash: parent,
        start_position: None,
        blocks: (0..count)
            .map(|i| {
                let block = start + i;
                KvCacheStoredBlockData {
                    block_hash: 100 + block as u64,
                    tokens_hash: hashes[block].0,
                }
            })
            .collect(),
    }
}

#[test]
fn test_global_cpu_hit_stitches_nodes_without_borrowing_breakpoints() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-cpu", "t1");
    let tokens: Vec<i64> = (0..44).collect(); // 11 blocks of 4 tokens
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 11);

    let a_cpu = global_test_worker("node-a", StorageMedium::Cpu);
    let b_cpu = global_test_worker("node-b", StorageMedium::Cpu);
    let b_npu = global_test_worker("node-b", StorageMedium::Npu);

    // Node A owns the root chain 0..5; node B owns 6..10 continuing from A's
    // last block. B's HBM only covers 0..2, so its local CPU walk cannot
    // resume at block 3 — but the pool-global walk can.
    entry
        .apply_event(
            &a_cpu,
            &KvCacheEventData::Stored(stored_range(0, 6, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &b_cpu,
            &KvCacheEventData::Stored(stored_range(6, 5, &hashes, Some(105))),
        )
        .unwrap();
    entry
        .apply_event(
            &b_npu,
            &KvCacheEventData::Stored(stored_range(0, 3, &hashes, None)),
        )
        .unwrap();

    let resp = indexer.query("model-global-cpu", "t1", &tokens, 4).unwrap();
    let tenant = &resp.tenants["t1"];

    let a = &tenant["node-a"];
    assert_eq!(a.cpu_global_hit, 11, "instance root covers the full chain");
    let a_dp = &a.dp["0"];
    assert_eq!(a_dp.cpu_blocks, 6, "A only owns the first six blocks");
    assert_eq!(a_dp.cpu_global_hit, 11);

    let b = &tenant["node-b"];
    assert_eq!(b.cpu_global_hit, 11);
    let b_dp = &b.dp["0"];
    assert_eq!(b_dp.npu_end, 3);
    assert_eq!(b_dp.cpu_end, 0, "B owns no root-adjacent local CPU chain");
    assert_eq!(
        b_dp.cpu_blocks, 5,
        "B owns blocks 6..10 locally in global chain"
    );
    assert_eq!(b_dp.cpu_global_hit, 8, "11 global blocks minus 3 NPU");
}

#[test]
fn test_global_disk_hit_continues_after_global_cpu() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-disk", "t1");
    let tokens: Vec<i64> = (0..40).collect(); // 10 blocks of 4 tokens
    let hashes = compute_block_hash_for_seq(&tokens, 4);
    assert_eq!(hashes.len(), 10);

    let a_cpu = global_test_worker("node-a", StorageMedium::Cpu);
    let b_disk = global_test_worker("node-b", StorageMedium::Disk);
    let b_npu = global_test_worker("node-b", StorageMedium::Npu);

    // CPU 0..5 on A, Disk 6..9 on B. B's HBM covers 0..2.
    entry
        .apply_event(
            &a_cpu,
            &KvCacheEventData::Stored(stored_range(0, 6, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &b_disk,
            &KvCacheEventData::Stored(stored_range(6, 4, &hashes, Some(105))),
        )
        .unwrap();
    entry
        .apply_event(
            &b_npu,
            &KvCacheEventData::Stored(stored_range(0, 3, &hashes, None)),
        )
        .unwrap();

    let resp = indexer
        .query("model-global-disk", "t1", &tokens, 4)
        .unwrap();
    let tenant = &resp.tenants["t1"];

    let a = &tenant["node-a"];
    assert_eq!(a.cpu_global_hit, 6);
    assert_eq!(a.disk_global_hit, 4);
    let a_dp = &a.dp["0"];
    assert_eq!(a_dp.cpu_blocks, 6);
    assert_eq!(a_dp.cpu_global_hit, 6);
    assert_eq!(a_dp.disk_global_hit, 4);

    let b = &tenant["node-b"];
    assert_eq!(b.cpu_global_hit, 6);
    assert_eq!(b.disk_global_hit, 4);
    let b_dp = &b.dp["0"];
    assert_eq!(b_dp.npu_end, 3);
    assert_eq!(b_dp.cpu_blocks, 0);
    assert_eq!(b_dp.disk_end, 0, "B has no local CPU/Disk root chain");
    assert_eq!(
        b_dp.disk_blocks, 4,
        "B owns Disk blocks 6..9 in global chain"
    );
    assert_eq!(b_dp.cpu_global_hit, 3, "6 global CPU blocks minus 3 NPU");
    assert_eq!(b_dp.disk_global_hit, 4);
}

struct GlobalScene {
    idx: Indexer,
    toks: Vec<i64>,
    hashes: Vec<LocalBlockHash>,
}

impl GlobalScene {
    fn new(blocks: usize) -> Self {
        let toks: Vec<i64> = (0..(blocks * 4) as i64).collect();
        let hashes = compute_block_hash_for_seq(&toks, 4);
        Self {
            idx: Indexer::new(),
            toks,
            hashes,
        }
    }

    fn put(&self, node: &str, dp: u32, med: StorageMedium, start: usize, len: usize) {
        let wk = WorkerKey {
            instance_id: node.into(),
            backend_id: format!("{node}-{dp}"),
            dp_rank: dp,
            medium: med,
        };
        let parent = (start > 0).then(|| 100 + start as u64 - 1);
        let ev = KvCacheEventData::Stored(stored_range(start, len, &self.hashes, parent));
        self.idx
            .get_or_create("m", "t1")
            .apply_event(&wk, &ev)
            .unwrap();
    }

    fn q(&self, global: bool) -> HashMap<String, InstanceMatchData> {
        let r = self
            .idx
            .query_profiled_with_global("m", "t1", &self.toks, 4, global)
            .0;
        r.unwrap().tenants.remove("t1").unwrap()
    }
}

/// Snapshot: [npu, cpu, disk, cpu_end, disk_end, cpu_g, disk_g, matched_tokens].
fn dp_snap(d: &crate::protocols::DpBlocks) -> [u32; 8] {
    [
        d.npu_blocks,
        d.cpu_blocks,
        d.disk_blocks,
        d.cpu_end,
        d.disk_end,
        d.cpu_global_hit,
        d.disk_global_hit,
        d.matched_tokens,
    ]
}

#[test]
fn test_global_scattered_local_cpu_blocks_counts_non_contiguous_owners_and_stops_at_gap() {
    use StorageMedium::{Cpu, Npu};
    let s = GlobalScene::new(10);
    // Alternating B/A for 0..8, gap at 8, unreachable block 9 on A.
    for i in 0..8 {
        s.put(if i % 2 == 0 { "b" } else { "a" }, 0, Cpu, i, 1);
    }
    s.put("a", 0, Cpu, 9, 1);

    // Case 1 (global=true, no HBM): A counts 1,3,5,7 (not 9 past gap); B counts 0,2,4,6.
    let t = s.q(true);
    assert_eq!(dp_snap(&t["a"].dp["0"]), [0, 4, 0, 0, 0, 8, 0, 16]);
    assert_eq!(dp_snap(&t["b"].dp["0"]), [0, 4, 0, 1, 0, 8, 0, 16]);

    // Case 2 (global=false): falls back to strict local contiguous counting.
    let off = s.q(false);
    assert!(!off.contains_key("a"));
    assert_eq!(dp_snap(&off["b"].dp["0"]), [0, 1, 0, 1, 0, 0, 0, 4]);

    // Case 3 (A holds HBM 0..3): HBM resumes local CPU block 3 (cpu_end=4); CPU in [3,8) -> {3,5,7}.
    s.put("a", 0, Npu, 0, 3);
    assert_eq!(dp_snap(&s.q(true)["a"].dp["0"]), [3, 3, 0, 4, 0, 5, 0, 24]);
}

#[test]
fn test_query_can_disable_global_hit() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-off", "t1");
    let tokens: Vec<i64> = (0..44).collect();
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let a_cpu = global_test_worker("node-a", StorageMedium::Cpu);
    let b_cpu = global_test_worker("node-b", StorageMedium::Cpu);
    let b_npu = global_test_worker("node-b", StorageMedium::Npu);
    entry
        .apply_event(
            &a_cpu,
            &KvCacheEventData::Stored(stored_range(0, 6, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &b_cpu,
            &KvCacheEventData::Stored(stored_range(6, 5, &hashes, Some(105))),
        )
        .unwrap();
    entry
        .apply_event(
            &b_npu,
            &KvCacheEventData::Stored(stored_range(0, 3, &hashes, None)),
        )
        .unwrap();

    let (resp, obs) =
        indexer.query_profiled_with_global("model-global-off", "t1", &tokens, 4, false);
    let resp = resp.unwrap();
    let tenant = &resp.tenants["t1"];

    // Local fields are unchanged.
    let b_dp = &tenant["node-b"].dp["0"];
    assert_eq!(b_dp.npu_end, 3);
    assert_eq!(b_dp.cpu_blocks, 0);
    assert_eq!(tenant["node-a"].dp["0"].cpu_blocks, 6);
    // Global fields are zeroed when the query opts out.
    assert_eq!(tenant["node-a"].cpu_global_hit, 0);
    assert_eq!(tenant["node-a"].dp["0"].cpu_global_hit, 0);
    assert_eq!(b_dp.cpu_global_hit, 0);
    assert_eq!(b_dp.disk_global_hit, 0);

    // Phase timings are populated and finite.
    assert!(obs.hbm_secs.is_finite());
    assert!(obs.cpu_local_secs.is_finite());
    assert!(obs.disk_local_secs.is_finite());
    assert!(obs.global_secs.is_finite());
}

#[test]
fn test_global_cpu_tail_resumes_from_local_end() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-tail", "t1");
    let tokens: Vec<i64> = (0..44).collect(); // 11 blocks
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let c_npu = global_test_worker("node-c", StorageMedium::Npu);
    let c_cpu = global_test_worker("node-c", StorageMedium::Cpu);
    let d_cpu = global_test_worker("node-d", StorageMedium::Cpu);

    // C has HBM 0..3 and local CPU 4..7; D owns 8..10 continuing from C's
    // local CPU end (block 7). There is no CPU root edge, so the global root
    // hit is zero and only the local-end tail can reach D's blocks.
    entry
        .apply_event(
            &c_npu,
            &KvCacheEventData::Stored(stored_range(0, 4, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &c_cpu,
            &KvCacheEventData::Stored(stored_range(4, 4, &hashes, Some(103))),
        )
        .unwrap();
    entry
        .apply_event(
            &d_cpu,
            &KvCacheEventData::Stored(stored_range(8, 3, &hashes, Some(107))),
        )
        .unwrap();

    let resp = indexer
        .query("model-global-tail", "t1", &tokens, 4)
        .unwrap();
    let tenant = &resp.tenants["t1"];
    let c = &tenant["node-c"];

    assert_eq!(c.cpu_global_hit, 0, "no root CPU edge in this fixture");
    let c_dp = &c.dp["0"];
    assert_eq!(c_dp.npu_end, 4);
    assert_eq!(c_dp.cpu_blocks, 4, "local CPU covers 4..7");
    assert_eq!(
        c_dp.cpu_global_hit, 7,
        "global tail resumes at local end 8 and reaches block 11"
    );
}

#[test]
fn test_global_cpu_falls_back_to_hbm_breakpoint_after_local_tail() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-hbm-tail", "t1");
    let tokens: Vec<i64> = (0..44).collect(); // 11 blocks
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let c_npu = global_test_worker("node-c", StorageMedium::Npu);
    let c_cpu = global_test_worker("node-c", StorageMedium::Cpu);
    let d_cpu = global_test_worker("node-d", StorageMedium::Cpu);

    // C has HBM 0..5 and a shorter local CPU root chain 0..2. D owns CPU 6..10
    // continuing from C's HBM block 5, so only the HBM breakpoint can bridge
    // the gap after the local CPU tail stops at block 3.
    entry
        .apply_event(
            &c_npu,
            &KvCacheEventData::Stored(stored_range(0, 6, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &c_cpu,
            &KvCacheEventData::Stored(stored_range(0, 3, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &d_cpu,
            &KvCacheEventData::Stored(stored_range(6, 5, &hashes, Some(105))),
        )
        .unwrap();

    let resp = indexer
        .query("model-global-hbm-tail", "t1", &tokens, 4)
        .unwrap();
    let c_dp = &resp.tenants["t1"]["node-c"].dp["0"];

    assert_eq!(c_dp.npu_end, 6);
    assert_eq!(c_dp.cpu_blocks, 0, "local CPU root ends below NPU coverage");
    assert_eq!(
        c_dp.cpu_global_hit, 5,
        "HBM breakpoint 6 bridges to D's 6..10 (global end 11 minus NPU 6)"
    );
}

#[test]
fn test_global_disk_hit_floors_at_local_end() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-disk-floor", "t1");
    let tokens: Vec<i64> = (0..44).collect(); // 11 blocks
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let c_npu = global_test_worker("node-c", StorageMedium::Npu);
    let c_disk = global_test_worker("node-c", StorageMedium::Disk);

    // HBM 0..3, local Disk 4..9 continuing from block 3. There is no pool
    // continuation past block 9, but the local Disk coverage must still be
    // reflected in disk_global_hit.
    entry
        .apply_event(
            &c_npu,
            &KvCacheEventData::Stored(stored_range(0, 4, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &c_disk,
            &KvCacheEventData::Stored(stored_range(4, 6, &hashes, Some(103))),
        )
        .unwrap();

    let resp = indexer
        .query("model-global-disk-floor", "t1", &tokens, 4)
        .unwrap();
    let dp = &resp.tenants["t1"]["node-c"].dp["0"];

    assert_eq!(dp.npu_end, 4);
    assert_eq!(dp.disk_end, 10);
    assert_eq!(dp.disk_blocks, 6);
    assert_eq!(
        dp.disk_global_hit, 6,
        "local Disk coverage is part of the global view"
    );
}

#[test]
fn test_global_cpu_uses_farthest_duplicate_hbm_breakpoint() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-dup-hbm", "t1");
    let tokens: Vec<i64> = (0..48).collect(); // 12 blocks
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    // Two HBM workers for the same (instance_id, dp_rank) with different
    // backend IDs: breakpoints at depth 4 and depth 8.
    let hbm_a = WorkerKey {
        instance_id: "node-dp".into(),
        backend_id: "hbm-a".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    let hbm_b = WorkerKey {
        instance_id: "node-dp".into(),
        backend_id: "hbm-b".into(),
        dp_rank: 0,
        medium: StorageMedium::Npu,
    };
    let pool_cpu = global_test_worker("node-pool", StorageMedium::Cpu);

    entry
        .apply_event(
            &hbm_a,
            &KvCacheEventData::Stored(stored_range(0, 4, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &hbm_b,
            &KvCacheEventData::Stored(stored_range(0, 8, &hashes, None)),
        )
        .unwrap();
    entry
        .apply_event(
            &pool_cpu,
            &KvCacheEventData::Stored(stored_range(8, 4, &hashes, Some(107))),
        )
        .unwrap();

    let resp = indexer
        .query("model-global-dup-hbm", "t1", &tokens, 4)
        .unwrap();
    let dp = &resp.tenants["t1"]["node-dp"].dp["0"];

    assert_eq!(dp.npu_end, 8);
    assert_eq!(
        dp.cpu_global_hit, 4,
        "the depth-8 breakpoint must seed the pool chain 8..11"
    );
}

#[test]
fn test_global_disk_bootstrap_uses_same_position_different_hash() {
    let indexer = Indexer::new();
    let entry = indexer.get_or_create("model-global-same-pos", "t1");
    let tokens: Vec<i64> = (0..40).collect(); // 10 blocks
    let hashes = compute_block_hash_for_seq(&tokens, 4);

    let cpu = global_test_worker("node-c", StorageMedium::Cpu);
    let disk = global_test_worker("node-c", StorageMedium::Disk);

    // CPU root chain 0..4 with sequence hashes 100..104.
    entry
        .apply_event(
            &cpu,
            &KvCacheEventData::Stored(stored_range(0, 5, &hashes, None)),
        )
        .unwrap();
    // Disk root chain 0..4 with different sequence hashes 200..204: it ends
    // at the same position as the CPU root but on a different chain.
    let disk_root = KvCacheStoreData {
        parent_hash: None,
        start_position: None,
        blocks: (0..5)
            .map(|i| KvCacheStoredBlockData {
                block_hash: 200 + i as u64,
                tokens_hash: hashes[i].0,
            })
            .collect(),
    };
    entry
        .apply_event(&disk, &KvCacheEventData::Stored(disk_root))
        .unwrap();
    // Disk suffix 5..9 continues from the CPU root's last sequence hash 104.
    let disk_suffix = KvCacheStoreData {
        parent_hash: Some(104),
        start_position: None,
        blocks: (5..10)
            .map(|i| KvCacheStoredBlockData {
                block_hash: 300 + i as u64,
                tokens_hash: hashes[i].0,
            })
            .collect(),
    };
    entry
        .apply_event(&disk, &KvCacheEventData::Stored(disk_suffix))
        .unwrap();

    let resp = indexer
        .query("model-global-same-pos", "t1", &tokens, 4)
        .unwrap();
    let tenant = &resp.tenants["t1"];

    assert_eq!(
        tenant["node-c"].disk_global_hit, 5,
        "same-position CPU/Disk roots on different chains must still be bridged"
    );
    let dp = &tenant["node-c"].dp["0"];
    assert_eq!(dp.cpu_global_hit, 5);
    assert_eq!(dp.disk_global_hit, 5);
}

#[test]
fn test_merge_tier_breakpoints_keeps_farthest_and_cpu_tie() {
    let hbm = vec![
        TierBreakpoint {
            instance_id: "inst".into(),
            dp_rank: 0,
            end_pos: 4,
            last_seq: SequenceBlockHash(104),
        },
        TierBreakpoint {
            instance_id: "inst".into(),
            dp_rank: 0,
            end_pos: 8,
            last_seq: SequenceBlockHash(108),
        },
    ];
    let cpu = vec![TierBreakpoint {
        instance_id: "inst".into(),
        dp_rank: 0,
        end_pos: 8,
        last_seq: SequenceBlockHash(208),
    }];

    let merged = IndexerEntry::merge_tier_breakpoints(&hbm, &cpu);
    assert_eq!(merged.len(), 1);
    assert_eq!(merged[0].end_pos, 8);
    assert_eq!(merged[0].last_seq, SequenceBlockHash(208));
}

#[test]
fn test_global_local_disk_under_cpu_disjoint_tail_v1_and_multi_dp() {
    use StorageMedium::{Cpu, Disk, Npu};
    // (a) Failure B: A Disk 0..8 + scattered CPU 8..10; B CPU 0..8 -> disjoint (2 CPU, 8 Disk).
    let s = GlobalScene::new(10);
    s.put("a", 0, Disk, 0, 8);
    s.put("b", 0, Cpu, 0, 8);
    s.put("a", 0, Cpu, 8, 2);
    assert_eq!(dp_snap(&s.q(true)["a"].dp["0"]), [0, 2, 8, 0, 8, 10, 0, 40]);

    // (b) Failure A+C: A Disk 0..4 + Disk 10..12; B CPU 0..10 -> 4 + 2 = 6 disk_blocks.
    let s = GlobalScene::new(12);
    s.put("a", 0, Disk, 0, 4);
    s.put("b", 0, Cpu, 0, 10);
    s.put("a", 0, Disk, 10, 2);
    assert_eq!(dp_snap(&s.q(true)["a"].dp["0"]), [0, 0, 6, 0, 4, 10, 2, 24]);

    // (c) Shadowed disk_root_walk (X owns Disk 1 under Y CPU 0..6 + Z Disk 6..8) omits zero-hit DP.
    let s = GlobalScene::new(8);
    s.put("y", 0, Disk, 0, 1);
    s.put("x", 0, Disk, 1, 1);
    s.put("y", 0, Cpu, 0, 6);
    s.put("z", 0, Disk, 6, 2);
    let t = s.q(true);
    assert!(!t.contains_key("x") && t["z"].dp["0"].disk_blocks == 2);

    // (d) LocalThenTail: A HBM 0..3 + local CPU 3..5 + scattered tail 5:B, 6:A, 7:B, 8:A.
    let s = GlobalScene::new(9);
    s.put("a", 0, Npu, 0, 3);
    s.put("a", 0, Cpu, 3, 2);
    for i in 5..9 {
        s.put(if i % 2 == 1 { "b" } else { "a" }, 0, Cpu, i, 1);
    }
    assert_eq!(dp_snap(&s.q(true)["a"].dp["0"]), [3, 4, 0, 5, 0, 6, 0, 28]);

    // (e) npu_end > cpu_end_pos: HBM 0..7 exceeds CPU root 0..4 -> cpu_blocks=0, cpu_global_hit=0.
    let s = GlobalScene::new(9);
    s.put("c", 0, Npu, 0, 7);
    s.put("b", 0, Cpu, 0, 4);
    assert_eq!(dp_snap(&s.q(true)["c"].dp["0"]), [7, 0, 0, 0, 0, 0, 0, 28]);

    // (f) identity_mode=v1 + include_global=true scattered CPU salt isolation.
    {
        use crate::identity::*;
        let cfg = IdentityConfig {
            mode: IdentityMode::V1,
        };
        let idx = Indexer::with_identity_config(CacheMaintenanceConfig::default(), cfg);
        let (e, toks): (_, Vec<i64>) = (idx.get_or_create("m", "t1"), (0..16).collect());
        let raw: Vec<u64> = compute_block_hash_for_seq(&toks, 4)
            .into_iter()
            .map(|h| h.0)
            .collect();
        let mk_id = |s: &str| CacheIdentity {
            schema_version: 1,
            adapter: AdapterIdentity::Base,
            cache_salt: Some(s.into()),
        };
        let (id_a, id_b) = (mk_id("salt-a"), mk_id("salt-b"));
        let nb = global_test_worker("b", Npu);
        let (wa, wb) = (global_test_worker("a", Cpu), global_test_worker("b", Cpu));
        let eh: Vec<_> = (0..4).map(|i| EngineBlockHash::U64(500 + i)).collect();
        e.apply_identity_store(&nb, &eh, None, &raw, Some(&id_a), false)
            .unwrap();
        e.apply_identity_store(&wb, &eh, None, &raw, None, true)
            .unwrap();
        e.apply_identity_pool_store(&wb, &[eh[0].clone(), eh[2].clone()])
            .unwrap();
        e.apply_identity_pool_store(&wa, &[eh[1].clone(), eh[3].clone()])
            .unwrap();
        e.apply_identity_clear(&[nb]).unwrap();

        let r = idx
            .query_with_identity("m", "t1", &toks, 4, Some(&id_a))
            .unwrap();
        let t = &r.tenants["t1"];
        assert_eq!(dp_snap(&t["a"].dp["0"]), [0, 2, 0, 0, 0, 4, 0, 8]);
        assert_eq!(dp_snap(&t["b"].dp["0"]), [0, 2, 0, 1, 0, 4, 0, 8]);
        let miss = idx.query_with_identity("m", "t1", &toks, 4, Some(&id_b));
        assert!(matches!(miss, Err(KvConductorError::NoWorkers { .. })));
    }

    // (g) Multi-DP (inst, dp=0) vs (inst, dp=1) scattered ownership isolation.
    let s = GlobalScene::new(6);
    for (i, &dp) in [0u32, 0, 1, 1, 0, 1].iter().enumerate() {
        s.put("inst", dp, Cpu, i, 1);
    }
    let inst = &s.q(true)["inst"];
    assert_eq!(dp_snap(&inst.dp["0"]), [0, 3, 0, 2, 0, 6, 0, 12]);
    assert_eq!(dp_snap(&inst.dp["1"]), [0, 3, 0, 0, 0, 6, 0, 12]);
}
