# Agent Hint 推理侧支持：会话亲和与调度控制链路

## 1. 背景与要解决的问题

Agent 框架通过 `X-Agent-Hint` HTTP 头（base64url JSON）向推理服务传递调度提示：
会话标识与派生关系（spawn/fork/handoff）、缓存保留声明（cache_control）、
上下文重写版本（epoch）、优先级（priority/strict_priority）、状态与预测
（agent_status/prediction）。

Coordinator 此前已有最小实现：请求体 `agent_hint` 块解析（session_control、
context_management 管理请求、块坐标回传引擎）与 `x-session-id` 头回退。
本设计在协议层与调度层完成 Agent Hint 的完整推理侧支持：

1. **协议层**：spec schema 对齐、header/body 通道边界、wire 层映射。
2. **调度层**：会话亲和（角色隔离、epoch 失效、父会话传播）、fresh 均衡放置、
   软优先级准入（限流预留 + 软负载门槛）、strict_priority 信任机制。
3. **会话生命周期**：agent_status 带外事件通道、finalize 释放亲和、
   cache_control 声明的保活与到期释放。

总原则：**畸形输入永不使请求失败**（WARN + 丢弃）；所有新行为默认关闭，
默认配置下基线调度零变化。

## 2. 协议边界与身份来源

| 通道 | 载体 | 职责 |
| --- | --- | --- |
| spec 带内 | `X-Agent-Hint` 头（base64url JSON） | spec 全部字段的唯一合法载体（嵌套 `session{}`、`agent_status`、`prediction`、`strict_priority`、spec `cache_control`） |
| legacy 带内 | 请求体 `agent_hint` 块 | 冻结接口：仅接受既有键（扁平 session_id、ephemeral cache_control{ttl,msg_offset}、context/session_control、latency/priority_control）；spec 键按未知字段进 raw_extra |
| 带外事件 | `POST/GET /agent-status`（推理面） | Agent 框架状态事件（running/tool/pause/suspend/finalize），只写会话状态机与亲和 pin 生命周期，不进入请求 body、不透传引擎 |

通道裁决规则：

- wire 层（`agent_hint_wire.py`）仅做 spec→legacy 映射（扁平 `session_id/parent_session_id`、`priority.level`→`priority_control.priority`、`prediction.latency_ms`→`latency_control.latency_sensitivity`，fill-if-absent，body wins），spec 块不进入 body——body 会原样转发引擎，未定义字段扩大引擎解析面，且 body 通道会绕过 strict_priority信任机制（安全边界）。
- 原生 harness 身份（第一批）：Motor 直接识别 Claude Code、Codex、DSH、OpenCode 的原生 session 请求头及 `/v1/responses` body 字段；该来源只参与 Motor 调度身份解析，不写入请求体、不注入 `agent_hint`、不转换成引擎字段，也不需要安装 harness 插件。
- session 标识解析优先级：body 扁平值 > `X-Agent-Hint` 嵌套 `session{}` > 原生 harness 身份。原生身份内部优先级为：`/v1/responses` 的 `conversation_params.conversation_id` > Claude Code > Codex > DSH > OpenCode > `/v1/responses` 的 `client_metadata.thread_id` > `client_metadata.session_id`。
- session 标识校验：非空、UTF-8 编码不超过 256 字节、不含 Unicode 控制字符（`Cc`）；头部值先做 trim。非法值按畸形输入 WARN + 丢弃，不使请求失败。
- 带内 `agent_status` 与带外状态机各自独立记录，不合并（避免双通道表达冲突）。

## 3. 模块与数据流

```text
请求 ──► fastapi_middleware（限流：优先级预留/strict 旁路）
     ──► inference_server（X-Agent-Hint 解码 → parse_agent_hint）
     ──► dispatch（strict_priority 信任裁决 → 请求信息）
     ──► AsyncSchedulerClient
            ├─ policy_plugin API v3（可选，一次返回 placement / migration / ranked）
            ├─ SessionAffinityRuntime.resolve（Motor 推导 hit/parent/fresh/stale/epoch，并校验插件 migration）
            │    ├─ BuiltinRebalancePolicy（policy/rebalance.py，计算 MigrationScore）
            │    └─ RebalanceGuard（runtime/pin_rebalance.py，仅 role / cooldown / budget sidecar 准入）
            ├─ place()（policy/affinity.py 的 balanced 放置，或插件 candidate 的 revision 条件提交）
            ├─ _apply_priority_load_gate（软负载门槛，普通请求过滤）
            ├─ record(session_id, instance, role, epoch)
            └─ cache_declaration（显式 TTL 入账）+ keeper（保活/到期释放）
控制面：finalize 事件 ──► Mgmt dispatcher ──► PUB agent_status ──► 全体 worker drop pin
```

涉及模块：`domain/agent_hint.py`（Pydantic schema）、`domain/agent_hint_wire.py`、`domain/agent_session_status.py`（状态机）、`domain/cache_declaration.py`（声明账本）、`domain/block_offset_translator.py`（块坐标守卫）、`domain/request_workload.py`（策略无关的请求负载估算）、`middleware/rate_limiter.py`、`scheduler/policy/{api,affinity,rebalance,plugin_runner,plugin_worker}.py`、`scheduler/affinity/{api,runtime,store}.py`、`scheduler/runtime/{session_affinity,session_affinity_shared,pin_rebalance,pin_rebalance_state,scheduler_client,scheduler_server,zmq_protocol,builtin_endpoint_policy}.py`、`api_server/inference_server.py`。

## 4. 子特性设计

### 4.1 Schema 对齐与 wire 映射

`agent_hint.py` 新增 Pydantic 模型：`SessionHint`（derivation/agent_type/call_index/epoch）、`AgentStatusHint`（state 白名单 + tools）、`PredictionHint`（remaining_calls/output_tokens/interval_ms/next_action 等）、`PriorityHint`（level/reason），`AgentHintInfo` 结构化扩展，未知字段进 `raw_extra`。

spec `cache_control` 仅从 header 解析：`type` 仅接受 `ephemeral`（`pin` 已废弃并删除）；`ttl_s` 与 legacy `ttl` 并存（`ttl_s` 优先，钳制 [60, 3600]）；`range.unit` **仅接受 `message`**——`range.end` 映射为 `msg_offset`（1-based 生效起点，与 `compute_block_offset` 对齐），`start>0` 与其他取值（含 `token`）丢弃 range + WARN、保留 `type`/`ttl` 等其余字段。`token` 不是协议取值：只存储不换算会把"保留前 N token"悄悄放大为"保留整段会话"，故收敛白名单并删除死代码分支；`compute_block_offset()` 对 `msg_offset=None` 增加守卫。

可观测性：`scheduled` 调度日志追加 `prio=<level>`、`aff=<outcome>`、`sp=<level>`、
`reason=` 字段。

### 4.2 会话亲和：角色隔离、epoch 失效、父会话传播

- **角色隔离**：亲和表键从 `session_id` 改为 `(role, session_id)`。P/D 分离下同一请求先分配 P 再分配 D，全局键会误删 P 的 pin 导致拓扑下粘性失效；角色池命名空间互不可见。
- **epoch 感知**：pin 记录创建时的 `session.epoch`。失效规则：仅当存储 epoch 与请求 epoch 均非 None 且不等时失效——兼容不带 epoch 的客户端（永不误杀）。
- **父会话传播**：子 agent 与父会话共享系统提示与长前缀，own pin 不存在时探测parent pin（不做 epoch 校验），避免重复 prefill。

`SessionAffinityRuntime` 根据 Motor 权威状态推导 `hit/parent/fresh/stale/epoch/none`，即 `aff=` 日志取值；不再维护独立 `BuiltinSessionAffinityPolicy` 类。API v3 插件只能提交新 pin 的 `placement` 或有既有 own pin 时的 `migration`，不再返回 `pin`、outcome、`drop_own` 或 `expected_own`；命中、父会话传播、stale/epoch 判定与条件清理均由 Motor 内部完成。Motor 始终持有 pin 表、共享内存、revision/CAS、负载记账、迁移准入和最终校验，插件只能返回不可变决策对象。解析仅作用于未受 `SchedulingConstraint` 钉扎的请求（约束钉扎优先）；分配成功后 `record` 子会话自己的 pin。

`SessionAffinityStore` Protocol 定义在 `scheduler/affinity/store.py`，明确规定 `get/peek/record/drop/placement_snapshot/record_if_revision*/record_if_matches/record_balanced/count_pins_by_instance/retention/close` 等能力。进程内 `SessionAffinityTable` 与 `/dev/shm` 的 `SharedSessionAffinityTable` 统一实现该协议（`MOTOR_SESSION_AFFINITY_SHARED=1`，跨 worker/重启可见，不可用时降级回进程内表）；`SessionAffinityRuntime` 直接按协议调用，不再用 `getattr` 探测可选方法，也不再反向依赖 `scheduler/runtime/*`。

### 4.3 fresh 均衡放置（balanced placement）

粘滞模式下 fresh 是唯一放置时机，但常规策略是无记忆的瞬时负载选择：并发 freshburst（~50ms 内到达）各自读到同一份 workload SHM 快照、互相不可见提交，平局仲裁退化为非确定落点，钉扎把偏差锁死放大（实验：8 会话请求分布 71/29，P90 TTFT 1839ms vs 基线 1235ms）。

`MOTOR_SESSION_AFFINITY_PLACEMENT=balanced` 对将新建 pin 的决策（Motor 推导的 outcome ∈ fresh/stale/epoch）按三元组字典序取最小实例：

```text
score(i) = ( 亲和表中钉扎到 i 的会话数,   # 粘滞承诺负载（决策时即提交，摊匀跨批次到达）
             SHM active_tokens 合计,      # 瞬时在途负载
             placement_seq % len(tied) )  # 进程本地单调计数，摊匀 50ms 级 burst
```

纯算法位于 `scheduler/policy/affinity.py`：`select_balanced_instance()` 计算三元组，`BuiltinAffinityPolicy.uses_balanced_placement` 根据 `placement_mode` 决定是否启用；`SessionAffinityRuntime` 只负责调用存储层原子提交，进程内表与共享表的 `record_balanced()` 在锁内调用上述纯算法并写入 pin。`hit`/`parent` 路径保持粘滞语义；候选集与钉扎路径过滤对齐（engine_type/dispatch_capability/熔断），选中实例不会在后续钉扎解析中失败；eligible 为空回退常规策略路径。共享表 O(1) 计数并处理溢出回退。日志在 affinity INFO 行追加 `placement=balanced`，`aff=` 口径不变。

own-pin 的再平衡判断使用完整 eligible 集合以发现迁移收益，而新 pin `place()` 使用经过软负载门槛过滤的
`gated_eligible`。API v3 插件可在 `SchedulingDecision.placement` 中返回仅含 `instance_id` 和可选
`endpoint_id` 的 `PlacementDecision`，覆盖内置 fresh 放置；未返回、返回 `None`、目标不在 gated eligible
或决策被拒绝时，使用 Motor 配置的 `MOTOR_SESSION_AFFINITY_PLACEMENT` 语义。插件 `candidate` 提交使用按
role 拆分的 pin 计数 revision，只在新增、删除、换实例或跨实例驱逐导致计数实际变化时递增，同实例刷新不打断
并发 candidate；revision 冲突时本次不提交 candidate，直接继续内置放置/正常选点路径。分配完成后，endpoint
写回以实际提交或复用的 pin 为预期做条件更新。
`_RoundRobin.calculate_demand()` 仍返回 `Workload()`（零负载）；未进入会话亲和或 API v3 插件路径时，
`round_robin` 保持该基线。进入亲和/插件路径后，请求与分配记账统一复用同一次
`calculate_request_workload()` 结果，确保 `request_active_tokens` 与账本、迁移成本同口径。

### 4.4 软优先级准入（限流预留与调度门槛）

优先级识别仅从 header 提取（middleware 不读请求体）：`extract_priority_from_hint_headers()`。

- **限流预留**：`RateLimitConfig.priority_reserve_ratio`（[0, 0.9]，0=关闭）——桶容量按比例预留，普通请求消费下限为 reserve（满桶时 429 行为同今天），优先级 ≥ `priority_admission_level` 的请求可穿透预留额度；热更新同步重算。
- **调度软负载门槛**：`SchedulerConfig.priority_load_threshold`（端点负载评分门槛，0=关闭）——普通请求过滤"全部端点评分 ≥ threshold"的实例；**门槛永不导致请求失败**，过滤后为空返回原列表并 WARNING。权威重选路径（CAS 冲突兜底）不做门槛过滤。
- `priority_admission_level` 单一配置源在 `SchedulerConfig`，限流与调度共用。

### 4.5 strict_priority 信任机制

`strict_priority`（硬优先级）存在伪造风险，消费以配置式信任门为前置：

```text
配置：strict_priority_config { enabled: bool = false, tokens: list[str] = [] }
请求：X-Strict-Priority-Token: <token>
规则：enabled && tokens 非空 && token 命中 → 可信；否则入口剥离（置 None + WARN）
```

信任规则唯一入口 `strict_priority_trusted()`，dispatch 与限流中间件共享；不可信声明即不可见，不存在"未鉴权但被消费"的路径。`enabled=true` 而 tokens 为空为配置校验错误。可信声明的消费点：限流**全局旁路**（不消耗令牌、永不 429）、软负载门槛**完全豁免**。信任入口的唯一化使鉴权/签名/mTLS 升级不触碰消费点。`priority.reason` 无信任要求，进 `reason=` 审计字段。

### 4.6 agent_status 带外事件通道与会话状态机

端点挂推理面 app（Agent 框架 baseURL 指向推理端口，origin 推导 `origin + /agent-status`）：

- `POST /agent-status`：结构性错误（非 JSON/缺 session_id/缺 agent_status）→ 400；字段级畸形 → 200 + `{"applied": false, "reason": ...}` + WARN（畸形永不失败，
  且客户端只认 2xx，400 会触发无意义重试）；不调用 `verify_api_key`，`/agent-status`加入 APIKey 与限流默认 skip 集。
- `GET /agent-status?session_id=`：查询状态记录（无记录 404）。

`AgentSessionStateMachine`（worker 进程内有界 LRU，默认 65536 条）：迁移规则乱序全容忍、`finalize` 终态幂等（终态后其他状态 applied=false）、TTL 按服务端接收时间惰性过期（不信任客户端时钟）、无后台清扫线程。pause/suspend 的引擎侧 KV 动作（offload/prefetch）依赖引擎消费能力确认，当前降级为状态跟踪 + WARN 钩子。

**finalize → 释放会话亲和 pin**（跨 worker）：

```text
worker(POST /agent-status, state=finalize)
  ├─ 本表直接 drop_all_roles(session_id)      # 单 worker 即时生效（主路径）
  └─ DEALER notify → Mgmt dispatcher
        └─ PUB topic agent_status → 所有 worker SUB
              └─ 各 worker drop_all_roles（幂等 no-op）
```

新增控制面请求类型 `AGENT_STATUS_NOTIFY` 与 PUB topic `agent_status`，镜像circuit-breaker 事件的 fire-and-forget 模式（传输断连 WARN 丢弃）。PUB 不排队：worker 未就绪时可能漏收，pin 残留由 epoch/stale/LRU 兜底；共享表模式下`drop_all_roles` 单次本地清理即全机生效，PUB 广播对回退表型（进程内表多 worker）仍必要。默认 `enabled=false`：不注册路由、不建状态机、不发 notify。

### 4.7 cache_control 声明生命周期（affinity TTL）

会话亲和的绑定只受 LRU 容量、finalize、实例丢失约束，客户端"保留这段前缀 N 秒"的声明此前无消费者。新增 `CacheDeclarationTable`（锁保护 OrderedDict 有界 LRU，`time.monotonic` 基准，TTL 双重钳制）+ `AsyncSchedulerClient` 后台 keeper 任务。

**命名与边界**：本阶段交付物是 **affinity TTL**——保留声明的账本与亲和生命周期（入账、保活、到期释放），**不是 KV 驻留保证**：keeper 只刷新路由表 LRU 与释放 pin，不改变引擎 block 的保留/驱逐策略；pin 存在时 KV 仍可能已被引擎驱逐，pin删除后 KV 也可能仍驻留。真实的块级 retain/offload/prefetch 需要引擎能力协商与完成反馈，属于 §4.6 预留钩子之后的后续能力（与 vLLM 上游 KvHintsEnvelope 的"只传递、不执行"定位一致）。验收口径见验证文档 §1。

- **入账**：仅显式携带 `ttl`/`ttl_s` 的声明入账（解析层新增服务端派生字段 `ttl_explicit` 区分"客户端要求了保留"与"解析层默认值 300"；不序列化进引擎payload）。三个主流 harness 均不发 `ttl_s`，该限定保证现网零行为影响。
- **到期释放**：sweep 取出到期声明后条件释放——pin 槽的 `renewed_at`（仅 record 更新、get 触碰不动）晚于本 worker 声明的 wall 入账时间，说明其他 worker 在声明之后重新分配/续期了该 pin（其声明更晚、可能更长），此时跳过释放并把管理权交给续期 worker 的 keeper，避免本地短 TTL 账本误删共享表上仍有效的绑定；释放动作按 `_SWEEP_RELEASE_BATCH`（64/轮）限量，集中到期分多轮消化，不长时间阻塞事件循环；惰性过期不丢事件——请求路径与 keeper 并发时，过期声明移入pending-release 队列（有界）。
- **保活防护**：对活跃声明逐个 `get(session_id, role)` 刷新亲和 LRU recency，不改淘汰算法本身，代价远离请求路径。
- **协同**：finalize/既有释放路径删声明并取消 pending-release（keeper 不二次释放）；容量驱逐只丢账本不入队（溢出降级为今日行为，不做客户端未要求的破坏性动作）；keeper 单轮故障被吞掉并告警，绝不影响请求路径。

### 4.8 共享亲和表实现加固（评审修复）

`session_affinity_shared.py` 的共享内存布局升级（含后续回合，当前 `MSAFF8`），修复多个评审发现的实现缺陷：

- **tombstone 删除**：线性探测表原先删除即清零槽位，截断探测链——与被删 key 起始槽相同的后续 key 全部不可达（评审 194527742 两会话碰撞复现）。删除改为 tombstone 标记（保留探测链，插入优先复用 tombstone 缩短链长）。
- **session 摘要标签**：槽位 session 区原存截断到 64 字节的原始 id，而 key 摘要按完整 id 计算——超长/多字节 id record 后 get/finalize 永远 miss（评审 194527795 复现）。改为存 `sha256(session_id)[:32]` hex 标签，任意 id 全程一致。
- **O(1) per-instance 计数**：balanced 放置的钉扎计数原先在请求路径全表 flock 扫描（65536 槽数十毫秒级）。文件头新增 per-(role, instance) 增量计数区（record/drop 同锁维护、attach 时全量对账修复漂移），`count_pins_by_instance` 变为 O(1) 读取；未知 role、或存在 id≥`_COUNTER_INSTANCES` 的 pin（每 role 溢出标记非零）时回退全表扫描，避免越界实例漏统计（PR #1196 评审）。
- **per-role revision（MSAFF8）**：文件头由单个 revision 扩展为 `MAGIC(8) | revisions[4 roles] u64 | counters...`，slot 布局保持 144 字节。revision 仅在该 role 的 pin 计数因新增、删除、换实例或跨实例驱逐实际变化时递增；同实例 hit/重录不递增，P/D 变更互不打断 candidate 提交。旧 `MSAFF7` magic 在 attach 时按既有布局升级路径自动重建。

### 4.9 agent_status 通道加固（评审修复）

- **跨 worker 终态**：PUB `agent_status` 扇出此前只驱动 pin 释放；worker 的状态机各自独立，A worker finalize 后 B worker 仍可接受 running，违反终态不可逆契约（评审 194528015）。现在扇出事件同时驱动各 worker 本地状态机（`agent_status_state_listener`，监听器故障只 WARN、不影响 pin 释放）；GET 仍只应答本进程记录（有界存储的设计限制不变）。
- **鉴权边界**：`agent_status_config.require_infer_auth`（默认 false，保持 harness 无鉴权头契约）为 true 时，`/agent-status` 从 api-key 与限流的 skip 集移除、继承推理面双门（评审 194528088）——finalize 可变更已知会话的亲和，推理端口超出可信网络时必须开启。

### 4.10 strict 信任门加固（评审修复）

- **热更新即时生效**：middleware 不再复制 enabled/tokens 快照，改为 live 读`RateLimitConfigHolder`，`_apply_config_changes` 同步刷新 holder 字段——禁用或轮转 token 后旧凭据立即失效（评审 194528148）。
- **凭据脱敏**：`X-Strict-Priority-Token` 加入 `filter_sensitive_headers`名单，DEBUG 头转储不再泄漏明文凭据（评审 194528212）。
- **数值容错**：hint 解析的全部数值入口统一 `_finite_int`（拒绝 `1e999` 类非有限数、捕获 OverflowError），嵌套 `prediction.next_action.tools[]` 的Pydantic 构造纳入异常边界——畸形可选 hint 保持 WARN + 丢弃，不使推理请求500（评审 194526933 / 194527501）。

### 4.11 统一调度策略插件与软 pin 再平衡

**统一插座与职责边界**：会话亲和、新 pin 放置和 endpoint 排序统一复用
`scheduler_config.policy_plugin` 与 Entry Point 组 `mindie_motor.scheduling_policies`，不再提供
`session_affinity_policy` 配置、独立亲和插座或源码路径加载。插件必须打包为 wheel 安装到 Inference
Worker 的 Python 环境；每角色创建独立子进程，构造参数仅来自 `options`，不允许隐式读取环境变量作为
配置通道。API v2 的 `EndpointSelectionPolicy.rank()` 保持兼容；API v3 的
`SchedulingPolicy.decide(selection) -> SchedulingDecision | None` 可同时返回：

| `SchedulingDecision` 字段 | 语义 |
| --- | --- |
| `placement: PlacementDecision \| None` | 提议新 pin 放置；`PlacementDecision` 仅包含 gated eligible 内的 `instance_id` 与可选 `endpoint_id`，`None` 使用 Motor 内置放置 |
| `migration: MigrationDecision \| None` | 提议把既有 own pin 迁移到其他 eligible 实例；`MigrationDecision` 仅包含 `instance_id`、`migration_cost`、`migration_benefit`，`None` 时可由 Motor 内置评分补位 |
| `ranked: tuple[RankedCandidate, ...] \| None` | 覆盖 endpoint 排序；`None` 使用角色配置的内置选点策略 |

三个字段彼此独立，未覆盖的能力继续走 Motor 内置路径；返回 `None` 或空 `SchedulingDecision()` 等价于全部
使用内置策略。`SelectionInput.affinity` 提供只读 `AffinityContext`，包含 `session_id`、
`parent_session_id`、`epoch`、`own_pin`/`parent_pin`、完整 `eligible_instance_ids`、门控后的
`placement_eligible_instance_ids`、`pin_counts`、`instance_active_tokens`、`request_active_tokens`、
`route_enabled`、`migration_allowed` 和 `hard_pin`。公共契约不再暴露 `pin_snapshot_revision` 与
`placement_seq`；二者只保留在 Motor 内部 `AffinitySnapshot` 中用于 revision 条件提交和并发 burst 轮转。

插件不再返回 `pin`、`outcome=hit/parent/fresh/stale/epoch/migrate/none`、`drop_own` 或 `expected_own`。
亲和命中、父会话传播、stale/epoch 推导及失效 pin 清理全部由 Motor 根据权威 pin 表决定。插件只能提交
`placement` 或 `migration` 意图，不得修改 pin 表、共享内存或迁移账本。

**契约校验与回退**：插件子进程按 Entry Point 名称精确匹配唯一入口，校验 API 版本（v2 `rank()` 或 v3
`decide()`）及同步方法。Motor 在父进程校验协议、候选 ID、重复/排除项、有限分数和输出结构；非法响应、
超时或异常会回收进程并按 `cooldown_seconds` 冷却，当前请求回退内置路径。`SessionAffinityRuntime` 按
Motor 状态复核决策语义：

- `placement.instance_id` 必须是非负非 bool 整数且位于 `placement_eligible_instance_ids`；`endpoint_id`
  必须是 `None` 或非负非 bool 整数。Motor 使用按 role 拆分的 pin revision 条件提交，可复用已兼容的并发 pin；
  revision 冲突或非法目标时，本次改用配置的内置放置/正常选点路径。
- `migration` 仅在 `migration_allowed=true` 且存在 own pin 时允许；目标必须与 own pin 不同且位于完整
  eligible，own pin 仍在 eligible，epoch 兼容，`request_active_tokens > 0`，`migration_cost` 有限且不小于
  `request_active_tokens`，`migration_benefit` 有限且大于 0。语义非法时只拒绝该字段，改由 Motor 内置评分
  补位；合法候选被准入层拒绝时保持原 pin，不再尝试内置迁移。
- `ranked` 规则保持不变；API v3 的 `ranked` 遇到 CAS 冲突后直接回退内置路径，不再次调用插件。

**策略、运行时与准入分层**：

| 模块 | 职责 |
| --- | --- |
| `scheduler/policy/api.py` | 公共、可序列化的 API v2/v3 DTO 与抽象类 |
| `scheduler/policy/affinity.py` | 纯 `balanced` 算法 `select_balanced_instance()` 与 `BuiltinAffinityPolicy` |
| `scheduler/policy/rebalance.py` | 纯迁移评分 `select_migration_target()`、`score_migration()`、`BuiltinRebalancePolicy` 与 `MigrationScore` |
| `scheduler/affinity/store.py` | `SessionAffinityStore` Protocol、`SessionPin` 与可复用判定 |
| `scheduler/affinity/runtime.py` | Motor 状态推导、插件语义校验、revision/CAS 提交与迁移编排；不导入 `scheduler/runtime/*` |
| `scheduler/runtime/pin_rebalance.py` | `RebalanceGuard`、角色/冷却/预算 sidecar 准入、指标及 `create_rebalance_guard_from_config()` |
| `scheduler/runtime/pin_rebalance_state.py` | 显式 `state_dir`/`shm_key` sidecar 文件与原子更新 |
| `scheduler/runtime/session_affinity.py`、`session_affinity_shared.py` | `SessionAffinityStore` 的进程内与共享内存实现 |

**内置软 pin 再平衡**：不加载 Boost 或其他插件时，只要设置 `MOTOR_SESSION_AFFINITY=1`，并在
`scheduler_config.session_affinity_rebalance` 中启用且配置正预算，Motor 即独立执行迁移评估。每个合法
非 pinned 目标计算：

```text
effective_cost = max(request_active_tokens, min_cost)
benefit(B)     = load_weight * (load(pin) - load(B) - skew_ratio * load(pin)) - effective_cost
```

只有最大 `benefit > 0` 才形成迁移候选，并列目标按内部 `placement_seq` 轮转；缺失负载按 0、负负载钳制为
0。`BuiltinRebalancePolicy.evaluate()` 返回 `MigrationScore(valid, target_instance_id, benefit, cost)`，
仅 `should_migrate=true` 时进入 `RebalanceGuard.admit_migration()`。插件通过
`policy_plugin.options` 自行接收算法参数并返回 `MigrationDecision`，同样经过 Motor 校验和准入。

全部再平衡参数位于 `motor_coordinator_config.scheduler_config.session_affinity_rebalance`：

```json
{
  "motor_coordinator_config": {
    "scheduler_config": {
      "session_affinity_rebalance": {
        "enabled": true,
        "roles": ["prefill", "union"],
        "budget": 200000,
        "budget_window_s": 10,
        "cooldown_s": 30,
        "load_weight": 1.0,
        "min_cost": 0,
        "skew_ratio": 0.3,
        "state_dir": "/dev/shm"
      }
    }
  }
}
```

| 配置字段 | 默认值 | 校验与语义 |
| --- | --- | --- |
| `enabled` | `false` | 必须为 bool；为 `true` 时要求 `budget > 0` |
| `roles` | `["prefill", "union"]` | 非空、无重复，仅允许 `prefill/decode/union/encode` |
| `budget` | `0.0` | 非负有限数；启用时每角色每窗口累计 cost 上限，必须为有限正数；`0` 不是无限预算 |
| `budget_window_s` | `10.0` | 有限且 `> 0` |
| `cooldown_s` | `30.0` | 有限且 `>= 0`；`0` 关闭单会话冷却 |
| `load_weight` | `1.0` | 有限且 `>= 0`；内置评分负载差权重 |
| `min_cost` | `0.0` | 有限且 `>= 0`；内置评分最小迁移成本 |
| `skew_ratio` | `0.3` | 有限且 `>= 0`；相对 pinned 负载的滞回比例 |
| `state_dir` | `"/dev/shm"` | 非空、无首尾空白与 NUL 的绝对路径 |

配置对象中的未知字段、显式 `null` 等非对象值、bool 冒充数值或不满足上述边界的参数会在配置校验阶段报错，而不是在
运行期静默回退。旧再平衡环境变量已全部删除；`MOTOR_SESSION_AFFINITY_SHM_KEY` 仍作为共享亲和表及
sidecar 文件名 key。

`pin_rebalance_state.py` 在 `<STATE_DIR>/motor_session_affinity_rebalance_<SHM_KEY>_s65536_v2.bin`
维护跨 worker 账本，magic `MSRBL2` / layout v2，使用独占 `flock` 原子执行“冷却检查 → 预算预留 →
写冷却戳”。预算槽为 `(window_start_s, window_s, used)`，跨重启修改窗口大小会重置到当前窗口，避免
永久拒流；同一窗口内损坏的负/NaN `used` 返回 `degraded` fail-closed 并记录告警/失败计数，进入后续
窗口后自动重置预算槽并恢复；关闭 fd 或 I/O 失败返回 `degraded`。非法 cooldown 返回 `cooldown` 且不消耗
预算或写戳。内置迁移成本单位是 token；插件 `migration_cost` 单位由插件定义，Motor 只要求有限且不小于
`request_active_tokens`，预算窗口沿用同一单位。

**请求路径与回退**：own-pin 再平衡查询使用完整 eligible 集合；新 pin `place()` 使用 gated eligible。
`request_active_tokens` 在会话亲和或 API v3 插件参与时计算，单次请求复用一次 active-token 快照；Prefill/
Union 优先复用请求入口缓存的 `req_info.token_ids`；在外部亲和/API v3 工作负载计算路径中，Render 未开启时
才按需使用本地 tokenizer（优先 `kv_conductor_config.model_path`，未配置时采用唯一 `engine_config.model`）。
Render 开启但 `token_ids` 缺失时，该路径不触发本地 tokenizer 加载，直接回退非零长度启发值。进入亲和/插件路径的请求把同一 workload
用于分配记账；未进入该路径时 `round_robin` 仍保持零 demand。`domain/request_workload.py` 只定义
`RequestTokenizer` Protocol 并通过可选 `tokenizer_factory` 接收 tokenizer，不再反向 import
`policy.kv_cache_affinity.TokenizerManager`；本地 tokenizer factory 由 `AsyncSchedulerClient` 在 Render
关闭时懒加载注入。

API v3 的 `ranked` 在 CAS 冲突后不再重调插件，直接回退内置路径；`placement` 基于内部 revision 条件提交，
冲突后直接走内置放置/正常选点路径。迁移目标失败时 `_fallback_to_own_pin` 透传 pin fallback 权限，形成
`migration -> own pin -> policy` 有界两跳；`drop_session_if_instance()` 返回是否跳过后续亲和解析：
pin 不存在/本次删除/并发后仍指向失败实例时为真，pin 已并发重绑其他实例时为假并重新解析。受
`SchedulingConstraint` 钉扎的请求与 KV manage 请求通过 `hard_pin=true` 保持硬 pin：own pin 解析绕过负载
门槛，且 `migration_allowed=false`；新 pin 放置仍使用门控后的 `placement_eligible_instance_ids`。

**指标**：Worker metaserver 的 `motor_policy_*` 暴露统一策略子进程的加载、调用、异常、超时、回退原因与
耗时；`motor_session_affinity_rebalance_total{role,result}`、`..._target_total{role,instance_id}` 记录
内置或插件迁移的准入结果与准入目标；准入结果取值为 `migrate`、`cooldown`、`budget`、`disabled`、
`degraded`，无迁移候选或收益不正时不会调用准入层。`motor_session_affinity_rebalance_cost` 为标准累计
histogram（`_bucket{role,le}`、`_sum`、`_count`），bucket 为
256/1024/4096/16384/65536/+Inf，仅准入结果为 `migrate` 时记录预估成本。旧的 `motor_affinity_policy_*`
指标已随独立插座删除；目标分配失败并回退时，已准入的 target/cost 样本不回滚。

### 4.12 主流 harness 原生 session 身份接入（第一批）

`domain/session_identity.py` 负责从原生协议字段提取一个完整的 `NativeSessionIdentity(session_id,
parent_session_id, source)`，`parse_agent_hint()` 在显式 body / `X-Agent-Hint` 未提供身份时消费该结果，
并记录 `AgentHintInfo.session_source`。支持范围：

| 来源 | 请求字段 | `session_source` |
| --- | --- | --- |
| Claude Code | 根：`x-claude-code-session-id`；子 agent：`x-claude-code-agent-id`；父：`x-claude-code-parent-agent-id` | `claude_code` |
| Codex | 会话：`thread-id`；父线程：`x-codex-parent-thread-id` | `codex` |
| DSH | `x-deepseek-harness-session-id` | `dsh` |
| OpenCode / legacy 兼容 | `x-session-id`；父会话：`x-parent-session-id` | `opencode` |
| `/v1/responses` body | `conversation_params.conversation_id` | `responses_conversation` |
| `/v1/responses` body 兜底 | `client_metadata.thread_id` > `client_metadata.session_id` | `responses_client_metadata` |
| 显式请求体 / `X-Agent-Hint` | `agent_hint.session_id` / `session.session_id` | `agent_hint` / `x-agent-hint` |
| legacy 父头兜底 | 仅当未选中原生身份时读取 `x-parent-session-id` | `x-parent-session-id` |

约束与边界：

- Claude 根会话（无 `x-claude-code-agent-id`，或 agent-id 与 root 相同）忽略 `x-claude-code-parent-agent-id`；
  Claude 子 agent 未携带 parent 头时回退 root 作为 parent。Codex/OpenCode 的 parent 头按协议直接生效；
  DSH 第一批只解析会话 ID，不引入 epoch 语义（`x-deepseek-harness-compact` 等后续再评估）。
- 原生根会话不会与通用 `x-parent-session-id` 混用；OpenCode 场景下 `x-session-id + x-parent-session-id`
  作为同一原生来源正常解析。显式 body/`X-Agent-Hint` 与通用 parent 头同时存在时，保留既有 per-field 回退语义。
- `/v1/responses` body 字段仅在精确路由 `v1/responses` 下解析（`validate_and_sanitize_path()` 已去掉前导 `/`），
  其他路径即使出现同名字段也忽略。Responses 的 `conversation_id` 优先于原生请求头，原生请求头优先于
  `client_metadata`。
- 长度/非法值校验同样覆盖既有 legacy body、`X-Agent-Hint` 和 `x-session-id` 来源：此前任意非空字符串均
  可入表，升级后超长或含控制字符的 ID 会被视为无身份（WARN + passthrough，不建 pin）。客户端需自行将
  session ID 控制在 256 UTF-8 字节内。
- 原生字段只影响 Motor 调度；`req_data` 不新增 `agent_hint`，也不改写原始请求 body。入口 dispatch 在解析
  成功后记录 `session identity resolved req_id=... session_id=... parent_session_id=... session_source=...`。
- 第一批不改变 `X-Agent-Hint` 协议边界、优先级、epoch、TTL 或再平衡逻辑；原生身份解析到
  `AgentHintInfo.session_id/parent_session_id` 后复用既有亲和调度全链路。

## 5. 配置与开关

### 5.1 user_config 新增段（均有默认值，缺省=关闭=零行为变化）

| 配置项 | 字段 | 默认 | 说明 |
| --- | --- | --- | --- |
| rate_limit_config.priority_reserve_ratio | float | 0.0 | 限流预留比例 [0, 0.9] |
| scheduler_config.priority_load_threshold | int | 0 | 软负载评分门槛，0=关闭 |
| scheduler_config.priority_admission_level | int | 3 | 优先级 ≥ 该值豁免门槛/穿透预留 |
| strict_priority_config.enabled | bool | false | 信任门开关（开时 tokens 必须非空） |
| strict_priority_config.tokens | list[str] | [] | bootstrap 信任 token |
| agent_status_config.enabled | bool | false | `/agent-status` 端点 + 状态机（启动时生效） |
| agent_status_config.session_ttl_s | int | 3600 | 会话记录 TTL（>0） |
| agent_status_config.max_sessions | int | 65536 | 有界存储上限（>0） |
| agent_status_config.require_infer_auth | bool | false | true 时 `/agent-status` 继承推理面 API-key 与限流门 |
| scheduler_config.policy_plugin | list[object] | `[]` | 统一调度策略插件；API v3 `decide()` 可局部覆盖 placement/migration/ranked，兼容 v2 `rank()`；无插件时内置亲和与再平衡完整可用 |
| scheduler_config.session_affinity_rebalance | object | 见 §4.11 | 软 pin 再平衡配置，包含 `enabled/roles/budget/budget_window_s/cooldown_s/load_weight/min_cost/skew_ratio/state_dir` 9 项，启动时校验 |

### 5.2 环境变量（跟随 session affinity 的 env 家族模式）

| 环境变量 | 含义 | 默认 |
| --- | --- | --- |
| `MOTOR_SESSION_AFFINITY` | 会话亲和总开关 | 关 |
| `MOTOR_SESSION_AFFINITY_MAX` | 亲和表 LRU 容量上限 | 65536 |
| `MOTOR_SESSION_AFFINITY_SHARED` | 亲和表共享内存化（跨 worker/重启） | 关 |
| `MOTOR_SESSION_AFFINITY_PLACEMENT` | fresh 放置策略（`policy`/`balanced`） | policy |
| `MOTOR_SESSION_AFFINITY_ROUTE` | 命中 pin 时是否按亲和路由；`0` 仅记录 pin 位置 | 开 |
| `MOTOR_SESSION_AFFINITY_SHM_KEY` | 共享亲和表及再平衡 sidecar 文件 key | `default` |
| `MOTOR_CACHE_CONTROL_LIFECYCLE` | 声明生命周期总开关 | 关 |
| `MOTOR_CACHE_CONTROL_MAX` | 声明表容量 | 65536 |
| `MOTOR_CACHE_CONTROL_TTL_MAX_S` | TTL 上限钳制 | 3600 |
| `MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S` | keeper 周期（下限 1s） | 5 |

## 6. 失败模型与信任边界

- **解析层**：畸形 hint WARN + 丢弃，永不使请求失败（三条通道一致）。
- **调度层**：亲和/门槛/放置全部遵循"可用性优先"——eligible 为空回退常规路径。
- **信任边界**：`strict_priority` 配置式 token；`/agent-status` 无鉴权可写内容 = 会话状态记录（有界）+ finalize 触发的 pin 清理（影响=缓存亲和扰动，与带内自报 hint 同级），恶意滥用不可能使请求失败；安全加固随后续鉴权能力对齐。
- **事件通道**：ZMQ PUB 不排队可能漏收，pin/状态残留由 TTL/LRU/stale 兜底。
- **资源边界**：状态机与声明表均 LRU 有界，pending-release 队列有界。

## 7. 测试与验证

单元与集成测试覆盖：协议解析（spec/legacy/畸形输入）、亲和角色隔离/epoch/parent/LRU 边界、统一策略 API v2/v3 加载/局部覆盖/校验/回退/冷却、Motor 状态推导与清理、per-role revision、`placement/migration/ranked` 契约、`policy/affinity.py` balanced 放置与 burst 确定性、`policy/rebalance.py` 评分与 `MigrationScore`、`RebalanceGuard` budget/cooldown/sidecar、9 项配置与非法值校验、load gate 与 demand 时机、`request_workload` 注入 tokenizer、限流预留语义与热更新、门槛过滤与兜底、信任门剥离、状态机迁移契约、finalize 跨进程释放、声明入账/到期释放/保活协同。测试清单与执行记录见 [Agent Hint 验证记录](agent_hint_verification.md)。
第一批原生身份另覆盖 Claude/Codex/DSH/OpenCode 根与子会话、`/v1/responses` body/header/metadata 优先级、
原生根不混用通用 parent、长度/控制字符淘汰、`session_source` 日志与引擎 body 不污染。
