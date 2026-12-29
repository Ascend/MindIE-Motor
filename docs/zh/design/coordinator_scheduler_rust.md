# Coordinator 调度热路径 Rust 设计文档

## 架构总览

```text
Controller ── POST /instances/refresh ──▶ Mgmt 进程（控制面 SoT）
                                            ├─ InstanceManager master / KV 注册
                                            ├─ CircuitBreaker + /health probe / Precision
                                            ├─ ZMQ PUB (instances_changed / circuit_breaker)
                                            ├─ ZMQ ROUTER (冷启动 GET / CB 上报 / 精度 RPC)
                                            └─ Rust SHM 写端 (snapshot / heartbeat / set_blocked)
                                                           │
                                                   POSIX SHM (Schema 7)
                                                           │
Inference Worker × N ◀── Rust atomic load / CAS ───────────┘
  ├─ Python policy (LB / KVA / RR / 插件) + allocate_arbitration
  ├─ RequestManager (持有 AllocationTicket)
  └─ ZMQ SUB (增量缓存更新) + DEALER (仅控制面上报与冷启动 GET)

Obs 进程 ◀── ZMQ SUB / GET (Mgmt) ──▶ /metrics
```

Coordinator 不再运行独立 Scheduler 子进程：控制面能力统一收口到 Mgmt 进程，热路径负载记账改由各 Inference Worker 通过同机 POSIX 共享内存与进程内 Rust `cdylib` 原子 CAS 完成；负载均衡、KV 亲和、轮询及插件打分逻辑保留在 Python 侧。

**核心边界**：

- **数据面零 ZMQ**：Worker 本地打分后直接对 SHM 槽位执行 CAS 分配与释放，不再经由 `ALLOCATE_ONLY` / `UPDATE_WORKLOAD` / `REFRESH_INSTANCES` RPC。
- **控制面单写**：仅 Mgmt 进程修改成员表、熔断标志与心跳；Worker 只对已知有效槽位执行负载加减。
- **算法留在 Python**：Rust 只提供条件提交与身份校验原语，不重写打分公式；CAS 冲突时回到同一套 Python 仲裁函数重选。
- **进程内 `cdylib`**：不新建独立调度进程，也不引入 `pyo3`，沿用与 [KV Conductor](kv_conductor.md) 相同的打包方式。熔断与精度状态机见 [熔断设计](circuit_breaker_design.md)、[精度检测](fault_tolerance/precision_detection.md) 及 [Coordinator 开发者指南](../developer_guide/components/coordinator.md)。

**模块职责**：

| 模块 | 文件 | 职责 |
|------|------|------|
| 槽位原子账本 | `motor/coordinator/workload_shm_rs/src/ledger.rs` | 64 B 双 `AtomicU128` 槽位、`slot_tag` 校验与饱和统计 |
| 共享段与 FFI | `motor/coordinator/workload_shm_rs/src/lib.rs` | POSIX `shm_open`/`mmap`、延迟 seqlock 快照与 ABI 6 导出 |
| 布局与状态码 | `motor/coordinator/workload_shm_rs/src/{layout,error}.rs` | Schema 7 偏移量、标志位与状态码定义 |
| 原生绑定 | `motor/coordinator/scheduler/runtime/workload_shm/native.py` | `ctypes` 绑定、ABI/Schema 强校验与 `WorkloadShm` 封装 |
| Mgmt 写端 | `motor/coordinator/scheduler/runtime/workload_shm/writer.py` | 快照编排、固定槽位维护、原地换址检测与热接管 |
| Worker 读端 | `motor/coordinator/scheduler/runtime/workload_shm/reader.py` | seqlock 批量读取、缓存回写与心跳陈旧检测 |
| 调度客户端 | `motor/coordinator/scheduler/runtime/scheduler_client.py` | 本地选点、CAS 提交/重选、Decode 竞争退避与凭据释放 |
| 共享仲裁 | `motor/coordinator/scheduler/allocate_arbitration.py` | 候选校验与全局 LB / KVA 冲突重选 |
| 凭据模型 | `motor/coordinator/domain/scheduling.py` | `AllocationTicket`、`AllocatedWorkload`、`DecodeAllocationContention` |

## 共享内存布局

**为什么需要双 128 位 CAS 与 `slot_tag`**：

若 Worker 先校验身份，再仅对 64 位浮点负载做 CAS，当 Mgmt 在两步之间把槽位从 A 替换为负载同为 0 的 B 时，旧 CAS 仍可能把负载串写到 B；旧请求延迟释放若按当前身份重查槽位，还可能跨代误扣新端点。

Schema 7 为每个物理槽位维护独立单调递增的 30 位 `slot_tag`（`1..2^30-1`，0 保留）。槽位删除时写入 `VALID=0` 墓碑并保留原标签，再次发布才递增。即使 A → B → A 且负载归零，旧分配与旧释放凭据也会因标签失配立即失效：

```text
时间   slot 0         slot 1                       slot 2
t0     C · tag 3      A · tag 100 · tokens 0       D · tag 8
                       └─ Worker 读到 tag 100，拟加 40
t1     C · tag 3      空 · tag 100 · VALID 0       D · tag 8
t2     C · tag 3      B · tag 101 · tokens 0       D · tag 8
                       └─ 旧 CAS 因 tag 失配失败，B 仍为 0
t3     C · tag 3      A · tag 102 · tokens 0       D · tag 8
                       └─ 旧 A 的释放凭据失效，不会跨代误扣
```

**Header（128 B，小端）**：共享段总长为 `128 + 64 × max_entries` 字节；产品固定上限为 `10240` 槽，创建端和 Python 绑定端都会在分配前拒绝 `0` 或超限容量。

| 字节偏移 | 大小 | 字段 | 说明 |
|---|---|---|---|
| `0–7` | 8 B | `magic` / `schema_version` / pad | `0x574B4C44`（`"WKLD"`），Schema `7` |
| `8–23` | 16 B | `sequence` / `entry_count` / `max_entries` | 成员表 seqlock（偶数稳定、奇数写入中；普通 CAS 不递增） |
| `24–63` | 40 B | `instance_version` / `heartbeat` / 三类 role seq | 实例版本、1 s 心跳、`prefill` / `decode` / `hybrid` 变更计数 |
| `64–79` | 16 B | `epoch` | `/dev/urandom` 生成的非零 128 位随机标识，区分同名重建段 |
| `80–95` | 16 B | `strides` / `mode` | 头长与步长编码，以及 `F128 = 128` 模式标记 |
| `96–127` | 32 B | 保留 | 保证槽位数组从 64 B 边界起始 |

**Slot（64 B，64 字节对齐）**：

| 槽内偏移 | 存储类型 | 内容 |
|---|---|---|
| `0–7` | `AtomicU64` | `instance_id`（低 32 位）与 `endpoint_id`（高 32 位） |
| `8–15` | `AtomicU64` | `role`（低 8 位）、保留位与 32 位逻辑 `generation`（高 32 位） |
| `16–31` | `AtomicU128`（`ledger`） | 主账本，16 B 对齐，单次 CAS 联合提交身份与负载 |
| `32–47` | `AtomicU128`（`stats`） | 累计指标，高 64 位为同代 `slot_tag`，低 64 位为 `total_requests` |
| `48–63` | 保留填充 | 补齐 64 B 缓存行，隔离相邻槽位伪共享 |

主账本 `ledger` 位段分布：

```text
[127] VALID (1b) | [126] BLOCKED (1b) | [125..96] slot_tag (30b) | [95..64] request_count (32b) | [63..0] active_tokens (f64 bits)
```

**并发读序与双字语义**：

```text
Slot::publish():  invalidate(VALID=0) -> stats(tag) -> ids -> role_generation -> ledger(VALID=1, tag) [Release]
Slot::score():    ledger [Acquire] -> ids -> role_generation -> ledger(校验 VALID 与 tag) [Acquire]
Slot::read():     score() -> stats(校验 tag) [Acquire]
```

- **身份一致性**：`Slot::score()` 读取身份字段后复核主账本。第二次读取发现槽位失效或标签变化时返回无效行。同代 CAS 可更新负载与在途计数，读取仍可采用第一次读取的账本。`Slot::read()` 额外校验累计统计的标签。
- **双字分离**：主账本决定分配成败；`total_requests` 仅在分配成功后按原 `slot_tag` 独立 CAS 加一，遇换代即停，达 `u64::MAX` 保持饱和。打分路径只读 32 B `ScoreEntry`（跳过 `stats`），释放路径只更新主账本；两个原子字不提供联合事务。

## 成员快照与控制面

**延迟 Seqlock 快照发布**：

同一进程内的句柄通过互斥锁维护写端暂存和头部计数，Mgmt 串行编排完整的快照事务。槽位读取和 CAS 通过共享原子字段执行。

```text
snapshot_begin()       -> 清空进程私有 pending，置 staging=true（不触碰共享内存 seqlock）
snapshot_write_entry() -> 顺序写入 pending（要求 slot 连续；超容清理 staging 返回 NO_SPACE）
snapshot_commit()      -> 1) validate_plan() 校验容量、暂存条目数、重复身份、活槽位置及标签余量
                          2) 预检失败直接清空 staging 返回错误，seqlock 保持偶数零扰动
                          3) 预检通过后 begin_write() 置奇 -> 逐槽 publish/invalidate -> 更新版本与序号 -> end_write() 置偶
```

将 `begin_write()` 推迟到 `validate_plan()` 通过之后，既缩短 seqlock 持奇窗口，也避免不连续写入或 Python 异常导致 seqlock 滞留奇数、阻塞 Worker 读取。
Worker 在 ctypes 行数组分配前再次检查头部 `entry_count` 不超过 `10240`，并要求稳定 seqlock 两次采样间返回的行数与头部计数一致；读取故障或计数不一致会重试，耗尽后保留上次有效的 slot 元数据、workload 和心跳陈旧判断，不把故障当成合法空快照。

**固定槽位、原地换址与热接管**：

- **活槽不搬迁**：存活 `(instance_id, endpoint_id)` 保持原槽位及在途计数；新成员优先占用最低空闲槽，以 `InstanceManager` 的有限正负载初始化（其余归零）；离池槽位与缩表尾部置 `VALID=0` 墓碑。单槽 `slot_tag` 达 `2^30 - 1` 后返回 `OVERFLOW`，需重建共享段。
- **原地换址检测**：`writer.py` 跟踪不可变路由四元组 `(job_name, role, ip, business_port)`。遇到无 `DEL` 的 `SET` 原地换址时推进逻辑 `generation`，驱动 Rust 发布新 `slot_tag`。
- **外部 `native` 接管**：以已有 `native` 句柄构造 `WorkloadSharedMemoryOwner` 时，`_load_existing_pairs()` 同时读出存量槽位号与 `generation`；首次快照保留既有物理槽位，且仅对 `self._identities` 中已记录身份的槽位比对四元组变化，避免热接管将存量端点误判换代而清零负载；接管后的后续 `SET` 换址仍正常推进代次。

**熔断、精度与精简后的 ZMQ 控制面**：

- **熔断最终闸**：`CircuitBreakerManager` 与 `/health` 探测留在 Mgmt（连续 3 次失败触发 OPEN，指数退避 `30s..300s`，`SET` 清全表、`DEL` 清单实例）。状态切换时同步发 `circuit_breaker` PUB，并通过 `set_blocked` 对主账本原子 `fetch_or` / `fetch_and` 置清 `BLOCKED`；已熔断槽位拒绝新分配，仍允许在途请求释放。
- **精度与观测**：精度告警状态与清除计数保存在 Mgmt；`ObservabilityServer` 通过 Mgmt 的 PUB/GET 获取实例视图。

| ZMQ RPC（`scheduler_frontend`） | 状态 / 归属 | 说明 |
|---|---|---|
| `ALLOCATE_ONLY` / `UPDATE_WORKLOAD` / `REFRESH_INSTANCES` | 已删除 | 分配/释放迁至 SHM CAS；实例刷新在 Mgmt 本地落地 |
| `GET_AVAILABLE_INSTANCES` | Mgmt | 冷启动、PUB 丢消息或心跳陈旧时全量同步，返回 `workload_shm_name` 与 `workload_shm_epoch` |
| `CIRCUIT_BREAKER_REPORT` | Mgmt | Worker fire-and-forget 上报请求成败 |
| 精度控制面 RPC | Mgmt | `RECORD_PRECISION_RESULT` / `FINISH_PRECISION_ACTION` / `DISMISS_PRECISION_ALARM_STATE` |

## 热路径调度与释放

```text
select_and_allocate（Worker 本地，无 ZMQ）:
  1. seqlock 批量读本角色 ScoreEntry（成员表按 instance_version 缓存；负载每次原子加载）
  2. Python policy 打分，记录候选的 (slot, slot_tag, expected)
  3. native.cas_add(iid, eid, slot_tag, expected, delta, slot=slot)
       Ok                               -> 生成 AllocationTicket + AllocatedWorkload；try/except 回写本地状态
       Changed                          -> 刷新负载并调 allocate_arbitration.py 重选（最多 64 轮）
       Blocked / SlotInvalid / Overflow -> 排除该候选并重选（pinned 场景按亲和规则回退）

release（正常结束 / PD 分阶段释放 / 回滚 / 残留清理）:
  核对 ticket.shm_epoch 一致 -> native.cas_sub_floor0(iid, eid, slot_tag, tokens, slot=slot)
```

**策略仲裁与冲突重选**：

| 策略 | 初选口径 | 冲突或失效后的重选行为 |
|---|---|---|
| `load_balance` | `endpoint_load + w × (instance_load / n_ep)`（默认 `w = 0.05`），按 `client_index` 打破并列 | 刷新负载后走 `allocate_arbitration.py` 全局重选 |
| `kv_cache_affinity`（`unified`） | `prefill_load_scale × prefill_cost + load_weight × load_cost`，提交 `ISL - matched_tokens` | 复用缓存 `prefill_cost` 与新鲜负载重算综合分 |
| `kv_cache_affinity`（`load_gated`） | 先按负载取 topN，再按命中前缀择优 | 仅在原候选集内按最新负载重选 |
| `round_robin` | 进程内轮询，提交 0（仍递增在途与累计计数） | 接受提议或排除不可用槽位后重选 |
| 外部策略插件（v2 / v3） | 异步返回后复核 `reader` 映射未切换且 `(slot, slot_tag)` 未变，否则记 `membership_changed` 回退 | v2 前 3 轮重调插件后回退；v3 冲突后回退内置策略 |

**竞争重试与 Decode 退避**：

- **计数守卫**：`mindie_wl_cas_add_v7` 支持可选 `expected_count`（`-1` 关闭，`0..=u32::MAX` 启用）；未启用时仅因计数竞争可在 Rust 内最多重试 8 次，超限返回 `Changed`。零增量请求正常递增 `request_count` 与 `total_requests`；非有限负载或 `request_count == u32::MAX` 返回 `OVERFLOW`。
- **日志降噪**：`select_and_allocate` 最多尝试 64 轮，权威重选每轮候选日志降为 `DEBUG`，仅提交成功时输出 `INFO` 汇总。
- **Decode 末轮退避**：对带引擎或分发能力约束的 Decode 请求，非迁移回退路径在最后一轮 CAS 仍遇 `Changed` 时抛出 `DecodeAllocationContention`；`UnifiedPDRouter` 退避 1 ms 后保留已有 Prefill 预留与约束，仅重试一次 Decode 分配，再次耗尽时记录异常状态与对应 trace 后返回 503。无匹配引擎时直接返回 503。

**分配凭据与安全释放**：

- **零侵入透传**：分配成功后生成不可变 `AllocationTicket(shm_epoch, instance_id, endpoint_id, slot_tag, slot, active_tokens)`，挂在 `AllocatedWorkload(ticket=Field(exclude=True))` 上，不改变 `RequestManager` 结构与对外序列化协议；`BaseRouter` 与 `WorkloadActionHandler` 统一用 `model_copy` 透传原凭据。
- **提交后容错**：主账本 CAS 接受扣费后，本地缓存回写、会话亲和记录与观测日志包裹在 `try/except` 中，避免本地异常导致二次分配或丢票。
- **拒绝跨代误扣**：`update_workload` 仅接受 `RELEASE_TOKENS` 与合法 `AllocatedWorkload`（缺票或端点不匹配直接拒绝）。释放先校验 `epoch`，跨段或返回 `SLOT_INVALID` 视为已退役终结，不重查当前缓存；有效槽位执行 `cas_sub_floor0`（负载下限 0、`request_count` 减 1），在途数为 0 时返回 `BAD_ARG`。

## C ABI 与状态码

**为什么采用进程内 `cdylib` + `ctypes`**：

| 维度 | `kv_conductor` | `workload_shm_rs`（本设计） |
|---|---|---|
| 问题域 | 集群级 KV 前缀索引 | 同机多进程调度账本 |
| 运行形态 | 独立进程 + HTTP | 进程内 `cdylib` + POSIX SHM |
| Python 调用 | HTTP API | `ctypes` + 稳定 C ABI（无 `pyo3`/`maturin`） |
| 打包方式 | `build.sh` 复制二进制进 `package_data` | `build.sh` 复制 `.so` 进 `package_data` |

不引入 `pyo3` 以避免与仓库现有的 `setup.py` 打包体系及多版本 CPython ABI 矩阵冲突。

**ABI 6 导出接口**：Python 挂载前强校验 `mindie_wl_abi_version() == 6` 且 `mindie_wl_schema_version() == 7`，`u128` 原子字不跨越 C ABI 边界。

- **段与控制面**：`mindie_wl_create_v7`、`mindie_wl_attach`、`mindie_wl_epoch`、`mindie_wl_close`、`mindie_wl_read_header`、`mindie_wl_heartbeat`、`mindie_wl_snapshot_begin`、`mindie_wl_snapshot_write_entry_v4`、`mindie_wl_snapshot_commit`、`mindie_wl_set_blocked`。
- **数据面与读路径**：`mindie_wl_cas_add_v7`、`mindie_wl_cas_sub_floor0`、`mindie_wl_load_scores_v7`（32 B `ScoreEntry`）、`mindie_wl_load_metrics_v7` / `mindie_wl_load_entry_v7`（40 B `LoadedEntry`）。单槽读取超过已发布的槽位范围时返回 `SLOT_INVALID`，范围内的空洞返回无效行。
- **Epoch 读取**：`mindie_wl_epoch` 接受 `int` 选择参数，传 0 读取低 64 位，传非零值读取高 64 位。

**状态码定义**：

| 状态码 | 常量 | 含义 |
|---|---|---|
| `0` | `OK` | 成功 |
| `1` | `CHANGED` | `expected` / `expected_count` 失配，或计数竞争重试超限 |
| `2` | `BLOCKED` | 槽位已熔断，拒绝分配（允许释放） |
| `3` | `SLOT_INVALID` | 槽位越界、无效、身份失配或 `slot_tag` 已换代 |
| `4` | `SCHEMA_MISMATCH` | `magic` / `schema` / 步长 / 对齐 / `epoch` 不兼容 |
| `5` | `NOT_ATTACHED` | 句柄为空或未挂载 |
| `6` | `NO_SPACE` | 超出 `max_entries` 或输出缓冲区不足 |
| `7` | `SYSCALL` | `shm_open` / `ftruncate` / `mmap` / `/dev/urandom` 调用失败 |
| `8` | `BAD_ARG` | 参数非法（非有限/负 delta、非连续写入、暂存条目数失配、空槽减账、活槽搬迁等） |
| `9` | `OVERFLOW` | 负载非有限、`request_count` 达 `u32::MAX` 或 `slot_tag` 耗尽 |
| `10` | `UNSUPPORTED_ATOMICS` | 当前平台不支持无锁 `AtomicU128` |

## 构建与运行约束

**运行前提与段生命周期**：

- **平台门禁**：仅支持 64 位小端目标；创建与挂载均要求 `portable_atomic::AtomicU128::is_lock_free()` 为真，禁止回退进程私有锁。
- **命名与资源回收**：段名 `mindie_workload_<mgmt_pid>` 由 Worker 从 `GET_AVAILABLE_INSTANCES` 获取。创建仅在 `EEXIST` 时清理孤儿段；Mgmt 与 Worker 均由 Rust 直接 `shm_open` + `mmap`，规避 CPython `resource_tracker` 误 unlink，仅创建者退出时 unlink。
- **心跳恢复**：Mgmt 每 1 s 递增 `heartbeat_sequence`（独立于 seqlock）；Worker 超过 5 s 未见更新则判定 SHM 陈旧，触发全量 `GET_AVAILABLE_INSTANCES` 恢复。

**构建、打包与升级**：

- **构建优先级**：`build.sh` 通过 `scripts/ensure_rust.sh` 探测或安装 Cargo，按 `WORKLOAD_SHM_PREBUILT` → 已有 `motor/coordinator/workload_shm_rs/lib/libmindie_workload_shm.so` → `cargo build --release` 准备动态库；缺库时直接失败并拒绝产出 wheel，打包后再校验 wheel 成员。
- **源码开发**：改 `.rs` 后需执行 `SKIP_WORKLOAD_SHM_BUILD=0 bash build.sh` 或在 crate 内执行 `cargo build --release`；`native.py` 优先加载 `lib/*.so` 再回退 `target/release/*.so`，缺失时抛出 `NativeWorkloadShmUnavailable`。`target/`、`lib/` 与 `Cargo.lock` 均由 `.gitignore` 忽略。
- **配套升级**：Schema 7 / ABI 6 不兼容旧版本，升级须重建 `.so` 并同步重启 Mgmt 与所有 Inference Worker，禁止混用旧映射或旧原生库。

## 相关文件索引

| 文件 | 说明 |
|------|------|
| `motor/coordinator/workload_shm_rs/Cargo.toml` | Rust crate 配置（依赖 `libc`、`portable-atomic`） |
| `motor/coordinator/workload_shm_rs/src/ledger.rs` | 双 `AtomicU128` 槽位账本、并发读序与 `slot_tag` 守卫 |
| `motor/coordinator/workload_shm_rs/src/lib.rs` | POSIX SHM 管理、延迟 seqlock 快照与 C ABI 导出 |
| `motor/coordinator/workload_shm_rs/src/layout.rs` | Schema 7 Header/Slot 偏移、对齐与标志常量 |
| `motor/coordinator/workload_shm_rs/src/error.rs` | C ABI 状态码定义 |
| `motor/coordinator/scheduler/runtime/workload_shm/layout.py` | Python 侧 Schema 7 头/槽位常量与容量计算辅助 |
| `motor/coordinator/scheduler/runtime/workload_shm/native.py` | `ctypes` 绑定与 `WorkloadShm` 类 |
| `motor/coordinator/scheduler/runtime/workload_shm/writer.py` | Mgmt 写端、路由四元组换址检测与外部 `native` 接管 |
| `motor/coordinator/scheduler/runtime/workload_shm/reader.py` | Worker 读端与心跳陈旧检测 |
| `motor/coordinator/scheduler/runtime/scheduler_client.py` | 热路径选点、CAS 分配/重选、Decode 竞争退避与释放 |
| `motor/coordinator/scheduler/allocate_arbitration.py` | 共享候选校验与冲突重选函数 |
| `motor/coordinator/domain/scheduling.py` | `AllocationTicket`、`AllocatedWorkload`、`DecodeAllocationContention` |
| `motor/coordinator/router/strategies/unified_pd.py` | Unified PD Decode 竞争 1 ms 单次退避重选 |
| `motor/coordinator/router/strategies/base.py` | 释放与回滚路径透传 `AllocatedWorkload` 凭据 |
| `motor/coordinator/router/workload.py` | `WorkloadActionHandler` 透传原分配凭据 |
| `build.sh` / `setup.py` | 原生 `.so` 编译与 wheel 强校验打包 |
| `tests/coordinator/scheduler/test_workload_shm_native.py` | Rust SHM FFI、seqlock、多进程 CAS 守恒单测 |
| `tests/coordinator/scheduler/test_workload_shm_writer.py` | Mgmt 写端、换代与热接管单测 |
| `tests/coordinator/scheduler/test_scheduler_client.py` | 调度客户端热路径 CAS、延迟释放与 Decode 竞争单测 |
