# [2026-12-15] evict_pending_blocks 导致 HBM 淘汰误杀在途 offload 及多 DP 残留永久幽灵 CPU 块

- **现象 (Symptom)**：① 块从 HBM 淘汰时若其 L2 offload 确认仍在途，查询出现假 HBM 命中（`npu_end=1`）同时真实 L2 缓存丢失（`cpu_global_hit=0`）；② 同机多 DP 对同一块重复 offload 后，共享池淘汰该块时 DP 0 永久残留假 CPU 命中（`cpu_end=1`）而 DP 1 正常清零。
- **根因 (Root cause)**：`motor/kv_conductor/src/indexer/mod.rs::evict_pending_blocks()` 未按 `worker.medium` 区分 HBM 与下层介质，HBM 淘汰也闯入共享 `offload_pool_state.offload` 并命中后直接 `continue` 返回空 `Vec`，既删除了在途 CPU 元数据又跳过了调用方对 `hbm_tree` 的删除；此外 `offload` 为全模型共享表，同机 DP 1 重复 offload 重新写入后，共享池淘汰按 IP 扇出通知 DP 0 时命中 `offload.remove(&bh)` 直接 `continue` 跳过删树，导致已入树的 DP 0 永久残留幽灵块。
- **为什么会写出 (Why)**：错误假设「只要 `bh` 存在于 `offload_pool_state.offload`，就既不需要删 `hbm_tree` 也一定尚未进入任何 DP 的 `lower_tier`」，忽略了跨介质隔离与同机多 DP 共享全局暂存表并发重插。
- **修复 (Fix)**：`evict_pending_blocks()` 入口对 `StorageMedium::Npu | StorageMedium::Unknown` 直接返回全量 `block_hashes`（绝不触碰 CPU/Disk 暂存表）；对 CPU/Disk 淘汰命中 `state.offload.remove(&bh)` 后仍将 `bh` 推入 `need_tree_removal`（未入树时为 O(1) 空操作，已入树时彻底清零）；同时在 `ingest_offload_blocks()` 中，对已确认存在于 `state.content` 的块再次 offload 时原地刷新 `existing.content` 与 `existing.inserted_at`，不再降级退回 `offload`，保全 `offload ∩ content = ∅` 与 CPU→Disk 迁移窗口。
- **测试拦截 (Test interception)**：`motor/kv_conductor/src/events/tests.rs` 新增 `test_offload_eviction_reoffload_migration_and_yuanrong_pd_cleanup`，覆盖 HBM 淘汰保留在途 offload、多 DP 重复 offload 后淘汰零幽灵块、多节点再 offload 迁移刷新及 YuanRong PD 清理，修复前必现失败，修复后通过。
- **场景 (Scenario)**：开启共享池两阶段 offload 匹配，HBM 淘汰与 MemCache/Mooncake 确认乱序到达，或同机多 DP 重复 offload 同一前缀块后触发共享池淘汰。
- **关键词 (Keywords)**：evict_pending_blocks, offload_pool_state, ghost block, HBM eviction, multi-DP。
