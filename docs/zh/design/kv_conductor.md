# KV Conductor设计文档

## 架构总览

```text
Coordinator Mgmt ---- register/unregister ----> Worker Registry
Inference Worker ---- query ------------------> Indexer (model, tenant)
                                                   |
Engine PUB ---------- KV events --------------> HBM Radix Tree
                         |                         |
                         +-- offload tokens --> 两阶段匹配缓存
                                                   |
Pool PUB ------------ store confirmation ----> CPU/Disk Continuation Edges

Conductor SUB 主动连接引擎 / pool 的 PUB 端口，事件数据流向 Conductor。
```

注册由 Coordinator 管理面发起，查询及最终选点由 Inference Worker 执行。
KV 数据保留在引擎或存储后端，Conductor 保存索引。

模块职责：

| 模块 | 文件 | 职责 |
|------|------|------|
| HTTP Server | `server.rs` | Axum 路由，CORS，TraceLayer |
| Worker Registry | `registry.rs` | 注册/注销，事件/查询路由，ZMQ 订阅管理 |
| Indexer | `indexer/mod.rs` | Per-(model, tenant) 索引生命周期、两阶段缓存、三层匹配聚合与维护 |
| HBM Tree | `concurrent_tree.rs` | 并发 Radix Tree，前缀链匹配 |
| CPU/Disk Index | `lower_tier.rs` | Continuation-edge 图，断点续查 + root 走查 |
| Hashing | `hashing.rs` | XXH3 token → LocalBlockHash |
| Backend | `backend.rs` | 多后端适配（Mooncake/Memcache/YuanRong） |
| ZMQ | `zmq_subscriber.rs` | ZMQ SUB 事件接入 |
| Events | `events/` | vLLM/Pool 事件解析与规范化 |
| Protocols | `protocols.rs` | API 类型定义，wire format |
| Error | `error.rs` | `KvConductorError` 错误类型 |

**身份模型**：每个缓存持有者是一个 `WorkerKey` 四元组 `(instance_id, backend_id, dp_rank, medium)`。
同一实例同一 DP 的 HBM / CPU / Disk 块是三个不同的 WorkerKey，查询时按 `(instance_id, dp_rank)`
聚合跨介质命中。`backend_id` 是块的来源后端（引擎实例或 pool daemon），用于事件路由。

**匹配语义**：查询先收集每 DP 各介质的绝对覆盖终点，再按优先级 NPU > CPU > Disk
互斥切分为 `npu_blocks` / `cpu_blocks` / `disk_blocks`（同前缀副本只归最高优先级介质）。
`matched_tokens = (npu + cpu + disk) × block_size`（未加权真实覆盖）。同一查询还会计算
**池化全局视图**：忽略块归属、在整个共享 pool 的边图上走查，产出实例级 root 命中
`cpu_global_hit` / `disk_global_hit` 与每 DP 的全局命中；本地字段表示“本节点池化副本”，
全局字段表示“整个共享 pool 可达”。亲和性评分由 Coordinator 调度器
（`kv_cache_affinity`）按 `*_blocks` 与配置项
`scheduler_config.kv_affinity.w_npu/w_cpu/w_disk`（默认 `1.0/1.0/0.0`）加权后完成；
全局命中默认不计分，由 `w_cpu_remote` / `w_disk_remote`（默认 `0.0`）显式启用。

## 多级存储介质设计

### 三层模型

```text
   ┌─────────────────────────────────────────────────────┐
   │                     KV Conductor                    │
   │                                                     │
   │  ┌──────────┐   ┌──────────────┐   ┌──────────────┐ │
   │  │   HBM    │   │     CPU      │   │     DISK     │ │
   │  │  (NPU)   │   │  (Host DDR)  │   │  (SSD/NVMe)  │ │
   │  │          │   │              │   │              │ │
   │  │  Radix   │   │ Continuation │   │ Continuation │ │
   │  │   Tree   │   │    Edges     │   │    Edges     │ │
   │  │          │   │              │   │              │ │
   │  └────┬─────┘   └──────┬───────┘   └──────┬───────┘ │
   │       │                │                  │         │
   │       └────────────────┼──────────────────┘         │
   │                        ▼                            │
   │             ┌─────────────────────┐                 │
   │             │    Query Response   │                 │
   │             │ npu/cpu/disk_blocks │                 │
   │             │   + matched_tokens  │                 │
   │             └─────────────────────┘                 │
   └─────────────────────────────────────────────────────┘
```

- 上层介质命中后，下层介质**从上层断点续查**；同时对拥有首边的 worker **无条件 root 走查**，与续接链并列，取绝对终点最远者（如实报告更长副本）
- HBM 是前缀树（从 root 走）；CPU/Disk 是 continuation-edge 图（断点续查 + root 走查）
- 同一 `(instance_id, dp_rank)` 的跨介质命中在响应中聚合到同一个 DP 条目

### HBM 索引：ConcurrentRadixTree

HBM 使用前缀链 Radix Tree，每个节点以 `LocalBlockHash`（XXH3 token-content hash）为键：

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

**为什么用 RadixTree？**

- `LocalBlockHash` 是独立 XXH3 内容哈希，不包含前缀信息
- 仅靠哈希值无法判断 "block 3 是否紧接 block 2"
- Radix Tree 以 `parent → child` 的树结构显式编码前缀链
- 查询时从 root 逐层遍历，第一个缺失即停，天然保证最长连续前缀

**并发模型**：

- 查询路径（`find_matches_detailed`）：仅读锁，多个查询互不阻塞
- 变更路径（`apply_store`/`apply_remove`）：hand-over-hand 写锁，先锁父再锁子
- per-Worker 反向查找表（`WorkerLookup`）：`SequenceBlockHash → tree node`，O(1) 定位
- 遍历优化：active Worker 集合收缩到 1 个后改为单 Worker 成员检查，避免集合差集开销

**弱一致性语义**：RadixTree 不是 MVCC 结构。`workers` 使用 `Arc<FxHashSet>` 写时复制
（CoW）——查询热路径只 bump 引用计数，变更路径用 `Arc::make_mut`。当 Worker 被移除时
（`remove_worker`），若节点的所有 Worker 均离开，其 `children` map 一并清空以回收内存；
已有 `Arc` 引用的旧集合不受影响，正在并发遍历的查询可以安全完成。

**维护**：HBM `Removed` / `Cleared` 只做精确索引删除，不在事件热路径扫描整棵树。
后台 maintenance 按周期调用 `sweep_stale_nodes()`，统一回收无 Worker 且无子节点的空节点。
`Cleared` 会同时删除清空后的外层 `WorkerLookup` key；Worker 注销则由
`remove_worker_all_media` 清除该实例/DP 在所有介质上的索引。这样避免删除事件周期性出现
全树扫描延迟尖峰，同时保证停止 ingest 后孤儿节点仍会被回收。

### CPU/Disk 索引：LowerTierIndexer

CPU/Disk 不使用完整 RadixTree，而是轻量的 **continuation-edge 图**：

```text
  TransitionKey: (parent_seq_hash, local_hash) -> child_seq_hash

  Example:
    (None,    H0)  --> seq100    <- from root
    (seq100,  H1)  --> seq200    <- continue
    (seq200,  H2)  --> seq300    <- continue
```

**为什么不用 RadixTree？**

- CPU/Disk block 数量远大于 HBM（可能千万级），完整树内存开销过大
- Continuation-edge 图只存 `(parent, local_hash) → child` 边，内存高效；首边
  `(None, H₀)` 即 root 入口，断点处的边则可直接续接，无需物化整棵前缀树
- 查询时对拥有首边的 worker **无条件做 root 走查**，并与上游断点续查并列，
  每 worker 取绝对终点最远者——更长副本不被上游较短命中掩盖（旧 `skip_root`
  语义已弃用，见下文「匹配逻辑与查询流程」）
- 边以 `(parent_seq_hash, tokens_hash)` 双键定位——`parent_hash` 保证续接自正确的
  上游块，`tokens_hash` 保证命中相同内容（见 commit 29157f9）

**边所有权**：每条边有一个或多个 owner Worker（`Single` / `Multi` 双形态存储），
同一 block 被多个 Worker 共享时边自动升级为 `Multi`。查询要求走查路径上**每个 block
都由该 Worker 持有**——与 HBM 树的"Worker 集合逐层求交"语义一致。

**续查语义**（断点续查与 root 走查并列，取绝对终点最远者）：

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
  matched_tokens = (npu + cpu + disk) × block_size   // unweighted coverage
  // Coordinator affinity: round((npu×w_npu + cpu×w_cpu + disk×w_disk) × block_size)
```

## 后端适配抽象

```text
                    ┌────────────────┐
                    │  StoreBackend  │  (enum)
                    └────────┬───────┘
              ┌──────────────┼──────────────┐
              ▼              ▼              ▼
        ┌───────────┐  ┌───────────┐  ┌───────────┐
        │  Mooncake │  │  Memcache │  │  YuanRong │
        │           │  │           │  │           │
        │  Central  │  │  Central  │  │ Per-node  │
        │    Pool   │  │    Pool   │  │ CPU/Disk  │
        └─────┬─────┘  └─────┬─────┘  └─────┬─────┘
              ▼              ▼              ▼
        ┌───────────┐  ┌───────────┐  ┌───────────┐
        │   IpOnly  │  │   IpOnly  │  │ NPU None  │
        │  IP->DPs  │  │  IP->DPs  │  │ CPU IpOnly│
        └───────────┘  └───────────┘  └───────────┘
```

**设计要点**：

- HBM 事件来自引擎 Worker，**不经过 Pool**。Worker 身份 = `(instance_id, dp_rank)`，后端无关。
- CPU/Disk 事件来自 Pool Master/Daemon，携带 `backend_id`（节点 IP 或端口）。
  - Mooncake/Memcache：`backend_id` = 节点 IP → 通过 `hbm_ip_index` 关联到该节点所有 DP
  - YuanRong：NPU 每 DP 独立端口；CPU/Disk 每节点一个 PUB，`backend_id` = 节点 IP → `hbm_ip_index` 扇出到该节点所有 DP

**MatchMode 策略**：

| Backend | MatchMode | Pool `backend_id` | 事件如何关联 Worker |
|---------|-----------|-------------------|-------------------|
| Mooncake | `IpOnly` | 节点 IP（如 `10.0.0.1`） | `hbm_ip_index[IP]` → 该节点所有 DP |
| Memcache | `IpOnly` | 节点 IP | 同 Mooncake |
| YuanRong NPU | `None` | 订阅者 `instance_id` | ZMQ 订阅端口 → 唯一 DP |
| YuanRong CPU/Disk | `IpOnly` | 节点 IP | `hbm_ip_index[IP]` → 该节点所有 DP |

注意：`MatchMode::None`（YuanRong NPU）下，事件内的 `backend_id` 会被**忽略**，改用订阅者
注册时的 backend_id（即引擎 `instance_id`）——否则 pool daemon 的 IP:port 会产生与 HBM
块不同的实例标识，破坏跨介质聚合。枚举另有 `IpAndDpRank`（按 IP + DP 精确匹配），
当前后端未选用，保留作扩展。

上表的 `IpOnly` 归属只决定本地 `cpu_blocks` / `disk_blocks` 的节点归属；池化全局命中
（`cpu_global_hit` / `disk_global_hit`）由 Phase 4 的忽略 owner 走查产生，不改变事件归属
或索引结构。全局命中假设同一服务的所有节点都能访问同一个共享 pool；节点隔离池部署应
保持远端权重为 0。

**注册流程差异**：

```text
  Mooncake/Memcache registration:
    HBM:  medium_endpoints={"npu": "tcp://IP:50090"}  -> hbm_ip_index
    Pool: endpoint="tcp://master:5557"               -> one global ZMQ SUB

  YuanRong registration:
    HBM:  medium_endpoints={"npu": "tcp://IP:15557+dp"}  -> per-DP ZMQ SUB + hbm_ip_index
    CPU/Disk: medium_endpoints={"cpu": "tcp://IP:15558", "disk": "..."}  -> once per node, IpOnly
```

<a id="registration-lifecycle"></a>

### 注册、重注册与注销生命周期

- Coordinator 统一注册 **Prefill、Decode、Union** 三类角色（`_KVA_ROLES = {ROLE_P, ROLE_D, ROLE_U}`，Decode 实例 ID 命名为 `{engine}-decode-{id}`），确保共享池落在 Decode 节点上的 KV 事件通过 `hbm_ip_index` 正常归属、捕获 Decode 多轮对话 offload，并为未来 Decode HBM 亲和预留索引。
- 首次注册会创建 `(model_name, tenant_id)` 对应的 `IndexerEntry`，按去重后的 endpoint 创建 ZMQ subscriber（同时对 `hbm_ip_index` 中同一 `(instance_id, dp_rank)` 去重）；HTTP-only 注册允许 endpoint 为空。
- 每个 ZMQ subscriber 运行在 1 MiB 栈限的独立命名 OS 线程上（脱离 `tokio::task::spawn_blocking` 512 线程上限），共享进程级 8-Context 池（`io_threads=1`、`ZMQ_LINGER=0`、`rcvtimeo=100ms` 阻塞接收，重连退避支持 100ms 切片取消）。
- 同一 `(instance_id, dp_rank)` 重注册或注销时，先在 `zmq_subscribers` 写锁内摘出待停 subscriber 并立即释放写锁，再并行取消并等待 `shutdown().await`，避免大集群并发扩缩容在写锁上串行护航。后端未变化时保留已有索引，仅更新 endpoint；后端变化时清除该实例/DP 的 NPU/CPU/Disk 索引和旧 HBM IP 映射。
- `replay_endpoint` 按实例内未登记过的新 `replay_endpoint` URL 触发历史事件回放（在注册表写锁内校验 `!replay_ep_already_registered`，既保证多 DP 实例各独立端口 DP 启动及原地切换新回放 URL 时都能回放 HBM，又避免重注册相同 URL 或共享 ROUTER 的多 DP 重复回放），经 `replay_semaphore`（并发上限 32）限流后进入 `spawn_blocking` 执行，并在获得许可后校验单调 `generation` 与注册状态（跳过已注销或被新注册取代的陈旧回放）；回放路径按注册的 `default_media` 与 `dp_rank` 兜底，避免省略 `medium`/`dp_rank` 的事件被静默丢弃或误归 DP 0。DEALER socket 同样配置 `ZMQ_LINGER=0`，避免不可达节点泄漏 socket 槽位。
- 回放和实时订阅共用注册时解析的路由身份、MatchMode 和 HBM IP 索引。YuanRong 节点池从 CPU/Disk endpoint 提取节点 IP，缺少 `backend_id` 的 pool 回放事件也能关联节点内 DP。Pool 回放走 pool 格式分流，避免无 `type` 的事件被 vLLM 解析器吞掉。
- 回放与查询并行，没有索引恢复就绪门禁；只能回放发布端仍保留的历史事件。
- 注销会停止该实例/DP 的全部 subscriber，删除 HBM IP 映射及三层索引；删除最后一个 DP 时，使用**注册记录中的** model/tenant 回收空 `IndexerEntry`，不信任注销请求里的同名字段。
- 淘汰状态机（`evict_pending_blocks`）：HBM 淘汰（`Npu | Unknown`）直接返回全量待删块，绝不触碰 `offload_pool_state`；CPU/Disk 淘汰清掉未确认 `offload` 记录后仍继续推进树删除，避免同机多 DP 重复 offload 后残留永久幽灵 CPU 块。
- `POST /events` 的 `shutdown=true` 当前只记录日志，完整释放仍需显式调用 `/unregister`。

Coordinator 的 `re_register_interval_sec` 默认 0，周期对账关闭。开启后调用 `GET /workers`：

- 补注册缺失的 **P/D/U** HBM DP；YuanRong 同时对账按 `(节点 IP, model_name)` 缓存的节点池标记，节点池单独缺失时只重建池订阅，避免重建仍存在的 HBM 订阅。
- YuanRong 节点池按 DP 引用计数注销；最后一个 DP 离开才注销对应节点/模型的池。
- Mooncake/Memcache 中心 pool 同样纳入周期对账：当 `(<backend>-pool, 0)` 不在 `GET /workers` 中时自动复位 `_pool_registered` 并补注册（`model_path` 为空时自动回落至实例 `model_name`，避免落入 `"default"` 隔离树）。
- Coordinator 为 HBM 注册透传 `replay_endpoint`，当前不为 YuanRong 节点池自动附加回放地址。Rust 接口支持显式携带该地址的节点池注册，但不能据此推断部署配置已启用 L2 回放。

---

## 哈希设计

### 两种哈希的职责分离

```text
                Engine computes                 Conductor computes
              ┌──────────────────┐             ┌──────────────────┐
              │ SequenceBlockHash│             │ LocalBlockHash   │
              │ (chained, parent │             │ (independent     │
              │ hash as seed)    │             │ XXH3, seed 1337) │
              ├──────────────────┤             ├──────────────────┤
              │ algo: engine def │             │ algo: XXH3       │
              │ seed: dynamic    │             │ seed: 1337       │
              │ deps: parent hash│             │ deps: tokens only│
              │ use:  reverse    │             │ use:  tree key   │
              │      lookup      │             │                  │
              └─────────┬────────┘             └─────────┬────────┘
                        │                                │
                        └───────────────┬────────────────┘
                                        │
                                        ▼
                              ┌───────────────────┐
                              │ KvCacheStored     │
                              │ BlockData         │
                              │ {block_hash,      │
                              │  tokens_hash}     │
                              └───────────────────┘
```

**为什么独立计算 XXH3？**

- 引擎的 `BlockHash` 是链式滚动哈希（`H_i = hash(H_{i-1}, tokens_i)`），编码了整个前缀
- Conductor 的 `LocalBlockHash` 是独立 XXH3（`H_i = XXH3(1337, tokens_i)`），仅编码本块内容
- 独立哈希使同一父节点下、相同 token 内容稳定映射到同一 child key，多个 Worker 可共享该节点
- 不同父路径仍对应不同树节点；若直接使用引擎链式哈希，节点 key 会额外绑定整个历史前缀，
  不适合作为 Conductor 的本地内容键

### 计算细节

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

## 匹配逻辑与查询流程

### find_matches_by_hash 完整流程

```text
  Input: [LocalBlockHash; N]   (query sequence)

  ┌─ Phase 1: HBM Prefix Match ──────────────────────────────┐
  │  tree.find_matches_detailed(hashes)                      │
  │                                                          │
  │  root -> H0 -> H1 -> H2 -> (H3 missing)                  │
  │                                                          │
  │  Result: {                                               │
  │    W1: PrefixMatch { depth: 3, last_seq_hash: seq300 }   │
  │    W2: PrefixMatch { depth: 1, last_seq_hash: seq100 }   │
  │  }                                                       │
  │  -> overlap.npu_blocks[worker] = depth                   │
  │  -> collect TierBreakpoint {instance, dp_rank,           │
  │       end_pos: depth, last_seq: last_seq_hash}           │
  └──────────────────────────────────────────────────────────┘
                           │
                           ▼
  ┌─ Phase 2: CPU Continuation ──────────────────────────────┐
  │  lower_tier_lookup(hashes, hbm_breaks, cpu_tiers)        │
  │                                                          │
  │  Continuation sources:                                   │
  │    a) breakpoint resume: edge(seq300, H3) -> ...         │
  │       only workers with the same (instance_id, dp_rank)  │
  │       (medium/backend_id differ across tiers; IpOnly     │
  │        replicas must not inherit another DP's npu_end)   │
  │    b) root walk: always (report first-block              │
  │       replicas; longer replicas not masked by            │
  │       shorter upstream hits)                             │
  │                                                          │
  │  query_contiguous_hits: per worker, walk each            │
  │    candidate chain (root + breakpoints); stop at         │
  │    first missing edge; keep farthest absolute end        │
  │  -> overlap.cpu_blocks[worker] = winning length          │
  │    (root win = full span, may overlap NPU; not           │
  │     "tail continuation only")                            │
  └──────────────────────────────────────────────────────────┘
                           │
                           ▼
  ┌─ Phase 3: Disk Continuation ─────────────────────────────┐
  │  disk_breaks = merge_tier_breakpoints(hbm_breaks,        │
  │                                      cpu_breaks)         │
  │  # per (instance, dp_rank): keep farther end_pos;        │
  │  # prefer CPU on tie -> resume from max(HBM, CPU)        │
  │                                                          │
  │  lower_tier_lookup(hashes, disk_breaks, disk_tiers)      │
  │  -> overlap.disk_blocks[worker] = winning length         │
  └──────────────────────────────────────────────────────────┘
                           │
                           ▼
  ┌─ Phase 4: Pool-global View ──────────────────────────────┐
  │  annotate_global_coverage / GlobalWalker                 │
  │  walk edges WITHOUT owner filtering                      │
  │    an edge exists while any node still holds the block   │
  │                                                          │
  │  cpu seeds:  root, local CPU end, HBM breakpoint         │
  │  disk seeds: root, local Disk end, HBM breakpoint,       │
  │              global CPU end                              │
  │  -> per-DP cpu_global_hit / disk_global_hit              │
  │  -> instance-level root hits (fallback for absent DPs)   │
  └──────────────────────────────────────────────────────────┘
                           │
                           ▼
  ┌─ Phase 5: Local Aggregate ───────────────────────────────┐
  │  build_response consumes local ends + global ends:       │
  │    per (instance, dp_rank):                              │
  │      collect npu_end / cpu_end / disk_end                │
  │      exclusive local *_blocks (NPU > CPU > Disk)         │
  │      global *_hit (NPU/global-CPU priority)              │
  │      matched_tokens = (npu + cpu + disk) × block_size    │
  │    longest_matched = max(local matched_tokens) per DP    │
  │  (tier weights applied later by Coordinator affinity)    │
  └──────────────────────────────────────────────────────────┘
```

Phase 4 与 Phase 1–3 的本地走查共用同一份 continuation-edge 图，只是不检查
`edge.contains(worker)`：边存在即表示池中至少有一个节点仍持有该块。因此本地字段保持
“本节点持有”的亲和语义，全局字段表达“共享池可达”，两者互不替代。

实现上，本地 root 走查用 active-set 求交一次遍历所有 owner（避免每个 owner 各走一遍）；
全局走查从本地命中终点做 tail seeding，只走本地覆盖之外的尾巴；全局 root 已覆盖到查询
末尾时跳过 per-DP 走查；相同 `(start_pos, last_hash)` 的 DP 共享一次走查，且整个阶段只
持一次读锁。这些优化不改变本地/全局互斥切分、断点续查和缺失边截断语义。

匹配各阶段耗时记录在 `QueryObservation` 的 `hbm_secs` / `cpu_local_secs` /
`disk_local_secs` / `global_secs`；`query profile` 调试日志与 Prometheus
`kv_conductor_query_stage_duration_seconds` 的 `hbm` / `cpu_local` / `disk_local` /
`global` 标签可用于对比优化前后的占比。

### 为什么用 “断点续查” 而不是每层独立从 root 走？

| | HBM RadixTree | CPU/Disk Continuation |
|---|---|---|
| 匹配方式 | root 出发，树遍历 | 边遍历：断点续接链 + root 链并列候选 |
| 缺失处理 | 第一个缺失即停 | 第一个缺失边/缺失 Worker 即停 |
| root 走查条件 | 总是 | **无条件**（拥有首边即走；与续接链取绝对终点最远者） |
| 保证 | 匹配的块形成合法前缀链 | 与 HBM 衔接的续接链 + 本层更长副本均可如实报告 |

断点续查保证三层命中块是**同一条连续前缀**，与 vLLM prefix cache 的查找语义
（NPU → CPU → Disk 依次续接）一致。root 链无条件并行走查是为了发现下层更长根副本
或仅下层命中；响应侧再按绝对终点做互斥切分，同前缀副本不会重复计入 `*_blocks` /
加权 `matched_tokens`——这正是弃用旧 `skip_root` 规则的原因（旧规则只会制造低估）。
池化全局视图复用同一套连续走查，只是取消 owner 过滤；因此同样不会把缺失块之后孤立的
块算进来，跨节点拼接只在块链真正连续时发生。

### 为什么是连续匹配而不是平铺索引？

如果不做连续匹配而只用平铺 HashMap（更早实现），会出现"block 0, 1, 3, 4 命中，
block 2 缺失"的虚高计数。`LowerTierIndexer` 的边图和 HBM 树遍历共同保证了连续匹配。

## 事件接入

### 双协议支持

```text
  ┌──────────────────────────────────────────────────────┐
  │                  KvEventWirePayload                  │
  │                     .normalize()                     │
  └─────────────┬───────────────────────────┬────────────┘
                │                           │
                ▼                           ▼
      ┌───────────────────┐    ┌────────────────────────┐
      │ Engine format     │    │ RFC #1527 format       │
      │ (vLLM msgspec)    │    │ (Mooncake pool)        │
      │                   │    │                        │
      │ {type: "stored",  │    │ {event_type: "stored", │
      │  blocks: [...],   │    │  seq_hashes: [...],    │
      │  parent_hash,     │    │  medium: "cpu",        │
      │  token_ids,       │    │  backend_id: "..."}    │
      │  block_size}      │    │                        │
      └─────────┬─────────┘    └────────────┬───────────┘
                │                           │
                └─────────────┬─────────────┘
                              ▼
                   ┌─────────────────────┐
                   │   KvCacheEventData  │
                   │ (canonical internal)│
                   │                     │
                   │  Stored / Removed / │
                   │       Cleared       │
                   └─────────────────────┘
```

### 两阶段 Offload 匹配

CPU/Disk 事件分两阶段到达：引擎先上报 offload 事件（含 `token_ids`，可算 `tokens_hash`），
pool daemon 后上报 store 事件（含 `seq_hashes`，即 `block_hash`）。核心数据结构：

```rust
pub struct OffloadPoolState {
    // Phase 1 先到: block_hash → (tokens_hash, parent_hash, inserted_at)
    // 等待首次 pool 确认；默认 TTL 600s，无容量上限
    offload: FxHashMap<u64, OffloadCacheEntry>,
    // 首次确认后始终写入（无需配置）：供后续 Disk 复用
    // TTL 300s（CONTENT_TTL）清扫；跨 tier 移除存活，为 CPU→Disk 迁移窗口兜底
    content: FxHashMap<u64, ContentEntry>,   // BlockContent + content inserted_at
    // Phase 2 先到: block_hash → {waiting workers}，TTL 60s（PENDING_TTL）
    pending_pool: FxHashMap<u64, FxHashSet<PendingPoolEvent>>,
}
// 不变量: 一个 block_hash 不同时存在于 offload 与 content
```

- **Phase 1 先到**：引擎 offload 事件到达 → 计算 `tokens_hash` → 连同该块自己的
  `parent_hash` 缓存到 `offload` → 等待 Pool 确认。
- **Phase 2 先到**：Pool store 事件到达 → 排入 `pending_pool`（按 Worker 去重）→ 等待
  引擎 offload 事件。
- **双方到齐**：使用 block hash 关联两侧事件，取得 `tokens_hash` + `parent_hash` → 构建
  continuation edge → 插入 CPU/Disk 索引，同时将映射迁入 `content`。

**content 保留（无需配置，始终生效）**：

- 首次 pool 确认后，`(tokens_hash, parent_hash)` 始终迁入 `content`，供 Disk 晋升复用
  （block 仍在 CPU tier 上时也可直接 `cpu_tiers` 反查）。
- content **跨 tier 移除存活**（不随 CPU 驱逐清除）：即便 CPU 先驱逐、Disk store
  事件后到，仍可在 `content` 保留窗口（`CONTENT_TTL`，300s）内解析入 Disk。
- `content` 按 `CONTENT_TTL`（300s）TTL 清扫：迁移窗口关闭后自动清除，内存有界；
  条目是 tier 数据的拷贝加短暂迁移残留，无 Disk 部署的额外开销可忽略。

**为什么 offload 缓存要携带 parent_hash？**

Phase 1 的 offload 事件是一条链（引擎一次 offload 多个连续块）。首个块的 parent 是
事件携带的 `parent_block_hash`，其后每块的 parent 是链中前一个块的 `block_hash`。
携带 parent_hash 后，Phase 2 的确认事件能把每个块**从正确的父块续接**，而不是统一从
root 挂接——否则 continuation-edge 图会丢失链式关系，CPU/Disk 断点续查无法工作。

**匹配后的应用**：命中条目**逐 block** 构造 `Stored` 事件（每个 block 自带
`parent_hash`）应用，绝不批量合并成单个 `parent_hash: None` 的事件——批量会静默丢失
块间续接。

**缓存清理语义**：ingest 路径不再触发惰性全量扫描。后台 maintenance 默认每 30s 调用 `sweep_stale_caches()`，分别清理 `pending_pool`（默认 60s）、`content`（默认 300s）和 `offload`（默认 600s）。三类缓存均记录插入时间；实际最长驻留时间约为对应 TTL 加一个
maintenance 周期。`offload` 没有容量上限，但不会永久驻留，同时仍会在匹配成功或引擎侧
`evict_pending_blocks` 时提前删除。Worker 注销只按 Worker 清理 `pending_pool`；共享的
`offload` / `content` 由匹配、显式移除或 TTL 维护回收。

### 后台 Maintenance

服务启动时创建独立 Tokio 周期任务，默认每 30 秒执行一次完整维护：

1. 对每个 `IndexerEntry` 清理过期的 offload/pending/content；
2. 调用 `sweep_stale_nodes()` 回收 HBM 空节点；
3. 扫描顶层 `DashMap`，删除缓存已空且没有活跃注册引用的 `(model, tenant)` Entry。

维护任务通过 `Weak<WorkerRegistry>` 持有服务，Registry 释放后任务自行退出。扫描空 Entry 时
持有注册表读锁，避免注册过程与“活跃 Entry 保护集合”之间出现竞态。匹配缓存的 maintenance
与 ingest 共用 `RwLock<OffloadPoolState>` 写锁，因此不会并发修改 Map；代价是清扫期间 ingest
可能短暂等待。

| CLI 参数 | 默认值 | 说明 |
|----------|--------|------|
| --maintenance-interval-secs | 30 | 后台维护周期；实现至少按 1 秒执行 |
| --pending-ttl-secs | 60 | Pool-first 等待项 TTL |
| --content-ttl-secs | 300 | CPU→Disk promotion 映射保留 TTL |
| --offload-ttl-secs | 600 | 未确认 engine offload TTL；无容量上限 |

### vLLM 事件过滤

vLLM msgspec 事件按 attention group 过滤（`is_main_attention_kind`，deny-list）：

- **保留**：`FullAttention` / `MlaAttention` / `SinkFullAttention`（无 `kv_cache_spec_kind`
  的旧版本事件也保留，向后兼容）
- **丢弃**：`SlidingWindow` / `SlidingWindowMla` / `Mamba` / `ChunkedLocalAttention` /
  `EncoderOnlyAttention` / `CrossAttention`（与 Dynamo kv-router 一致）
- **未知 kind**：前向兼容，默认**保留**（`_ => true`），避免未来引擎新增主注意力类型被静默丢弃

匹配忽略大小写与下划线（`MlaAttention` 与 `mla_attention` 等价）。此外，`BlockStored`
事件携带的 `block_size` 与注册值不一致时丢弃，防止污染索引。

### ZMQ Wire Format

事件通过 ZMQ PUB 以 3 段消息送达：`[topic][seq: u64 BE][msgpack payload]`。

ZMQ 路径（`zmq_subscriber::process_payload`）根据注册来源 `EventSource` 和 payload 形状分流：

| 来源 / 形状 | 解析格式 |
|-------------|----------|
| Engine | vLLM msgspec batch：`[ts, events, dp_rank]` 或 `[ts, dp_rank, events]`；事件支持带 `type` 的 map 和 legacy array |
| Pool + map | Memcache batch：`{"events": [PoolEvent, ...]}` |
| Pool + array | Mooncake/YuanRong batch：`(timestamp_ms, [PoolEvent...], dp_rank)` |

各分支解析失败时记 parse error，不把实时 Pool 事件先交给 vLLM 解析器。
实时引擎事件以注册的 DP 为路由上下文；model/tenant 等上下文由注册提供，事件携带的
block size 会与注册粒度核对。Pool 回放复用上述分流；Engine 回放仍保留 vLLM 解析后尝试 legacy pool batch 的兼容分支。

### HTTP /events Wire Format

Coordinator / 引擎也可经 `POST /events` 推送 JSON（`KvEventBatch` / `KvEventWirePayload`）：
支持引擎 map 形态、RFC #1527 pool 形态，以及 `type` / `event_type` / legacy `BlockStored`
等字段别名（见 `protocols.rs`）。该路径与 ZMQ msgpack 解析相互独立，勿与上节混淆。

## 查询接口编码协商（JSON / MessagePack）

`/query` 与 `/query_by_hash` 通过请求 `Content-Type` 协商传输编码：

| Content-Type | 请求 | 响应 |
|---|---|---|
| `application/msgpack` / `application/x-msgpack` | `rmp_serde` 直解为 `QueryRequest` / `QueryByHashRequest` | `rmp::encode` 手工编码，错误/空结果同样按 msgpack 返回 |
| 其他（默认） | JSON（历史行为，不变） | JSON |

**为什么响应侧手工编码**：`QueryResponse` 使用 `#[serde(flatten)]`（`tenants` 展开到顶层
map），msgpack 序列化器不支持 flatten——`encode_query_response_msgpack`（`protocols.rs`）
手工编码嵌套 map，保证 msgpack wire 形状与 JSON 逐字节等价（有单元测试
rmpv→serde_json 结构化对比守护）。

Coordinator 侧通过 `kv_conductor_config.query_encoding`（默认 `"msgpack"`，合法值
`msgpack` / `json`）选择请求编码；响应按服务器 `Content-Type` 解析（msgpack → msgspec，
否则 JSON），旧版 JSON-only conductor 自动兼容。**滚动升级注意**：请求侧无自动降级——
须先升级 kv-conductor 再升级 Coordinator；混部（新版 Coordinator + 旧版 conductor）时
须显式配置 `query_encoding: "json"`。

## 错误处理

| 错误 | HTTP 状态码 | 场景 |
|------|-----------|------|
| `InstanceNotFound` | 404 | 对未注册实例执行操作 |
| `NoIndexer` | 404 | 查询时不存在对应的 (model, tenant) IndexerEntry |
| `NoWorkers` | 200 `{tenant_id: {}}` | 无缓存命中——正常，不视为错误 |
| `ParentBlockNotFound` | 500 | Store 事件引用了未知 parent hash |
| `InvalidBlockSequence` | 500 | 检测到自引用 block |

## Coordinator 调度集成

### 查询覆盖与评分长度

Conductor 响应同时给出**本地覆盖**和**池化全局覆盖**。`matched_tokens` 仍是本地互斥覆盖的
未加权总量；`cpu_global_hit` / `disk_global_hit` 是池化全局视角下超出 NPU / 上层介质的
互斥块数。Coordinator 按介质权重计算用于调度的匹配长度，并截断到 prompt 长度 `isl`：

```text
# 本地部分（include_global=false 时严格本地连续；include_global=true 时为有效全局前缀内本节点实存块数）
raw_matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) × block_size

# 远端权重关闭时（w_cpu_remote <= 0 / w_disk_remote <= 0），对应介质本地评分收敛回严格本地连续块数
eff_cpu_blocks  = cpu_blocks  if w_cpu_remote > 0  else min(cpu_blocks, max(0, cpu_end − npu_end))
eff_disk_blocks = disk_blocks if w_disk_remote > 0 else min(disk_blocks, max(0, disk_end − max(npu_end, cpu_end)))

# 全局部分：Coordinator 由每 DP 的 global hit、本地终点与本地块数派生 remote 块
local_end           = max(npu_end, cpu_end, disk_end)
cg_end              = npu_end + cpu_global_hit
dg_end              = max(npu_end, cg_end) + disk_global_hit
local_disk_below_cg = min(disk_blocks, max(0, min(disk_end, cg_end) − max(npu_end, cpu_end)))
cpu_remote  = min(max(0, cg_end − local_end),
                  max(0, cpu_global_hit − cpu_blocks),
                  max(0, cg_end − (npu_end + cpu_blocks + local_disk_below_cg)))
disk_remote = min(max(0, dg_end − max(local_end, cg_end)),
                  max(0, dg_end − (npu_end + cpu_blocks + disk_blocks + cpu_remote)))

affinity_matched_tokens = min(round((
    npu_blocks × w_npu
  + eff_cpu_blocks × w_cpu + cpu_remote × w_cpu_remote
  + eff_disk_blocks × w_disk + disk_remote × w_disk_remote
) × block_size), isl)
prefill_cost = max(0, isl − overlap_credit × affinity_matched_tokens)
```

`longest_matched` 是实例内各 DP 本地 `matched_tokens` 的最大值；`affinity_matched_tokens`
是本文对评分量的命名，对应最终 `scheduled` 日志中的 `matched`。旧版裸整数或仅含
`matched_tokens` 的响应按原值兼容。这些量来自缓存索引，不能直接视为引擎最终实际复用量。

远端权重默认 `w_cpu_remote = w_disk_remote = 0.0`，即全局命中只上报、不参与评分，且对应介质
的本地评分自动收敛回严格本地连续块数（不影响节点隔离 SSD 或纯观测模式下的路由、DP pinning
及回退行为）；只有共享池对所有节点可达时才建议启用正数远端权重。`scheduled` 日志中的
`hbm/cpu/disk` 在默认远端权重为 0 时显示本地覆盖（有非零本地块时按上层覆盖终点起算，无独占
本地块时仍保留 `cpu_end`/`disk_end` 以体现同前缀副本）；启用正数 `w_cpu_remote` /
`w_disk_remote` 时，对应介质的 `cpu` / `disk` 也会体现 `cpu_global_hit` / `disk_global_hit`
带来的共享池全局覆盖，与 `matched` 中的远端加分保持一致。

全局命中默认**关闭**（`kv_conductor_config.global_hit=false`，查询请求 `include_global`
缺省为 `false`）。需要共享池全局视图时显式设置 `global_hit=true`（并配合正数
`w_cpu_remote` / `w_disk_remote`）；关闭时 Conductor 跳过 Phase 4，响应中的全局字段为
0，默认部署不承担全局走查开销。滚动升级兼容性：默认 `global_hit=false` 时 Coordinator 与
KV Conductor 可按任意顺序升级；已开启 `global_hit=true` 时应先升级（或同步升级）Coordinator
再升级 KV Conductor，防止旧版 Coordinator 将新版 Conductor 返回的分散本地块同时按远端块重复计分。

<a id="per-dp-hits"></a>

### 每 DP 命中的读取与介质加和

#### 响应字段

`/query` 按 `(instance_id, dp_rank)` 返回每个 DP 的命中条目。`*_end` 是各介质的**绝对覆盖
终点**（块），本地 `*_blocks` 和全局 `*_global_hit` 都是互斥切分后的**贡献块数**：

```text
{
  "<tenant_id>": {
    "<instance_id>": {
      "longest_matched": <本地各 DP matched_tokens 的最大值>,
      "cpu_global_hit": n,        # pool root 命中（无 DP 上下文，供缺失 DP 回退）
      "disk_global_hit": n,       # root 视角的 Disk 命中（可从全局 CPU root 续查）
      "DP": {
        "<dp_rank>": {
          "matched_tokens": <本地 (npu_blocks + cpu_blocks + disk_blocks) × block_size>,
          "npu_blocks": n, "cpu_blocks": n, "disk_blocks": n,
          "npu_end": n, "cpu_end": n, "disk_end": n,
          "cpu_global_hit": n,    # 含本 DP HBM 断点续查的全局 CPU 命中
          "disk_global_hit": n
        }
      }
    }
  }
}
```

实例级 `cpu_global_hit` / `disk_global_hit` 只取 pool root 走查结果，用于响应中缺失的 DP
（这些 DP 没有本地上下文，其全局覆盖就是 root）；每 DP 字段则会从该 DP 自己的 HBM 断点
继续全局走查，因此可能比实例级更大。

#### 本地与全局的切分

同一 DP 内先按绝对终点比较，优先级 HBM > CPU > Disk，同前缀副本只归最高优先级介质：

```text
npu_blocks  = npu_end
cpu_blocks  = max(0, cpu_end − npu_end)
disk_blocks = max(0, disk_end − max(npu_end, cpu_end))
matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) × block_size
               = max(npu_end, cpu_end, disk_end) × block_size   # 仅 include_global=false 时恒等
```

全局命中用同一套互斥语义，只是把本地终点换成池化全局终点（`cpu_pool_end` /
`disk_pool_end` 为内部绝对终点）：

```text
cpu_global_hit  = max(0, cpu_pool_end  − npu_end)
disk_global_hit = max(0, disk_pool_end − max(npu_end, cpu_pool_end))
```

开启 `include_global=true`（共享池跨节点可达）时，`cpu_blocks` 统计有效全池连续前缀
`[npu_end, cpu_pool_end)` 中**实际落在本节点的真实块数**；`disk_blocks` 统计位于
`disk_base = max(npu_end, cpu_pool_end)` 之前的本地连续 Disk 块（扣除该子区间内已被
NPU 与本节点 CPU 覆盖的块）加上 `[disk_base, disk_pool_end)` 中实际落在本节点的真实
Disk 块，并满足 `matched_tokens = (npu_blocks + cpu_blocks + disk_blocks) × block_size`
（此时可大于 `max(npu_end, cpu_end, disk_end) × block_size`）。`cpu_end` / `disk_end`
仍保留严格本地连续终点语义，且 `include_global=false` 时严格退回本地连续计数。这样在
多机 `random` 打散池中，既能真实反映本机实存的 ~1/N 块（无需因中间某块落在远端而截断为
0~2 块），又在全池真正缺块时严格停止，不会计入断链之后的不可用孤立块；同时当对应介质
远端权重为 0（`w_cpu_remote=0` 或 `w_disk_remote=0`）时，Coordinator 会将该介质的本地
评分块数收敛回 `min(cpu_blocks, max(0, cpu_end − npu_end))` / `min(disk_blocks, max(0, disk_end − max(npu_end, cpu_end)))`，
确保节点隔离 SSD 或纯观测模式不受分散块影响。

#### 远端部分的派生

远端部分同时受**本地三层最远连续终点** `local_end = max(npu_end, cpu_end, disk_end)` 与
**本机已计入块数**共同约束（记 `cpu_global_end = npu_end + cpu_global_hit`、`disk_global_end = max(npu_end, cpu_global_end) + disk_global_hit`）：

```text
local_disk_below_cpu_global = min(disk_blocks, max(0, min(disk_end, cpu_global_end) − max(npu_end, cpu_end)))
cpu_remote  = min(max(0, cpu_global_end − local_end),
                  max(0, cpu_global_hit − cpu_blocks),
                  max(0, cpu_global_end − (npu_end + cpu_blocks + local_disk_below_cpu_global)))
disk_remote = min(max(0, disk_global_end − max(local_end, cpu_global_end)),
                  max(0, disk_global_end − (npu_end + cpu_blocks + disk_blocks + cpu_remote)))
```

这样既防止 local Disk 已覆盖的前缀被 remote CPU 再计一次，也防止 `cpu_global_end` 之前
的本地连续 Disk 块把 `disk_remote` 错误扣减为 0，同时防止共享池内已按 `cpu_blocks` /
`disk_blocks` 计为本地的分散块被远端权重重复计分。

#### 池化场景下的 DP 差异

- HBM 命中属于单个 DP：响应中各 DP 的 `npu_end` 可以不同。
- **本地 CPU/Disk 命中按节点归属**：Conductor 按事件 `backend_id`（节点 IP）经
  `hbm_ip_index` 扇出到该节点上的所有 DP（`MatchMode::IpOnly`）。同一节点（通常同一 Pod）
  的多个 DP 会拿到完全相同的本地 CPU/Disk 边，`cpu_end` / `disk_end` 相同；
  `include_global=false` 时 `cpu_blocks` / `disk_blocks` 只在扣除各自 HBM 覆盖后不同；
  开启 `include_global=true` 时，同节点不同 DP 还可能因各自的 HBM 断点续查出更远的全池链路，
  导致 `cpu_blocks` / `disk_blocks` 以及 `cpu_global_hit` / `disk_global_hit` 进一步出现差异。
- **全局命中跨节点拼接**：`cpu_global_hit` / `disk_global_hit` 的走查忽略 owner——边存在
  即表示池中至少有一个节点还持有该块。因此节点 A 存 block 0–5、节点 B 存 6–10 时，全局
  走查可以拼出 0–10；这是引擎 Store Connector 在共享池中真正能看到的范围。本地字段仍
  只表示“本节点持有”，两种口径同时保留。
- **不跨 DP 借用断点**：每个 DP 的全局续查仍从自己的 HBM 断点开始。HBM 较短的 DP 不能
  借用另一个 DP 更长的断点，避免把不可达的后续链算给该 DP。
- **默认评分仍以本地为主**：全局命中默认权重为 0。本地 DRAM/SSD 复用通常比跨节点拉取
  便宜，全量启用会让各候选的 CPU/Disk 覆盖趋同、失去本地亲和信号；需要时再用
  `w_cpu_remote` / `w_disk_remote` 按介质启用。
- Mooncake / Memcache / YuanRong 的共享池都按这一模型处理；事件只提供存储位置，不提供
  跨节点拓扑、租约或驱逐状态，因此全局命中仍是事件索引的估计值。

#### Coordinator 的读取规则

- **多 HTTP endpoint 实例**：路由 endpoint 与 DP 一一对应，按 `endpoint.id` 读取同 rank 的
  DP 条目；缺失的 DP 使用实例级 `cpu_global_hit` / `disk_global_hit` 构造回退条目，而不是
  直接按零命中。每个 endpoint 独立评分，请求最终只落到一个 endpoint（一个 DP），不存在
  跨 DP 加和。
- **单 HTTP endpoint 实例**：`_matched_raw_for_endpoint()` 在所有 DP 条目中取覆盖最大者；
  缺失的 DP 同样使用实例级全局 root。折叠比较只在对应远端权重已启用时计入全局命中，
  避免默认配置下改变 SGLang 的 DP pinning。
- **候选实例完全缺失**：共享 pool 的 root 命中对所有实例相同。启用远端权重时，Coordinator
  取 tenant 内最大的实例级 `cpu_global_hit` / `disk_global_hit` 作为缺失实例的回退，因此
  冷实例也能获得池化加分；远端权重关闭时保持原有零命中/回退行为。
- **实例级 root 是缺失 DP 的上界**：缺失 DP 没有本地 HBM/CPU/Disk 上下文，只能从 pool
  root 起查；实例级字段刻意不叠加其他 DP 的 tail-seeding 结果。有本地上下文的 DP 使用
  自己的 per-DP 字段；用其他 DP 的 tail 抬高冷 DP 会高估实际可达覆盖。
- **不能跨 DP 求和**：一个请求只会进入一个 DP；同一 Pod 的本地 CPU/Disk 命中已出现在每个
  DP 条目中，跨 DP 求和会重复计算，并让“多个 DP 各命中一点”的实例虚高。

#### 示例

**本地视角**：设 `block_size=128`，prompt 2048 token（16 块），一个实例有 3 个 Pod、
每 Pod 2 个 DP（rank 0/1、2/3、4/5）。Pod0 的两个 DP 在同一个节点，本地 CPU/Disk 相同、
HBM 不同：

| Pod | DP | npu_end | cpu_end | disk_end | npu_blocks | cpu_blocks | disk_blocks | matched_tokens |
|-----|----|---------|---------|----------|------------|------------|-------------|----------------|
| Pod0 | DP0 | 6 | 10 | 12 | 6 | 4 | 2 | 12 × 128 = 1536 |
| Pod0 | DP1 | 2 | 10 | 12 | 2 | 8 | 2 | 12 × 128 = 1536 |
| Pod1 | DP2 | 4 | 4 | 4 | 4 | 0 | 0 | 4 × 128 = 512 |
| Pod1 | DP3 | 0 | 4 | 4 | 0 | 4 | 0 | 4 × 128 = 512 |
| Pod2 | DP4 | 0 | 0 | 9 | 0 | 0 | 9 | 9 × 128 = 1152 |
| Pod2 | DP5 | 0 | 0 | 9 | 0 | 0 | 9 | 9 × 128 = 1152 |

Pod0/DP0 与 DP1 的本地 CPU/Disk 终点相同，HBM 覆盖分别为 6 块和 2 块，所以互斥
`cpu_blocks` 分别为 4 和 8；本地未加权总量都等于 Disk 终点 12 块。

**全局视角（`include_global=true`）**：节点 A 的 pool 存 CPU block 0–5，节点 B 存 6–10；
节点 B 上的 DP 还持有 HBM 0–2（3 块），本地连续 CPU 终点 `cpu_end=0`。查询 11 块前缀：

| 实例/DP | npu_end | cpu_end | 本地 cpu_blocks | 全局 cpu_global_hit | 说明 |
|---------|---------|---------|-----------------|----------------------|------|
| 节点 B 的 DP | 3 | 0 | 5 | 8 | 全局 `[3, 11)` 共 8 块，其中 6–10（5 块）实存在本节点 |
| 节点 A 的 DP | 0 | 6 | 6 | 11 | 本地 0–5（6 块）+ 远端 6–10（5 块） |

实例级 `cpu_global_hit` 对两个实例都是 11（root 全链）。Coordinator 派生：

```text
节点 B 的 DP: local_end=3, cg_end=3+8=11, cpu_remote=min(8, 8−5, 11−(3+5))=3
  默认权重 (w_cpu_remote=0): 本地 CPU 收敛回 max(0, cpu_end−npu_end)=0, matched = 3 × 128 = 384
  w_npu=1.0, w_cpu=1.0, w_cpu_remote=0.5: matched = (3 + 5×1.0 + 3×0.5) × 128 = 1216
节点 A 的 DP: local_end=6, cg_end=0+11=11, cpu_remote=min(5, 11−6, 11−6)=5
  w_npu=1.0, w_cpu=1.0, w_cpu_remote=0.5: matched = (6×1.0 + 5×0.5) × 128 = 1088
```

开启 `w_cpu_remote=0.5` 后，节点 B 因本地实存 8 块（3 块 HBM + 5 块本机 DRAM，只需跨节点拉取
3 块）优于节点 A（本地 6 块 DRAM，需跨节点拉取 5 块）；而默认 `w_cpu_remote=0` 时节点 B 的
分散块不会被误计入本地评分。把 `w_cpu_remote` 调到 `1.0` 表示远端与本地等价，选点更多交给负载。

Disk 同理：节点 A 的 CPU 0–5、节点 B 的 Disk 6–9 时，实例级 `cpu_global_hit=6`、
`disk_global_hit=4`；节点 B 上 HBM 0–2 的 DP 得到 `cpu_global_hit=3`、`disk_global_hit=4`
（全局 Disk 10 块减去 max(3, 6)）。

### 候选、阈值与回退

`ConductorApiClient.query_conductor()` 返回稀疏命中映射。`KvCacheAffinityPolicy` 先按 P/U
可用候选收集 DP 结果：响应包含至少一个候选实例时，未报告的实例按零命中补齐；启用远端
权重时，改按 tenant 内最大的实例级全局命中补齐。没有任何当前候选实例的数据、且没有可用
的共享池 root 命中时返回 `None`，由调用者回退 `load_balance`。
DP 条目与 endpoint 的对应、单 endpoint 下的折叠及全局回退规则见
[每 DP 命中的读取与介质加和](#per-dp-hits)。

短于已知 `block_size` 的请求跳过查询，使用所有候选的零命中映射，仍执行命中率门槛。
本地分词失败返回空 token IDs 时，在已知正 block size 的条件下也进入此快速路径。
缺少 tenant 数据会触发负载均衡回退；连续 3 次查询异常后，客户端查询熔断 30 秒。

评分量是按介质加权、截断到 prompt 长度的匹配长度，与协议 `matched_tokens` 的未加权覆盖不同。
`hit_rate_threshold=0` 只关闭门槛；大于 0 时，候选最大加权匹配长度 / prompt 长度必须严格超过阈值。
等于阈值或空 prompt 时返回 `[]`，表示正常策略回退，不作为 conductor 查询故障。
门槛先于 `load_gated` 筛选，故不是对最终选中 endpoint 的最低命中率保证。
例如阈值为 0.5、候选最大加权命中率恰为 0.5 时回退；阈值为 1 时，由于匹配量已截断到 `isl`，
门槛始终不通过。介质权重（含已启用的远端权重）参与门槛计算，原始覆盖非零也可能得到
零加权匹配量。

### 初选、CAS 与重选

调度热路径由 Inference Worker 的 `AsyncSchedulerClient.select_and_allocate()` 执行，
初选后通过 Rust 共享内存 `cas_add` 提交，不逐请求向 Scheduler 发送 ALLOCATE RPC。

初选使用 endpoint 的当前负载：`unified` 最小化
`prefill_load_scale × prefill_cost + load_weight × endpoint_load`；`load_gated` 先取负载最低的 N 个，
再按加权匹配长度降序、负载升序排序。N 由 `load_gate_topn` 指定，0 使用 2。

| 阶段 | `unified` | `load_gated` |
|------|-----------|--------------|
| 初选 | 剩余 prefill 成本与 endpoint 负载加权求和，取最小值 | 按 endpoint 负载取最低 N 个，再按加权匹配长度排序 |
| CAS 冲突 / 候选失效后的重选 | 复用所有候选的 prefill 成本，用新负载重新评分 | 在原筛选集合内最多保留 3 个亲和候选，按新负载分择优；不重新计算全局 N 个集合 |

重选调用 `allocate_arbitration.py`，负载分复用 `LoadBalancePolicy.calculate_endpoint_score()`：
`endpoint_load + endpoint_instance_score_weight × 实例平均负载`，实例权重默认 `0.05`。
亲和初选只使用 endpoint 负载，因此两个阶段的评分口径并不完全相同。
快路径返回的 `scheduled.score` 是候选校验的负载分，不能始终视为 unified 综合分。

P/U 亲和分配的记账量是 `max(0, isl − affinity_matched_tokens)`；策略的 `overlap_credit`、
`prefill_load_scale` 和 `load_weight` 不直接写入账本。回退到负载均衡时使用需求负载计算。
使用条件、配置与验收见[亲和调度用户指南](../user_guide/features/inference_scheduling/kvcache_affinity.md)。

## 相关文件索引

| 文件 | 说明 |
|------|------|
| `motor/kv_conductor/src/indexer/mod.rs` | 顶层索引、两阶段缓存和 maintenance |
| `motor/kv_conductor/src/concurrent_tree.rs` | HBM 并发 Radix Tree |
| `motor/kv_conductor/src/lower_tier.rs` | CPU/Disk continuation-edge 索引 |
| `motor/kv_conductor/src/registry.rs` | Worker 注册生命周期与 subscriber 管理 |
| `motor/kv_conductor/src/main.rs` | CLI、后台 maintenance 和 HTTP 服务启动 |
| `motor/kv_conductor/__init__.py` | Python 包入口，`is_available()`, `start()` |
| `motor/kv_conductor/__main__.py` | `python -m motor.kv_conductor` 入口 |
| `build.sh` | 条件编译，`KV_CONDUCTOR_PREBUILT` 支持预构建二进制 |
| `setup.py` | 条件 `package_data`，按需打包二进制到 wheel |
| `docs/zh/user_guide/features/inference_scheduling/kvcache_affinity.md` | 用户部署文档 |
| `motor/kv_conductor/README.md` | 功能简介 |
