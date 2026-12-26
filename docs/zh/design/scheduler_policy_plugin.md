# Coordinator 自定义调度策略插件设计

## 背景与目标

MindIE Motor 提供轮询、负载均衡、KV 亲和和动态分桶等内置选点策略。用户需要自定义算法时，修改 Motor 核心代码会增加交付和升级成本。

本设计复用已有 `policy_plugin` 插座，通过独立插件扩展角色内的新 pin 放置、已有 pin 迁移和 endpoint 排序，目标如下：

- **独立交付**：将算法打包为 Python wheel，通过配置启用，无需修改 Motor 源码。
- **按角色配置**：Prefill、Decode、Union 和 Encode 可分别使用插件或内置策略。
- **统一插座**：复用现有 `mindie_motor.scheduling_policies` Entry Point 与 `policy_plugin` 配置，不新增独立亲和插件插座。
- **局部覆盖**：API v3 插件可分别覆盖 `placement`、`migration`、`ranked`；会话亲和状态仍由 Motor 内部推导，未覆盖的能力使用 Motor 内置实现。
- **故障回退**：插件异常、超时、繁忙或决策被拒绝时，当前请求回退到对应的内置策略。
- **保持核心约束**：Motor 继续负责 pin 表、共享内存、候选过滤、CAS 提交、迁移准入、负载记账与释放。
- **便于观测**：通过 Worker 日志和指标查看插件加载、调用与回退情况。

不加载插件时，Motor 内置会话亲和、fresh 放置和软 pin 再平衡完整可用；MindAgent-Boost 等插件是可选增强/备份，不是功能前提。插件仅对 Router 已确定角色的候选池决策，不负责混部与 PD 分离之间的拓扑选择。受 `SchedulingConstraint` 钉扎的请求、精度探针和 KV manage 请求保持硬约束，不参与迁移。

## 设计概述

### 架构与职责

```mermaid
flowchart TD
    R[Router 确定角色] --> C[Inference Worker：过滤候选并构造快照]
    C -->|角色配置了客户插件| P[按角色选择 PolicyRunner]
    P --> S[客户插件子进程<br/>API v3 decide / API v2 rank]
    C --> A[Motor 内置亲和 / 放置 / 再平衡<br/>缺失或被拒绝的能力]
    C -->|未配置客户插件| B[内置 endpoint 策略]
    S -->|placement / migration / ranked| C
    A --> C
    B --> C
    C --> M[Rust SHM：CAS 分配与负载记账]
    C --> E[转发请求并在完成后释放负载]
    P --> O[Worker metaserver：插件指标]
```

| 组件 | 职责 |
|------|------|
| Router | 确定请求的拓扑和角色。 |
| Inference Worker | 过滤候选、构造快照、调用插件、合并 Motor 内置能力，并执行结果校验、分配和释放。 |
| SessionAffinityRuntime | Motor 内置亲和状态推导、pin 生命周期、放置/迁移决策校验与条件写回；只依赖 `policy/*` 与 `affinity/store.py`，不反向依赖 `runtime/*`。 |
| `policy/affinity.py` / `policy/rebalance.py` | 纯算法层：`BuiltinAffinityPolicy` 负责 balanced 放置，`BuiltinRebalancePolicy` / `MigrationScore` 负责内置迁移评分。 |
| `affinity/store.py` | `SessionAffinityStore` Protocol；进程内表与共享内存表统一实现该协议，runtime 直接调用协议方法，不再用 `getattr` 探测能力。 |
| `runtime/pin_rebalance.py` | 通用迁移准入层：`RebalanceGuard` 只负责角色白名单、会话冷却、角色预算 sidecar 与指标；`create_rebalance_guard_from_config()` 从配置组装。 |
| 内置 endpoint 策略注册表 | 按角色配置的策略名解析进程内 endpoint 选点策略。 |
| PolicyRunner | 管理对应角色的客户插件进程、调用、超时、冷却和指标。 |
| 客户插件子进程 | 接收请求、候选和亲和快照，返回 API v3 局部决策或 API v2 排序。 |
| Rust SHM | 保存负载与成员状态，通过 CAS 完成原子分配。 |
| Worker metaserver | 暴露该 Worker 的插件指标。 |

每个 Worker 按配置了客户插件的角色分别创建 Runner 和子进程，最多四个。即使多个角色使用同一个插件名，也不共享进程、锁、冷却状态或插件对象。Mgmt 和 Obs 不加载客户插件。

子进程与 Worker 使用相同的 Python 环境和系统权限。进程隔离用于回收故障插件，不是安全沙箱；当前进程回收依赖 POSIX。

### 内置选点插件

Worker 内置注册表按策略名提供 `round_robin`、`load_balance`、`kv_cache_affinity` 和 `dynamic_bucket` 四个进程内插件。`prefill_scheduler_type` 和 `decode_scheduler_type` 选择对应角色的默认插件，使用原配置即可。客户插件可通过 Entry Point 独立安装，在 Worker 的子进程中运行。客户插件不可用时，Worker 调用相应角色的内置插件。

内置插件实现 `BuiltinEndpointPolicy`。Worker 调用 `rank()` 获取建议候选和实际执行排序的策略名，再由该策略的 `prepare_candidates()` 组装 CAS 候选。负载需求按该角色**配置的**内置策略计算，因而内置策略之间的降级也保留原有记账语义。候选过滤、pin、CAS 提交和释放由核心执行。内置插件随 Motor 交付，无需额外安装 wheel。

| 内置插件 | 候选与回退 |
|----------|-----------|
| `round_robin` | 使用 Worker 的角色轮询计数和起始偏移选择实例，再选择 endpoint。 |
| `load_balance` | 复用现有负载打分与 Decode KV 用量惩罚，缺少候选时回退轮询。 |
| `kv_cache_affinity` | 保留 Conductor 查询、命中率门槛及 CAS 所需的命中信息。无法按亲和选点时回退负载均衡。 |
| `dynamic_bucket` | 按请求长度选择桶，将桶内候选交给核心按实时负载重选，无法分桶时回退负载均衡。 |

### 客户插件接口

API v3 插件继承 `SchedulingPolicy`，声明 `api_version = 3`，实现同步 `decide(selection)`，返回
`SchedulingDecision | None`。API v2 的 `EndpointSelectionPolicy.rank(selection)` 保持兼容，
`LoadBalancingPolicy` 仍是 `EndpointSelectionPolicy` 的兼容别名。构造参数 `options` 只来自配置，
不通过环境变量隐式读取。

#### API v3 输入与决策

| 输入或输出 | 主要内容 |
|------------|----------|
| `SelectionInput.request` | 请求 ID、角色、模型、prompt/max output token 数及可选 user/session 元数据。 |
| `SelectionInput.candidates` | 候选 ID、endpoint 与实例负载、地址、引擎类型及可用的 KV 缓存使用率。 |
| `SelectionInput.excluded` / `attempt` | 已排除的候选 ID，以及从 0 开始的本次选点次数。 |
| `SelectionInput.affinity` | Motor 提供的 `AffinityContext`；未启用会话亲和时为 `None`。 |
| `SchedulingDecision.placement` | 可选的 `PlacementDecision(instance_id, endpoint_id=None)`，为新 pin 提议目标实例；`None` 使用 Motor 内置放置。 |
| `SchedulingDecision.migration` | 可选的 `MigrationDecision(instance_id, migration_cost, migration_benefit)`，为已有 own pin 提议迁移目标；`None` 使用 Motor 内置评分。 |
| `SchedulingDecision.ranked` | 可选的 `RankedCandidate` 元组，覆盖 endpoint 排序；`None` 使用角色内置选点策略。 |

`AffinityContext` 是只读快照，包含 `session_id`/`parent_session_id`/`epoch`、`own_pin`/`parent_pin`、
完整 `eligible_instance_ids` 与门控后 `placement_eligible_instance_ids`、`pin_counts`、
`instance_active_tokens`、`request_active_tokens`、`route_enabled`、`migration_allowed` 与 `hard_pin`。
`PinSnapshot` 包含 `instance_id`、`endpoint_id`、`epoch`。revision 与 `placement_seq` 是 Motor 内部乐观提交
元数据，不暴露给插件。
`hard_pin=true` 表示 `SchedulingConstraint` 或 KV manage 硬 pin：own pin 不受负载门槛过滤且禁止迁移，
新 pin 放置仍只使用 `placement_eligible_instance_ids`。

三个决策字段彼此独立。返回 `None`、空 `SchedulingDecision()` 或全部字段为 `None` 表示使用全部内置能力；
仅返回其中一个字段时，其余能力继续使用 Motor 内置路径。因此插件可以只做 endpoint 排序、只提议新 pin
放置、只提议迁移，或组合其中多项。插件不返回 `hit/parent/fresh/stale/epoch/migrate/none`、`drop_own`
或 `expected_own`；own/parent 命中、epoch/stale 失效、删除旧 pin、是否需要新放置全部由 Motor 根据权威状态
内部推导。

`PlacementDecision` 只在新 pin 放置阶段生效，字段仅包含 `instance_id` 与可选 `endpoint_id`：

- `instance_id` 必须是非负、非 bool 整数，且位于 `placement_eligible_instance_ids`；`endpoint_id` 必须是非负、
  非 bool 整数或 `None`。
- Motor 在内部快照中记录 per-role pin revision，并以 `record_if_revision_or_reuse` 条件提交候选。若并发
  期间已出现兼容 pin，则复用该 pin；无兼容 pin 且 revision 冲突时不会循环重试，直接回退 Motor 内置放置：
  `MOTOR_SESSION_AFFINITY_PLACEMENT=balanced` 时按“钉扎数 → active tokens → `placement_seq`”三元组均衡，
  否则沿用角色常规选点策略。
- 分配完成后，`record_after_allocation()` 按实际提交或复用的 pin 做条件写回，避免并发 epoch 更新或
  finalize 后覆盖更新的绑定。

`MigrationDecision` 只在 Motor 推导出 own pin 命中且 `affinity.migration_allowed=true` 时生效：

- `instance_id` 必须是非负、非 bool 整数，不同于 own pin 且位于完整 `eligible_instance_ids`；own pin 仍在
  eligible 且 epoch 匹配。
- `request_active_tokens` 必须为正数；`migration_cost` 必须有限且不小于 `request_active_tokens`，
  `migration_benefit` 必须有限且大于 0。
- 只有 `session_affinity_rebalance.enabled=true`、当前角色位于 `roles` 且请求未被硬 pin/manage 禁止迁移时，
  Motor 才设置 `migration_allowed=true`；语义校验通过后交给 `RebalanceGuard.admit_migration()`，原子检查
  会话冷却、角色预算和 sidecar。语义非法时记录 WARNING 并回退内置能力；因 `cooldown`/`budget`/`degraded`
  拒绝时保持 own pin，不会在同一请求内再次尝试其他迁移目标。

`RankedCandidate` 列表必须非空、ID 来自本次候选、不重复且不属于 `excluded`，`score` 必须是有限数值。
Motor 只使用首项，并在 CAS 冲突后对 API v3 直接回退内置路径；API v2 则会刷新快照后重新调用插件，最多
三次。

#### API v2 兼容

`EndpointSelectionPolicy.rank()` 只覆盖 endpoint 排序。使用 API v2 插件时，Motor 内置会话亲和、fresh
放置和软 pin 再平衡仍按原路径执行。API v3 的 `placement`/`migration` 需要 `MOTOR_SESSION_AFFINITY=1`
且请求携带会话或父会话标识；未启用会话亲和时 `selection.affinity=None`、`migration_allowed=false`，
插件仍可返回 `ranked`。

候选和亲和数据均为快照，不提供可写 SHM 句柄；`node_address` 是 endpoint IP，不一定代表物理宿主机。
user/session 是请求元数据，不是认证身份。插件私有状态不会跨 Worker、角色或进程重启共享。

内置和客户策略共用角色候选池上的引擎类型、dispatch 能力及优先级准入过滤。IPC 快照还会排除熔断实例、
被阻塞或已失效的共享内存槽位和本轮排除项，核心在提交前再次验证候选。

### 通信协议

Worker 与客户插件子进程通过 stdin/stdout 传输 JSON 行协议（JSON Lines，每条消息为单行 JSON 对象），单条消息上限为 1 MiB（1048576 字节），且禁用 `NaN`/`Infinity` 等非标准 JSON 常量。

为防止插件代码或第三方库打印内容污染协议流，启动子进程时会先保留协议管道句柄，再将插件进程 Python 的 `sys.stdout` 重定向至 `sys.stderr`。输入消息超限或无法序列化为合法 JSON 时在父进程侧直接回退（`invalid_input`），不中断插件进程；响应超限、格式非法或读取到不完整行时按插件故障处理并回收进程。

### 配置与加载

在 `motor_coordinator_config.scheduler_config` 下使用 `policy_plugin` 列表配置插件。每项通过
`mindie_motor.scheduling_policies` Entry Point 名称匹配已安装的插件，并指定一个或多个角色。该配置同时
承载 API v3 的放置/迁移/排序覆盖和 API v2 的排序插件，不再存在独立 `session_affinity_policy` 配置。

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `role` | 必填 | 非空数组，可选 `prefill`、`decode`、`union`、`encode`。每个角色只能出现一次。 |
| `name` | 必填 | 非空 Entry Point 名称，最多 128 个字符，必须精确匹配。 |
| `options` | `{}` | 可 JSON 序列化的插件参数，不允许 NaN 或 Infinity；插件的算法参数统一从此处传入。 |
| `timeout_ms` | `50` | 单次 `decide()`/`rank()` 消息交换的等待预算，范围 1–60000 毫秒。 |
| `startup_timeout_ms` | `5000` | 启动握手的等待预算，范围 1–60000 毫秒。 |
| `cooldown_seconds` | `30` | 插件故障后的恢复冷却时间，至少 1 秒。 |

调用预算不包含所有进程创建、编解码和回收开销，也不是请求端到端耗时的硬时限。Union 和 Encode 必须显式
配置，不继承 Prefill 插件。

#### 会话亲和与再平衡配置

软 pin 再平衡的全部 9 项参数统一位于
`motor_coordinator_config.scheduler_config.session_affinity_rebalance`，不再从环境变量读取；配置在启动时
校验并下发给 Inference Worker，修改后需重启。

| 字段 | 默认值 | 校验与说明 |
|------|--------|------------|
| `enabled` | `false` | 布尔开关；开启时要求 `budget > 0`。 |
| `roles` | `["prefill", "union"]` | 非空、无重复的角色数组，可选 `prefill`、`decode`、`union`、`encode`。 |
| `budget` | `0.0` | 每角色、每预算窗口允许的累计 `migration_cost` 上限；必须为有限非负数，关闭时为 `0`，开启时必须为正数，`0` 不等同无限预算。 |
| `budget_window_s` | `10.0` | 预算窗口长度（秒），有限且 `> 0`。 |
| `cooldown_s` | `30.0` | 同一 `(session_id, role)` 两次迁移的最小间隔（秒），有限且 `>= 0`；`0` 关闭单会话冷却。 |
| `load_weight` | `1.0` | 内置迁移评分中实例负载差的权重，有限且 `>= 0`。 |
| `min_cost` | `0.0` | 内置迁移评分的最小成本下限，有限且 `>= 0`。 |
| `skew_ratio` | `0.3` | 内置迁移评分相对 pinned 实例负载的滞回比例，有限且 `>= 0`。 |
| `state_dir` | `/dev/shm` | 跨 Worker 预算/冷却 sidecar 的绝对目录路径；非空、不得含首尾空白或 NUL，目录需存在且可写，否则 sidecar 不可用并按 `degraded` fail-closed。 |

未知字段、非法类型、`NaN`/`Infinity`、空角色列表、重复角色和越界值均会在配置校验阶段报错。示例：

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

`load_weight`、`min_cost` 与 `skew_ratio` 只供 `policy/rebalance.py` 中的
`BuiltinRebalancePolicy` 使用；`runtime/pin_rebalance.py` 通过
`create_rebalance_guard_from_config()` 只提取 `enabled`、角色白名单、冷却、预算窗口/上限以及
`state_dir`/`shm_key` 用于构造准入层和 sidecar，不保存评分参数；sidecar 文件名仍以
`MOTOR_SESSION_AFFINITY_SHM_KEY` 作为 key。插件自行通过 `policy_plugin[].options` 接收算法参数，并在
`MigrationDecision` 中给出 cost/benefit。

内置迁移对当前 pinned 实例 `A` 与每个合法非 pinned 目标 `B` 计算：

```text
effective_cost = max(request_active_tokens, min_cost)
benefit(B)     = load_weight * (load(A) - load(B) - skew_ratio * load(A)) - effective_cost
```

仅当 `MigrationScore.valid && benefit > 0` 时才尝试迁移；并列目标按内部 `placement_seq` 轮转，缺失负载按
`0`、负负载钳制为 `0`。`MigrationScore` 是 `policy/rebalance.py` 的纯评分结果，不承担预算、冷却或 sidecar。

会话亲和本身继续由以下环境变量控制（与再平衡配置互不替代）：

| 环境变量 | 说明 |
|----------|------|
| `MOTOR_SESSION_AFFINITY` | 会话亲和总开关，设为 `1` 才启用亲和、内置再平衡与插件 `AffinityContext`。 |
| `MOTOR_SESSION_AFFINITY_SHARED` | 设为 `1` 时使用 `/dev/shm` 共享亲和表；不可用时回退进程内表。 |
| `MOTOR_SESSION_AFFINITY_PLACEMENT` | Motor 内置新 pin 放置模式：`policy`（默认）或 `balanced`；不影响插件返回的合法 `PlacementDecision`。 |
| `MOTOR_SESSION_AFFINITY_ROUTE` | 设为 `0`/`false` 时只记录 pin、不按 pin 路由。 |
| `MOTOR_SESSION_AFFINITY_SHM_KEY` | 共享亲和表键，同时作为再平衡 sidecar 文件名 key。 |
| `MOTOR_SESSION_AFFINITY_MAX` | 亲和表容量上限，默认 `65536`。 |

未配置 `policy_plugin` 或设置为 `[]` 时，不加载客户插件、不创建客户插件子进程；Motor 内置会话亲和、
`BuiltinAffinityPolicy` 放置、`BuiltinRebalancePolicy` 评分和 `RebalanceGuard` 准入完整运行。
`null`、未知字段、重复角色或非法预算会导致配置校验报错。插件只支持已安装的 wheel Entry Point，不支持
源码路径加载。修改插件包或配置后，需重启相关 Worker。

## 关键流程

### 1. 插件加载

1. 用户将插件 wheel 安装到 Inference Worker 使用的 Python 环境，并配置插件名称和角色。
2. Worker 启动时，按角色创建 Runner，并并发启动各插件子进程。
3. 子进程按名称查找唯一 Entry Point，校验其为 `EndpointSelectionPolicy`（API v2，同步 `rank()`）或
   `SchedulingPolicy`（API v3，同步 `decide()`），并用配置中的 `options` 构造插件。
4. 子进程回传 `ready` 与 `api_version`；加载失败的角色使用内置策略，并在冷却后尝试恢复。

### 2. 请求决策与分配

1. Router 确定请求角色；Worker 过滤不符合角色、引擎能力、优先级门槛和熔断条件的候选。
2. 角色配置可用 API v3 插件时，Worker 构造一次候选与 `AffinityContext` 快照，在亲和/插件调度路径上调用
   一次 `decide()`；即使已有 own pin 也会调用，以便插件可提议 `migration`。API v2 插件只在未命中有效
   pin、进入 endpoint 选点路径时调用 `rank()`。显式固定目标分配或禁用插件的内部重试不调用插件。
3. Worker 接收 `placement`、`migration`、`ranked` 中实际返回的字段。缺失字段、返回 `None` 或全部字段为
   `None` 时，对应能力使用 Motor 内置路径。
4. Motor 根据 own/parent pin、epoch、eligible 集合和路由开关内部推导 `hit/parent/fresh/stale/epoch/none`
   及清理动作；随后校验 `placement` 的 gated eligible 与 revision、`migration` 的状态/成本/收益，并把
   通过校验的迁移交给 `RebalanceGuard` 准入。`ranked` 首项须再次匹配候选 generation；CAS 使用决策快照
   中的负载作为预期值。
5. 分配成功后转发请求，并按实际实例/endpoint 条件写回 pin；请求完成时，核心按已提交的负载释放资源。

```mermaid
flowchart TD
    A[确定角色并过滤候选] --> B{角色有可用 API v3 插件?}
    B -->|是| C[构造候选与 AffinityContext 并调用 decide]
    B -->|否| D[Motor 内置亲和 / 放置 / 再平衡 / 选点]
    C --> E{返回字段}
    E -->|placement / migration / ranked| F[Motor 推导状态并校验决策]
    E -->|缺失字段或 None| D
    F --> G{候选 generation 与 CAS 成功?}
    G -->|是| H[转发请求]
    G -->|ranked 冲突| D
    G -->|placement revision 冲突| D
    G -->|插件故障 / 繁忙 / 超时| D
    D --> H
    H --> I[按实际 pin 条件写回]
    I --> J[请求完成后释放负载]
```

CAS 使用插件决策时的负载快照，避免等待插件期间负载变化导致旧排序被误提交。API v3 的 `ranked` 在 CAS
冲突后直接回退内置路径，不再次调用插件；API v2 在刷新快照后最多再调用两次（含首次共三次），成员
generation 变化或达到上限后回退内置策略。其他 CAS 错误沿用核心调度失败路径。

API v3 的 `PlacementDecision` 通过 per-role pin revision 条件提交；并发期间若出现可复用 pin 则返回复用结果，
否则 revision 冲突时当前请求直接切回 Motor 内置放置：`MOTOR_SESSION_AFFINITY_PLACEMENT=balanced` 时使用
`policy/affinity.py` 的三元组均衡，否则沿用该角色的常规 endpoint 策略，不再循环重试。负载增量始终由
Motor 计算并提交；内置 endpoint 策略沿用各自的计算规则。

请求负载统一由 `scheduler_client` 调用 `domain/request_workload.py` 的
`calculate_request_workload()` 计算，进入会话亲和/API v3 路径时把同一份 workload 用于
`request_active_tokens`、分配记账和迁移成本。在该外部亲和/API v3 工作负载计算路径中，Render 关闭时 scheduler
层向该函数注入惰性的本地 tokenizer factory；Render 开启时使用请求入口缓存的 `token_ids`，不会触发本地
tokenizer 加载，缺失时回退非零启发值。
`domain/request_workload.py` 只声明 `RequestTokenizer` Protocol 并通过 factory 注入，不再反向 import
`policy/kv_cache_affinity.py::TokenizerManager`。

### 3. 故障回退与恢复

| 场景 | 处理方式 |
|------|----------|
| 角色未配置插件 | 直接使用 Motor 内置会话亲和、再平衡和 endpoint 策略。 |
| 加载失败、协议/结构非法、调用异常或超时 | 回收插件进程，记录故障并进入冷却；当前请求使用内置策略。 |
| 插件返回 `None`、全部字段为 `None` 或缺少部分字段 | 缺失能力使用内置策略；返回 `None` 保留进程，不进入冷却。 |
| `placement`/`migration` 不满足 Motor 状态语义 | 记录 WARNING 并计为 `invalid_output` 回退；仅该能力改用内置决策，不因语义拒绝回收进程。 |
| 插件 `migration` 未获 `migration_allowed`，或被冷却、预算、sidecar 准入拒绝 | 保持 own pin；该请求不会再尝试其他迁移目标。 |
| API v3 `ranked` 遇到成员 generation 变化 | 仅放弃本次 `ranked`，其余 `placement`/`migration` 继续生效；插件不重复调用。 |
| API v3 `ranked` 遇到 CAS 冲突 | 当前请求回退内置路径，不重复调用插件。 |
| API v2 排序冲突或成员变化 | 刷新快照后最多再调用两次（含首次共三次）；达到上限后回退内置策略。 |
| `PlacementDecision` 的 per-role pin revision 冲突 | 当前请求直接切回内部放置：balanced 模式走三元组均衡，否则走角色常规选点；不循环重试。 |
| 当前角色插件繁忙或处于冷却期 | 本次请求立即回退，不等待插件；其他角色不受影响。每个 Worker 的每个角色只有一个在途调用。 |
| 冷却到期 | 后续请求触发后台恢复，重新加载该角色插件。 |
| 请求取消 | 取消继续向上传播。在途协议交换仍持有执行槽，读完后丢弃结果。交换超时按故障处理。 |
| Worker 关闭 | 回收在途插件进程和恢复任务；关闭打断在途调用时按 `unavailable` 记录回退，不计作插件错误或超时；关闭引起的加载中断不计入加载失败。 |
| 内置策略也无可用后端 | 沿用原调度失败路径。 |

Prefill、Union 和 Encode 使用 `prefill_scheduler_type` 作为默认和回退策略；Decode 使用 `decode_scheduler_type`。删除插件配置并重启 Worker 可恢复内置路径。

API v3 插件成功返回 `ranked` 时接管该角色本次 endpoint 排序，内置 KV 亲和和动态分桶仅在回退时执行；
客户插件 `ranked` 路径不发出内置 Conductor 亲和查询，`scheduled` 的 `matched` 和 `hit_rate` 为 `None`。
仅返回 `placement`/`migration` 时，后续 endpoint 排序仍按角色内置策略执行。软 pin 再平衡不依赖插件：
未配置插件、插件未返回合法 `migration`，或 `migration` 语义校验被拒绝时，Motor 仍可按
`scheduler_config.session_affinity_rebalance` 使用 `BuiltinRebalancePolicy` 评分。

### 4. 日志与指标

Worker 日志记录 `Scheduling plugin loaded ... api_version=3`、故障、回退和决策结果。API v3 的
`ranked` 成功选点时，`scheduled` 日志中的策略名为 `plugin:<name>`；内部推导的亲和结果与
`placement`/`migration` 决策在 `session affinity ...` 日志中记录，placement 行带
`placement=candidate|balanced affinity_policy=<name>`，迁移准入成功时记录
`session affinity rebalance admitted ...`。API v2
客户插件请求的 `plugin_attempt` 表示成功分配前的排序轮次，从 1 开始。`proposed` 保留首次选点，用于
比较最终选点是否改变；`fast_path` 仍是是否跳过内置实时负载重扫的布尔值。

Worker metaserver 的 `GET /metrics` 按 `{policy,role}` 暴露指标：

| 指标 | 含义 |
|------|------|
| `motor_policy_loads_total` / `motor_policy_load_errors_total` | 加载成功 / 失败次数。 |
| `motor_policy_calls_total` | 插件 `decide()`/`rank()` 调用次数；API v2 包含 CAS 重选，API v3 每次分配尝试至多一次。 |
| `motor_policy_errors_total` / `motor_policy_timeouts_total` | 调用错误 / 超时次数。 |
| `motor_policy_fallbacks_total` | 插件路径回退次数，不等同于请求失败次数。 |
| `motor_policy_fallbacks_by_reason_total` | 按 `reason` 标签细分回退：预定义原因（如 `busy`、`unavailable`、`cooldown`、`declined`、`invalid_output`、`timeout`、`plugin_error`、`membership_changed`、`cas_retry_limit` 等）正常导出；未知原因也会导出，并记录 `Unknown scheduling plugin fallback reason` WARNING 日志。 |
| `motor_policy_selection_seconds_sum/count` | 插件调用的累计耗时和次数。 |

Worker metaserver 还暴露 Motor 自有的 `motor_session_affinity_rebalance_total`、
`motor_session_affinity_rebalance_target_total` 与 `motor_session_affinity_rebalance_cost` 指标，用于观察
内置或插件迁移的准入结果、目标与预估成本；旧的 `motor_affinity_policy_*` 指标已删除。

指标属于各 Worker，Obs 不自动汇总。默认抓取端口为 `worker_metaserver_base_port + worker_index`；设置基准端口为 `0` 时关闭该抓取口。API v2 调用次数可能包含重选，不能直接作为请求数。

## 场景介绍

### 示例插件

[快速接入指南](../user_guide/features/inference_scheduling/scheduler_policy_plugin.md)中的 API v3 示例注册了
`mycompany.least_load`，`decide()` 只返回 `SchedulingDecision.ranked`，按以下公式从小到大排列候选：

```text
endpoint 负载 + instance_weight × 实例负载
```

同分时按实例 ID 和 endpoint ID 排序；未返回的 `placement` 与 `migration` 继续使用 Motor 内置能力。
按本契约适配后的外部插件可同时返回 `PlacementDecision`，并在 `affinity.migration_allowed=true` 时评估
`MigrationDecision`；会话命中、失效与清理状态仍由 Motor 推导。现有 Boost 插件仓库需单独按本契约适配，
不属于 Motor 内置能力的依赖。

### 配置示例

将插件安装到所有相关 Worker 的 Python 环境后，在已有 `user_config.json` 的 `motor_coordinator_config.scheduler_config` 中加入：

```json
{
  "policy_plugin": [
    {
      "role": ["prefill", "decode"],
      "name": "mycompany.least_load",
      "options": {"instance_weight": 0.05},
      "timeout_ms": 50
    }
  ]
}
```

此配置让 Prefill 和 Decode 复用配置，但两者分别运行独立插件进程。如需不同参数，可拆成两个配置项；混部场景需显式添加 `union`。配置并重启后，查看 Worker 的 `Scheduling plugin loaded ... api_version=3` 日志，再发送请求检查 `session affinity`/`scheduled` 日志和插件指标。

从编写、打包到部署验证的完整步骤见[自定义调度策略插件快速接入](../user_guide/features/inference_scheduling/scheduler_policy_plugin.md)。

### 旧单对象配置迁移

旧草案使用单对象和 `roles` 字段，需要改为列表和 `role` 数组：

```json
{
  "policy_plugin": [
    {"role": ["prefill", "union"], "name": "mycompany.least_load", "options": {"instance_weight": 0.05}}
  ]
}
```

禁用某角色时，从 `role` 数组移除该角色；数组为空时删除整个配置项。旧单对象格式会报迁移错误，不会自动转换。

### 常见使用场景

| 场景 | 配置或操作 | 预期 |
|------|------------|------|
| 不使用插件 | 省略 `policy_plugin` 或设为 `[]`。 | 不创建插件进程；Motor 内置会话亲和、软 pin 再平衡和 endpoint 策略完整运行。 |
| 只覆盖 endpoint 排序 | API v3 仅返回 `SchedulingDecision(ranked=...)`，或使用 API v2 `rank()`。 | 排序由插件接管，亲和、放置和再平衡仍走 Motor 内置路径。 |
| 只覆盖放置与迁移 | API v3 仅返回 `placement`/`migration`，`ranked=None`。 | 新 pin 目标与迁移候选采用插件决策；亲和状态仍由 Motor 推导，endpoint 排序按角色内置策略执行。 |
| 外部插件覆盖放置与迁移 | 安装实现本契约的插件，并在 `session_affinity_rebalance` 中启用和配置预算。 | 插件给出 `placement`/`migration`；Motor 推导亲和状态、校验语义并执行预算、冷却和条件写回。 |
| P/D 共用算法 | 在一项中设置 `role: ["prefill", "decode"]`。 | 两个角色使用相同配置，各自独立运行。 |
| P/D 使用不同参数 | 为 P、D 分别添加配置项，设置各自的 `name` 或 `options`。 | 各角色调用对应插件和参数。 |
| 某角色插件失败 | 检查该角色的日志与 `fallbacks` 指标。 | 故障角色回退，其他角色继续独立运行。 |
| 停用插件 | 删除相应角色配置并重启 Worker。 | 该角色恢复使用内置策略。 |

## 相关代码与验证

| 路径 | 作用 |
|------|------|
| `motor/config/coordinator.py` | 插件配置、角色校验及 `session_affinity_rebalance` 9 项配置。 |
| `motor/coordinator/scheduler/policy/api.py` | API v2/v3 插件接口、`AffinityContext`、`SchedulingDecision` 等数据结构。 |
| `motor/coordinator/scheduler/policy/affinity.py` | 纯 balanced 放置算法（`BuiltinAffinityPolicy`）。 |
| `motor/coordinator/scheduler/policy/rebalance.py` | 纯内置迁移评分（`BuiltinRebalancePolicy` / `MigrationScore`）。 |
| `motor/coordinator/scheduler/affinity/store.py` | `SessionAffinityStore` Protocol、`SessionPin` 与通用 pin 复用判断；进程内/共享表统一实现。 |
| `motor/coordinator/scheduler/affinity/runtime.py` | Motor 内部亲和状态推导、`placement`/`migration` 语义校验、revision 条件提交与写回。 |
| `motor/coordinator/scheduler/runtime/pin_rebalance.py` | `RebalanceGuard` 通用准入（角色/冷却/预算 sidecar/指标）与 `create_rebalance_guard_from_config()`。 |
| `motor/coordinator/scheduler/runtime/pin_rebalance_state.py` | 跨 Worker 的预算与冷却 sidecar 状态。 |
| `motor/coordinator/scheduler/runtime/builtin_endpoint_policy.py` | Worker 内置选点插件及注册表。 |
| `motor/coordinator/scheduler/policy/plugin_runner.py`、`plugin_worker.py` | 插件进程管理、加载、调用和结果校验。 |
| `motor/coordinator/scheduler/runtime/scheduler_client.py` | 角色路由、API v3 一次决策、候选快照与上下文组装、CAS 分配和回退。 |
| `motor/coordinator/domain/request_workload.py` | 策略无关的请求负载估算；tokenizer 通过 factory 注入，不反向 import policy 层。 |
| `tests/coordinator/scheduler/test_policy_plugin.py` | API v2 兼容、配置校验、故障隔离、分配和指标测试。 |
| `tests/coordinator/scheduler/test_policy_plugin_v3.py` | API v3 Entry Point、公共上下文、`placement`/`migration`/`ranked` 局部覆盖和 Motor 内置路径测试。 |
| `tests/coordinator/scheduler/affinity/test_runtime.py` | 状态推导、放置/迁移校验、revision 写回与回退测试。 |
| `tests/coordinator/scheduler/runtime/test_pin_rebalance.py` | 9 项配置校验、纯评分、admission 与 sidecar 测试。 |
| `tests/coordinator/scheduler/runtime/test_session_affinity.py`、`test_session_affinity_shared.py` | `SessionAffinityStore` 协议下的进程内/共享表行为、balanced 放置与 per-role revision。 |
| `tests/coordinator/scheduler/test_scheduler_connection_manager.py` | `policy_plugin` 与 `session_affinity_rebalance` 配置向 Worker 透传。 |
| `tests/coordinator/domain/test_request_workload.py` | 策略无关 workload 计算、tokenizer 注入与 Render 开启时的回退。 |

运行专项测试及调度、配置回归：

```bash
bash tests/run_tests.sh --serial tests/coordinator/scheduler/test_policy_plugin.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/test_policy_plugin_v3.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/affinity/test_runtime.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/runtime/test_pin_rebalance.py
bash tests/run_tests.sh --serial tests/coordinator/domain/test_request_workload.py
bash tests/run_tests.sh --serial tests/coordinator/scheduler/ tests/config/
```

上述单测与集成用例用于验证插件契约、状态推导、配置校验、故障隔离、分配释放及指标计数；本轮结果待实际执行后更新。原生用例需要可加载的 Rust SHM 库，使用 `/dev/shm` 的用例需要 Linux。

兼容性验收应覆盖：未配置插件时 Motor 内置亲和、balanced 放置、内置评分与准入完整运行；API v2 `rank()`
保持原契约；旧再平衡环境变量迁移到 `session_affinity_rebalance` 后默认关闭语义不变；P/D 独立配置、角色
故障隔离、显式 Union、指标以及进程回收。当前拆分后的端到端与集群结果需在本轮实跑后补充，不能用历史
基线记录替代。

相关设计：[Coordinator 调度热路径 Rust 重构](coordinator_scheduler_rust.md)、[KV Conductor](kv_conductor.md)、[熔断设计](circuit_breaker_design.md)。需求见 [Issue #844](https://gitcode.com/Ascend/MindIE-Motor/issues/844)。
