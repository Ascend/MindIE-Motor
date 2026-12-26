# Agent Hint会话亲和与调度

## 特性介绍

Agent Hint特性让Coordinator识别`X-Agent-Hint`会话提示，以及Claude Code、Codex、DSH、OpenCode等主流Agent框架通过原生字段携带的会话身份，把同一会话（及其派生子会话）的推理请求粘滞到同一实例以复用KV Cache、为并发新建会话做负载均衡放置、为高优先级请求提供准入预留，并在会话结束（finalize）时释放亲和绑定与缓存保留声明。

**收益**：

- 多轮对话、多 Agent 协作场景下同一会话/父子会话复用同一实例的 KV Cache，减少重复 prefill，降低 TTFT。
- 并发新建会话 burst 按“钉扎会话数 + 在途负载 + 单调计数”摊匀落点，避免请求在少数实例上聚集被粘滞放大。
- 服务过载时，高优先级请求仍能穿透限流预留、豁免软负载门槛，保障关键链路。
- 会话生命周期（running/tool/pause/suspend/finalize）可上报并驱动亲和 pin 的释放，长连接场景不再依赖 LRU 兜底。

该功能具有以下特点：

- 默认关闭：全部新行为由环境变量/配置段门控，不开启时基线调度行为零变化。
- 客户端依赖：仅使用会话亲和时，可直接使用主流 harness 的原生 session 字段；优先级、epoch、缓存保留与生命周期等扩展能力仍通过 `X-Agent-Hint`、`/agent-status` 或对应插件提供。
- 兼容性：畸形 hint 只记录 WARN 并丢弃，通常不会因 hint 解析失败而中断推理请求。
- 无额外依赖，可与其他特性共存；原生 session 身份只作用于 Coordinator 调度，不转换为请求体 `agent_hint`。

### 工作原理

```mermaid
flowchart LR
    REQ["推理请求"] --> MW["fastapi_middleware<br/>限流：优先级预留 / strict 旁路"]
    MW --> IS["inference_server<br/>解码 X-Agent-Hint"]
    IS --> SC["scheduler_client"]
    SC --> POL["policy_plugin API v3（可选）<br/>placement / migration / ranked 局部覆盖"]
    SC --> PIN["SessionAffinityRuntime.resolve<br/>Motor 推导 hit/parent/fresh/stale/epoch"]
    PIN --> RB["policy/rebalance.py 计算 MigrationScore<br/>RebalanceGuard 仅做冷却/预算准入"]
    SC --> BAL["place()<br/>插件 candidate revision 提交 / policy/affinity.py balanced"]
    SC --> GATE["软负载门槛<br/>普通请求过滤过载实例"]
    SC --> CD["cache_declaration + keeper<br/>显式 TTL 入账 / 保活 / 到期释放"]
    FIN["finalize 事件"] --> MGMT["Mgmt dispatcher"]
    MGMT -->|"PUB agent_status"| W["全体 worker 释放会话 pin"]
```

1. **入口解码**：Coordinator 从 `X-Agent-Hint`（base64url JSON）解码会话、优先级、状态等提示；该头是 spec 字段的唯一合法通道。若请求未携带显式会话身份，则继续解析 `/v1/responses` body 与主流 harness 的原生 session 字段。
2. **亲和解析**：按 `(role, session_id)` 查询亲和表，命中则回到原实例；自身无 pin 时按角色池内父会话 pin 传播；epoch 变更（上下文重写）会使旧 pin 失效。
3. **策略插件与再平衡**：统一复用 `scheduler_config.policy_plugin`，API v3 插件可分别返回新 pin `placement`、迁移 `migration` 和 endpoint 排序 `ranked`；未覆盖、插件不可用或语义校验失败时由 Motor 内置能力补齐。Motor 根据权威 pin 表推导命中、父会话传播、stale/epoch 与清理，不再由插件返回 `pin` 或 outcome。Motor 内置再平衡不依赖插件即可运行；插件返回 `migration` 候选时，同样经过 Motor 校验与角色白名单、单会话冷却、每角色预算准入。
4. **新建放置**：Motor 推导出的 `fresh/stale/epoch` 决策若配置 `MOTOR_SESSION_AFFINITY_PLACEMENT=balanced`，按钉扎会话数、在途负载、进程内单调计数三元组选择实例；API v3 插件也可直接提供 candidate 放置。
5. **优先级准入**：限流器按 `priority_reserve_ratio` 预留额度，普通请求消费下限为预留值，高优先级请求可穿透；调度侧 `priority_load_threshold` 过滤过载实例，过滤后无可用实例时回退原实例列表，不影响请求正常调度。
6. **生命周期**：`/agent-status` 带外事件驱动会话状态机；`finalize` 通过本地释放 + PUB 广播释放全体 worker 的该会话 pin；显式 `cache_control.ttl_s` 声明到期后释放 pin 并触碰保活。

`X-Agent-Hint` 请求头（base64url 编码 JSON，可省略填充）常用字段：

| 字段 | 说明 |
| --- | --- |
| session.session_id | 会话标识（稳定），用于亲和与父会话传播。 |
| session.parent_session_id | 父会话标识，子 Agent 复用父会话实例。 |
| session.epoch | 上下文版本（重写/压缩时递增），变更使旧 pin 失效。 |
| priority.level / priority.reason | 软优先级等级与原因，进入 `prio=` / `reason=` 审计日志。 |
| strict_priority.level | 硬优先级；仅在 `X-Strict-Priority-Token` 校验通过后生效。 |
| cache_control.ttl_s | 显式保留声明（秒，钳制 [60, 3600]），进入亲和生命周期。 |
| agent_status.state | 会话状态：`running`/`tool`/`pause`/`suspend`/`finalize`。 |

### 原生会话身份

未携带请求体 `agent_hint` 或 `X-Agent-Hint.session` 时，Motor 直接解析以下原生字段。原生身份只用于会话亲和，不会写入请求体或注入 `agent_hint`：

| 来源 | 会话 ID 字段 | 父会话字段 | `session_source` |
| --- | --- | --- | --- |
| Claude Code | 根会话 `x-claude-code-session-id`；子 agent 使用 `x-claude-code-agent-id` | `x-claude-code-parent-agent-id`；子 agent 缺省时回退根会话 | `claude_code` |
| Codex | `thread-id` | `x-codex-parent-thread-id` | `codex` |
| DSH | `x-deepseek-harness-session-id` | 无原生父会话字段 | `dsh` |
| OpenCode | `x-session-id` | `x-parent-session-id` | `opencode` |
| `/v1/responses` | `conversation_params.conversation_id` | 无 | `responses_conversation` |
| `/v1/responses` 兜底 | `client_metadata.thread_id`，其次 `client_metadata.session_id` | 无 | `responses_client_metadata` |

身份解析优先级从高到低为：

1. 请求体 `agent_hint` 的扁平 `session_id` / `parent_session_id`；
2. `X-Agent-Hint` 的 `session{}`；
3. 原生 harness 身份，内部顺序为 `/v1/responses conversation_id` > Claude Code > Codex > DSH > OpenCode > `/v1/responses client_metadata`。

约束如下：

- Claude Code 根会话（没有 agent-id，或 agent-id 与 root 相同）忽略 parent-agent 头；子 agent 使用 agent-id 作为自身会话。
- 一旦选中某个原生来源，只使用该来源提供的父会话，不混入其他协议的 parent；OpenCode 的 `x-parent-session-id` 属于其自身协议。
- 原生来源目前不提供 epoch/上下文压缩语义；需要 epoch 失效时仍使用 `X-Agent-Hint.session.epoch`。
- session ID 必须非空、UTF-8 编码不超过 256 字节，且不能包含 Unicode 控制字符（`Cc`）。头部值会先做 trim；非法值会被忽略，请求继续转发但不会建立亲和 pin；最终没有可用身份时记录 WARN。
- 单个合法 ID 仍按既有规则补全另一个字段，因此根会话日志中的 `parent_session_id` 可等于 `session_id`。

### 核心功能

| 功能 | 说明 |
| --- | --- |
| 原生会话身份 | 直接识别 Claude Code、Codex、DSH、OpenCode 原生请求头及 `/v1/responses` body 字段；无需安装 harness 插件即可驱动 Motor 内置会话亲和，并记录 `session_source`。 |
| 会话亲和 | 键为 `(role, session_id)`，PD 角色池互相隔离；epoch 失效感知（仅当存储与请求的 epoch 均存在且不一致时才失效，不带 epoch 的客户端不受影响）；父会话 pin 传播避免子会话重复 prefill。 |
| 策略插件 | `scheduler_config.policy_plugin` 通过 `mindie_motor.scheduling_policies` 加载 API v3 调度策略，可局部覆盖 `placement`/`migration`/`ranked`；兼容 API v2 `rank()`。Motor 持有 pin 表、共享内存、CAS、状态推导、负载记账和迁移账本；插件异常、超时或输出被拒绝时自动使用内置能力。 |
| 软 pin 再平衡 | Motor 内置 `BuiltinRebalancePolicy` 无需插件即可按 `load_weight/min_cost/skew_ratio` 计算 `MigrationScore` 并迁移；API v3 插件也可返回 `migration` 候选。所有迁移均按角色白名单、会话冷却和角色预算准入，成功分配后才条件写 pin。 |
| 均衡放置 | `policy/affinity.py` 按（钉扎会话数、在途负载、单调计数）字典序选实例；`MOTOR_SESSION_AFFINITY_PLACEMENT=balanced` 开启。 |
| 共享亲和表 | `MOTOR_SESSION_AFFINITY_SHARED=1` 时亲和表落 `/dev/shm`，多 worker 进程、重启后仍可见。 |
| 优先级准入 | 限流预留 `rate_limit_config.priority_reserve_ratio` + 调度软负载门槛 `scheduler_config.priority_load_threshold`，`priority_admission_level` 为分界等级。 |
| strict 信任门 | `X-Strict-Priority-Token` 命中 `strict_priority_config.tokens` 才可信；可信请求全局旁路限流、完全豁免软负载门槛。 |
| agent_status 通道 | `POST /agent-status` 上报、`GET /agent-status?session_id=` 查询；finalize 释放会话亲和 pin。 |
| cache_control 生命周期 | 仅显式 TTL 声明入账；到期释放、未到期触碰保活；`finalize` 协同不二次释放。 |

### 约束与限制

| 维度 | 说明 |
| --- | --- |
| 硬件 | 无额外硬件限制，已验证适配以下产品：<ul><li>Atlas 800I A2推理服务器</li><li>Atlas 800I A3超节点服务器</li><li>Ascend 950PR&950DT系列产品</li></ul> |
| 部署场景 | 作用在 Coordinator 推理面；PD 分离、PD 混部、Coordinator 独立部署均可用。 |
| 引擎 | 原生 session 身份只影响调度与亲和，不写入引擎请求体；既有 `X-Agent-Hint` legacy 映射与 `MOTOR_ENGINE_AGENT_HINT` 开关语义保持不变。 |
| 特性互斥 | 无，可在既有基线上增量开启。 |
| 软件依赖 | 无额外依赖。`MOTOR_SESSION_AFFINITY_SHARED=1` 或开启再平衡时依赖共享账本目录可写（默认 `/dev/shm`）；可通过 `scheduler_config.session_affinity_rebalance.state_dir` 指定其他绝对路径。 |
| 客户端依赖 | 仅会话亲和可直接使用 Claude Code/Codex/DSH/OpenCode 原生字段或 `/v1/responses` body；优先级、epoch、缓存保留与生命周期等扩展能力需发送 `X-Agent-Hint` / `/agent-status`，或安装对应 agent-hint 插件（见[对接 Agent 框架](#对接agent框架harness插件)）。 |
| 其他限制 | <ul><li>环境变量与 `user_config.json` 在 Coordinator 启动时读取，修改后需重启 Coordinator 生效。</li><li>`X-Agent-Hint` 仅支持请求头通道（请求体 `agent_hint` 为冻结的 legacy 通道，spec 字段不进入 body）。</li><li>原生身份不支持 epoch；session ID 最长 256 UTF-8 字节且不能包含控制字符，非法值会被忽略且不影响请求返回，最终无可用身份时记录 WARN。</li><li>策略插件 `decide()`（以及兼容 v2 的 `rank()`）必须同步执行且为 CPU-only；异步方法会在加载阶段被拒绝。</li><li>内置或插件再平衡仅在 Motor 准入后迁移；`enabled=false` 时关闭，启用时 `budget` 必须为有限正数，`0` 不等同于无限预算。</li><li>`cache_control` 生命周期交付的是 **affinity TTL**（路由表与 pin 生命周期），不是引擎 KV 驻留保证：pin 存在时 KV 仍可能被引擎驱逐，pin 删除后 KV 也可能仍驻留。</li><li>ZMQ PUB 事件不排队，worker 未就绪时可能漏收 finalize，残留 pin 由 epoch/stale/LRU 兜底。</li><li>畸形 hint / 畸形 `/agent-status` 字段只 WARN + 丢弃（HTTP 200 + `applied=false`），不会使请求失败。</li></ul> |

## 特性使用

### 环境准备

- 已使用 MindIE Motor 完成基础推理服务部署，服务运行正常，参考 [服务部署](../../deployment/README.md)。
- 所有开关通过 Coordinator 的环境变量与 `user_config.json` 配置。K8s/Helm 场景将环境变量写入 `env.json` 的 `motor_coordinator_env`（ConfigMap `user-config` 内或 Helm `envConfig`）；Docker 场景写入 `env.json` 后由 deployer 注入。
- 修改环境变量后需重启 Coordinator；`user_config.json` 中的新增配置段均有默认值，热更新行为见各小节说明。
- 使用共享亲和表（`MOTOR_SESSION_AFFINITY_SHARED=1`）或会话再平衡时，确认 Coordinator 容器内 `/dev/shm` 可写（默认可用）。
- 若仅使用会话亲和，Claude Code、Codex、DSH、OpenCode 可直接使用各自原生 session 字段；若需优先级、epoch、缓存保留或状态事件，请在 harness 侧发送 `X-Agent-Hint` / `/agent-status`，或安装对应插件（见[对接 Agent 框架](#对接agent框架harness插件)）。

### 对接Agent框架（harness插件）

Motor 侧提供消费端能力：解析 `X-Agent-Hint` 请求头、接收 `/agent-status` 带外事件，并直接识别主流 harness 的原生 session 字段。对于优先级、epoch、缓存保留声明与状态事件，仍由 Agent 框架（harness）侧的 agent-hint 插件产生 `X-Agent-Hint`（base64url 编码 JSON），并可通过带外通道上报会话生命周期事件到 `/agent-status`。插件不修改模型可见负载，也不修改 harness 源码。

未安装插件且请求未携带受支持的原生 session 字段时，Motor 按基线调度处理（`aff=none`、无优先级与缓存声明）。各 harness 对应的可选增强插件如下：

| Agent 框架 | 插件仓库 | 说明 |
| --- | --- | --- |
| DSH（DeepSeek Harness） | <https://github.com/evan7ang/dsh-agent-hints> | 注册独立 provider 路由 `deepseek-hint`，无需修改 harness 源码 |
| LangChain | <https://github.com/evan7ang/langchain-agent-hints> | `AgentMiddleware` 中间件（含状态事件上报），PyPI 可安装 |
| Hermes | <https://github.com/dachaimahogany/hermes-agent-hint> | `llm_request` 中间件，默认关闭；要求 Hermes ≥ 0.21.6 |
| Pi | <https://github.com/Eric1481/pi-agenthint> | `pi install npm:pi-agenthint`；需 Node.js ≥ 22.19、Pi 1.1.0 |
| Dify | <https://github.com/tree-zby/agent-hints> | Dify 平台的 OpenAI 兼容模型 provider 插件 |

>[!NOTE] 说明
>同一 harness 不要同时启用多个 agent-hint 生产者：它们会争用同一个 `X-Agent-Hint` 头，个别插件（如 Pi）与内置实现共存时会拒绝覆盖。以上为社区/harness 侧插件，非 Ascend 官方组件。

### 使用场景

- **多轮 / 多 Agent 会话粘滞**：同一会话多次调用、父子 Agent 协作，期望复用实例侧 KV Cache，减少重复 prefill。
- **并发新建会话 burst**：短时间内大量新会话到达，常规策略无记忆导致落点倾斜，期望摊匀到各实例。
- **过载下优先级准入**：服务接近容量上限时，期望关键请求可穿透预留额度、避开过载实例。
- **会话生命周期管理**：Agent 框架希望会话结束时立即释放缓存亲和，而不是等待 LRU 自然淘汰。

### 使用样例

以下开关可独立启用，按需组合。`user_config.json` 新增段均为可选、有默认值，未配置时保持关闭。

1. 开启会话亲和（默认放置策略）。

   在 `env.json` 的 `motor_coordinator_env` 中增加：

   ```json
   {
     "motor_coordinator_env": {
       "MOTOR_SESSION_AFFINITY": "1"
     }
   }
   ```

   环境变量说明：

   | 环境变量 | 含义 | 默认 |
   | --- | --- | --- |
   | `MOTOR_SESSION_AFFINITY` | 会话亲和总开关。 | 关 |
   | `MOTOR_SESSION_AFFINITY_MAX` | 亲和表容量（LRU 上限）。 | 65536 |
   | `MOTOR_SESSION_AFFINITY_SHARED` | 亲和表落 `/dev/shm`（跨 worker/重启可见）。 | 关 |
   | `MOTOR_SESSION_AFFINITY_SHM_KEY` | 共享表键（多 Coordinator 共享同一 `/dev/shm` 时区分）；同时作为再平衡 sidecar 文件名的 key。 | `default` |
   | `MOTOR_SESSION_AFFINITY_PLACEMENT` | fresh 放置策略：`policy`（默认）或 `balanced`。 | `policy` |
   | `MOTOR_SESSION_AFFINITY_ROUTE` | 命中 pin 时是否按亲和路由；设为 `0` 时仅记录 pin 位置、不强制路由。 | 开启 |

   未配置 `policy_plugin` 时，Motor 内置会话亲和、fresh 放置和软 pin 再平衡完整可用，无需安装 Boost
   或其他策略插件。如需替换算法或启用额外策略，可安装 wheel 并通过已有统一插座配置 API v3 调度策略：

   ```json
   {
     "motor_coordinator_config": {
       "scheduler_config": {
         "policy_plugin": [
           {
             "role": ["union"],
             "name": "mindagent.motor_affinity",
             "options": {
               "load_weight": 1.0,
               "rebalance_load_weight": 1.0,
               "rebalance_min_cost": 0.0,
               "rebalance_skew_ratio": 0.3
             },
             "timeout_ms": 50,
             "startup_timeout_ms": 5000,
             "cooldown_seconds": 30
           }
         ]
       }
     }
   }
   ```

   插件通过 Entry Point 组 `mindie_motor.scheduling_policies` 发现，名称必须精确匹配唯一入口；MindAgent-Boost
  的 `Algo/MotorSched` 注册为 `mindagent.motor_affinity`。该入口必须安装已适配本文 API v3
  `placement/migration/ranked` 契约的插件版本。插件需安装到所有 Inference Worker 使用的 Python
   环境；Motor 不支持通过配置直接加载源码路径。`options` 的名称和语义由插件定义，上例为 MindAgent-Boost
   的参数名；Motor 自身的再平衡参数位于步骤 3 的 `session_affinity_rebalance`，两者不要混淆。
   `policy_plugin` 只下发到 Worker，Mgmt/Obs 不加载插件。

   | 配置项 | 类型 | 默认值 | 说明 |
   | --- | --- | --- | --- |
   | `policy_plugin[].role` | list[string] | 必填 | 非空且不重复，可选 `prefill`、`decode`、`union`、`encode`；跨配置项也不得重叠。 |
   | `policy_plugin[].name` | string | 必填 | 非空、最长 128 字符的 Entry Point 名称。 |
   | `policy_plugin[].options` | object | `{}` | 传给插件构造函数，必须可 JSON 序列化且不含 NaN/Inf；插件配置统一从此处传入。 |
   | `policy_plugin[].timeout_ms` | int | `50` | 单次 `decide()`/`rank()` 交换预算，范围 1–60000 毫秒。 |
   | `policy_plugin[].startup_timeout_ms` | int | `5000` | 插件启动握手预算，范围 1–60000 毫秒。 |
   | `policy_plugin[].cooldown_seconds` | number | `30` | 插件故障后的恢复冷却时间，至少 1 秒。 |

   每个 Worker 按角色创建独立插件进程、锁、冷却和指标。API v3 插件继承 `SchedulingPolicy`，声明
   `api_version = 3` 并实现同步 `decide(selection)`；返回 `SchedulingDecision | None`。三个字段彼此独立，
   `None` 或缺省字段表示对应能力继续使用 Motor 内置策略，因此插件可只覆盖需要的能力：

   | `SchedulingDecision` 字段 | 语义与约束 |
   | --- | --- |
   | `placement: PlacementDecision` | 提议新 pin 放置，仅包含 gated eligible 内的 `instance_id` 和可选 `endpoint_id`；未返回或目标非法/提交冲突时，使用 Motor 的内置放置。 |
   | `migration: MigrationDecision` | 提议将既有 own pin 迁移到其他实例，仅包含 `instance_id`、`migration_cost`、`migration_benefit`。仅在 `selection.affinity.migration_allowed=true` 时允许；目标须与 own pin 不同且位于 eligible，own pin 仍在 eligible、epoch 兼容，`request_active_tokens > 0`、`migration_cost >= request_active_tokens`、`migration_benefit > 0`。 |
   | `ranked: tuple[RankedCandidate, ...]` | 覆盖 endpoint 排序：必须非空、ID 来自本次候选、不重复且不包含 `excluded`，`score` 为有限数值；Motor 使用首项并在 CAS 冲突后回退内置路径。 |

   `selection.affinity` 提供 Motor 侧只读 `AffinityContext`，包括会话/父会话与 epoch、own/parent pin、
   eligible 与门控 eligible 实例、实例 pin 计数与 active tokens、`request_active_tokens`、`route_enabled`、
   `migration_allowed` 与 `hard_pin`。公共上下文不再暴露 pin revision 或 `placement_seq`。插件不能返回
   `pin`、`hit/parent/fresh/stale/epoch/migrate/none`、`drop_own` 或 `expected_own`，这些状态与清理全部由
   Motor 根据权威 pin 表内部推导。返回 `None` 或三项均为 `None` 时全部使用内置策略。API v2
   `EndpointSelectionPolicy.rank()` 仍兼容，但其只能覆盖 endpoint 排序，不接管亲和、放置或再平衡。

   插件协议/结构错误、异常、超时或 CAS 冲突回退时，当前请求使用 Motor 内置路径，故障进程按
   `cooldown_seconds` 冷却后后台恢复；`placement`/`migration` 语义不满足 Motor 状态约束时，该能力记录
   WARNING 并改用内置决策。插件 candidate 放置使用按 role 拆分的 pin revision 条件提交，冲突后直接采用
   内置放置/正常选点路径；`place()` 返回实际提交或复用的 pin 快照，分配完成后的 endpoint 写回按该快照
   条件更新，避免并发 epoch 更新或 finalize 后被覆盖。

   分层上，`policy/affinity.py` 负责纯 balanced 放置算法，`policy/rebalance.py` 负责
   `BuiltinRebalancePolicy`/`MigrationScore` 评分；`runtime/pin_rebalance.py` 只保留角色、冷却、预算
   sidecar 准入与指标，并由 `create_rebalance_guard_from_config()` 组装。`SessionAffinityStore` Protocol
   定义在 `affinity/store.py`，进程内表与共享表统一实现；`affinity/runtime.py` 直接按协议调用，不做
   `getattr` 探测，也不导入 `scheduler/runtime/*`。

   Worker metaserver `/metrics` 暴露以下指标：

   - `motor_policy_{loads,load_errors,calls,errors,timeouts,fallbacks}_total{policy,role}`：统一策略子进程的
     加载、调用、异常、超时与回退计数。
   - `motor_policy_fallbacks_by_reason_total{policy,role,reason}` 与
     `motor_policy_selection_seconds_{sum,count}{policy,role}`：回退原因和调用耗时；常见原因包括
     `busy`、`unavailable`、`cooldown`、`declined`、`invalid_output`、`timeout`、`plugin_error`、
     `membership_changed`。
   - `motor_session_affinity_rebalance_total{role,result}`、`motor_session_affinity_rebalance_target_total{role,instance_id}`：
     内置或插件迁移的准入结果与准入目标计数（按准入时的目标实例统计，不代表后续分配成功）。
   - `motor_session_affinity_rebalance_cost`：标准 Prometheus histogram，输出
     `_bucket{role,le}`（256、1024、4096、16384、65536、+Inf）、`_sum` 与 `_count`；仅准入结果为
     `migrate` 时记录预估成本。内置迁移使用 token 成本；插件自定义单位须与预算窗口保持一致。

   重启 Coordinator 使配置生效，两种方式如下所示：

   - K8s 部署场景：删除 Coordinator Pod 触发重建。

     ```bash
     kubectl delete pod <coordinator-pod> -n <namespace>
     ```

     - `coordinator-pod`：Coordinator 的 Pod 名称。
     - `namespace`：Coordinator Pod 所在的命名空间。

   - Docker 部署场景：重启 Coordinator 容器。

     ```bash
     docker restart <coordinator-container>
     ```

     - `coordinator-container`：Coordinator 容器名称或容器 ID。

2. 开启均衡放置与共享表（推荐）。

   多 worker 进程部署建议同时开启共享表，否则各 worker 只能看到自己记录的 pin：

   ```json
   {
     "motor_coordinator_env": {
       "MOTOR_SESSION_AFFINITY": "1",
       "MOTOR_SESSION_AFFINITY_SHARED": "1",
       "MOTOR_SESSION_AFFINITY_PLACEMENT": "balanced"
     }
   }
   ```

3. 开启会话软 pin 再平衡（可选，无需外部插件）。

   再平衡用于在“继续复用旧 pin”与“迁移到更合适的实例”之间做收益/代价权衡。Motor 内置
   `policy/rebalance.py` 中的 `BuiltinRebalancePolicy` 会基于实例 active tokens 计算 `MigrationScore`，再由
   `runtime/pin_rebalance.py` 的 `RebalanceGuard` 执行冷却与预算准入；无需配置 `policy_plugin`。API v3
   插件也可返回 `migration` 候选，但仍经过 Motor 的目标校验与同一准入层。启用前需确保
   `MOTOR_SESSION_AFFINITY=1`（见步骤 1），并在 `user_config.json` 中配置：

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

   | `session_affinity_rebalance` 字段 | 含义 | 默认值与校验 |
   | --- | --- | --- |
   | `enabled` | 再平衡总开关。 | `false`；为 `true` 时必须同时配置正数 `budget`。 |
   | `roles` | 允许迁移的角色白名单。 | `["prefill", "union"]`；非空、无重复，可选 `prefill/decode/union/encode`。 |
   | `budget` | 每角色、每预算窗口累计 `migration_cost` 上限。 | `0.0`；非负有限数，启用时必须 `> 0`，`0` 不是无限预算。 |
   | `budget_window_s` | 预算窗口（秒）。 | `10.0`；有限且 `> 0`。 |
   | `cooldown_s` | 同一会话两次迁移间的最小间隔（秒）。 | `30.0`；有限且 `>= 0`，`0` 关闭单会话冷却。 |
   | `load_weight` | 内置评分中实例负载差的权重。 | `1.0`；有限且 `>= 0`。 |
   | `min_cost` | 内置评分的最小迁移成本。 | `0.0`；有限且 `>= 0`。 |
   | `skew_ratio` | 内置评分相对 pinned 负载的滞回比例。 | `0.3`；有限且 `>= 0`，`0` 关闭相对滞回。 |
   | `state_dir` | 跨 worker 账本目录。 | `/dev/shm`；必须为非空绝对路径，不能含首尾空白或 NUL；`MOTOR_SESSION_AFFINITY_SHM_KEY` 同时作为文件名 key。 |

   配置对象不支持未知字段；显式 `null` 等非对象值、bool 冒充数值、负数、非有限数或不满足上述边界都会在配置校验阶段
   报错。旧的再平衡环境变量已移除，不要再通过 `env.json` 配置这些参数。

   账本文件为 `<state_dir>/motor_session_affinity_rebalance_<key>_s65536_v2.bin`，通过 `flock`
   在多个 Inference Worker 间原子维护“每角色预算槽 + 每 `(session, role)` 冷却戳”。预算槽记录
   `(window_start, window, used)`；跨重启修改窗口大小时会开启新窗口，不会永久拒流。损坏的负数/NaN
   `used` 在同一窗口内按 `degraded` fail-closed 并保留原 pin，进入后续窗口后自动重置预算槽并恢复；
   关闭的 fd 或 I/O 失败按 `degraded` fail-closed。

   Motor 内置评分对每个合法非 pinned 目标 `B` 计算：

   ```text
   effective_cost = max(request_active_tokens, min_cost)
   benefit(B)     = load_weight * (load(pin) - load(B) - skew_ratio * load(pin)) - effective_cost
   ```

   只有最高 `benefit > 0` 时才形成迁移候选；并列目标按内部 `placement_seq` 轮转，避免并发请求总是命中
   同一实例。缺失负载按 `0`、负负载钳制为 `0`。`load_weight`、`min_cost` 和 `skew_ratio` 仅影响 Motor
   内置评分；API v3 插件通过 `options` 自行接收参数并计算 `migration_cost`/`migration_benefit`。

   迁移执行链如下：

   1. Motor 从权威 pin 表推导出 `hit` 且 `migration_allowed=true` 后，内置 `BuiltinRebalancePolicy`
      生成 `MigrationScore`；API v3 插件则只能返回 `MigrationDecision(instance_id, migration_cost,
      migration_benefit)`，给出不同 eligible 实例、cost 与 benefit。
   2. Motor 校验目标、成本与收益，再由 `RebalanceGuard` 按角色白名单、冷却与预算原子准入；准入结果
      （`migrate`/`cooldown`/`budget`/`disabled`/`degraded`）不是 `migrate` 时保持 own pin 命中，不写新 pin。
   3. 目标实例分配失败时，Motor 有条件删除失败 pin，并形成有界两跳回退：`migration -> own pin -> policy`。
      若 pin 已被并发重绑到其他实例，则重新执行亲和解析，不误删他人的新 pin。
   4. 只有目标分配成功后才条件提交新 pin；若目标 pin 在分配完成前又被并发改写，则跳过陈旧写入。
   5. 受 `SchedulingConstraint` 钉扎的请求与 KV manage 请求通过 `hard_pin=true` 始终保持硬 pin：
      own pin 不受负载门槛过滤，`migration_allowed=false`，且不参与迁移；新 pin 放置仍使用门控 eligible。

   own pin 的再平衡判断使用完整 eligible 集合，以发现跨过软负载门槛的迁移收益；新 pin 的 `place()` 始终
   使用门控后的 eligible。`request_active_tokens` 在会话亲和或 API v3 插件参与时计算，单次请求最多生成
   一次 active-token 快照；Prefill/Union 优先复用请求入口缓存的 `req_info.token_ids`。在该工作负载计算
   路径中，Render 未开启时才按需注入本地 tokenizer（优先 `kv_conductor_config.model_path`，未配置时采用唯一
   `engine_config.model` 路径）；Render 开启但 `token_ids` 缺失时不再加载本地 tokenizer，直接回退非零
   长度启发值。`domain/request_workload.py` 只通过 `RequestTokenizer` Protocol 和注入的
   `tokenizer_factory` 使用 tokenizer，不再反向 import `policy.kv_cache_affinity.TokenizerManager`；本地
   tokenizer factory 由 `AsyncSchedulerClient` 在 Render 关闭时懒加载。进入亲和/插件路径的请求把同一
   workload 用于分配记账；未进入该路径时 `round_robin` 的 demand 保持 `0`。

4. 开启优先级准入（软优先级）。

   “软优先级”指客户端通过 `X-Agent-Hint` 的 `priority.level` 声明的提示性优先级（无需认证），用于穿透限流预留额度、豁免调度软负载门槛。

   在 `user_config.json` 的 `motor_coordinator_config` 中配置限流预留与调度软负载门槛：

   ```json
   {
     "motor_coordinator_config": {
       "rate_limit_config": {
         "enable_rate_limit": true,
         "max_requests": 1000,
         "window_size": 60,
         "priority_reserve_ratio": 0.2
       },
       "scheduler_config": {
         "priority_load_threshold": 8192,
         "priority_admission_level": 3
       }
     }
   }
   ```

   | 配置项 | 类型 | 默认值 | 说明 |
   | --- | --- | --- | --- |
   | rate_limit_config.priority_reserve_ratio | float | 0.0 | 预留比例，取值范围：[0, 0.9]，取值为0时表示关闭；普通请求消费下限为预留额度，priority >= priority_admission_level的请求可穿透。 |
   | scheduler_config.priority_load_threshold | int | 0 | 端点负载评分门槛，取值为0时表示关闭；普通请求过滤“评分 ≥ 门槛”的实例，过滤后为空则回退原列表（不会因此拒绝请求）。 |
   | scheduler_config.priority_admission_level | int | 3 | 高优先级分界，限流与调度共用的唯一配置源。 |

   客户端通过 `X-Agent-Hint` 的 `priority.level` 声明等级。`priority_reserve_ratio` 支持热更新（`max_requests`/`window_size`/`priority_reserve_ratio` 均可运行时重载）。

    <a id="step2"></a>

5. 开启 strict_priority 信任门（硬优先级）。

   “硬优先级”指受信任的 `strict_priority`：请求需携带与 `strict_priority_config.tokens` 匹配的 `X-Strict-Priority-Token`，校验通过后全局旁路限流并完全豁免软负载门槛。

   配置信任门如下：

   ```json
   {
     "motor_coordinator_config": {
       "strict_priority_config": {
         "enabled": true,
         "tokens": ["<your-control-plane-token>"]
       }
     }
   }
   ```

   | 配置项 | 类型 | 默认值 | 说明 |
   | --- | --- | --- | --- |
   | `strict_priority_config.enabled` | bool | `false` | 信任门开关；开启时 `tokens` 必须非空，否则启动校验报错。 |
   | `strict_priority_config.tokens` | list[str] | `[]` | 可信 token 列表（bootstrap 静态凭据）。 |

   客户端请求同时携带 `X-Agent-Hint: {"strict_priority": {"level": 3}}` 与 `X-Strict-Priority-Token: <token>`。校验通过后该请求全局旁路限流（不消耗令牌、不受限流拒绝）、完全豁免软负载门槛；未通过则入口剥离 `strict_priority`（置空 + WARN），不会出现“未认证但被消费”的路径。

6. 开启 agent_status 带外通道。

   ```json
   {
     "motor_coordinator_config": {
       "agent_status_config": {
         "enabled": true,
         "session_ttl_s": 3600,
         "max_sessions": 65536,
         "require_infer_auth": false
       }
     }
   }
   ```

   | 配置项 | 类型 | 默认值 | 说明 |
   | --- | --- | --- | --- |
   | `agent_status_config.enabled` | bool | `false` | 是否注册 `/agent-status` 端点并启用状态机（**启动时生效**，不支持热更新）。 |
   | `agent_status_config.session_ttl_s` | int | `3600` | 会话记录 TTL（秒，>0），可热更新。 |
   | `agent_status_config.max_sessions` | int | `65536` | 状态机有界容量（>0），可热更新。 |
   | `agent_status_config.require_infer_auth` | bool | `false` | `true` 时 `/agent-status` 从 API-key 与限流 skip 集移除，继承推理面双门。 |

   开启后推理面新增：

   - `POST /agent-status`：上报会话状态事件 `{"session": {"session_id": "s-1"}, "agent_status": {"state": "running"}}`。
   - `GET /agent-status?session_id=s-1`：查询当前状态记录。

   `finalize` 状态会释放该会话的亲和 pin（本地即时生效 + PUB 广播至全体 worker）。

7. 开启 cache_control 声明生命周期。

   ```json
   {
     "motor_coordinator_env": {
       "MOTOR_CACHE_CONTROL_LIFECYCLE": "1",
       "MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S": "5"
     }
   }
   ```

   | 环境变量 | 含义 | 默认 |
   | --- | --- | --- |
   | `MOTOR_CACHE_CONTROL_LIFECYCLE` | 声明生命周期总开关。 | 关 |
   | `MOTOR_CACHE_CONTROL_MAX` | 声明表容量。 | 65536 |
   | `MOTOR_CACHE_CONTROL_TTL_MAX_S` | TTL 上限钳制（秒）。 | 3600 |
   | `MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S` | keeper 周期（秒，下限为1秒）。 | 5 |

   仅当客户端**显式**携带 `cache_control.ttl_s`（或 legacy `ttl`）时声明才入账；声明到期释放 pin，未到期由 keeper 触碰保活。

8. 客户端请求示例。

   `X-Agent-Hint` 为 base64url 编码的 JSON 对象（可省略 `=` 填充）。可用如下命令生成：

   ```bash
   HINT=$(python3 - <<'PY'
   import base64, json
   payload = {
       "session": {"session_id": "s-1001", "parent_session_id": "s-1000", "epoch": 1},
       "priority": {"level": 3, "reason": "critical_path"},
       "cache_control": {"type": "ephemeral", "ttl_s": 600}
   }
   print(base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("="))
   PY
   )
   ```

   `cache_control.type` 仅支持 `ephemeral`；已废弃的 `pin` 会被丢弃。**注意这是静默降级**：
   旧客户端继续发送 `pin` 时请求仍正常返回（HTTP 200），但 `pin` 语义不再生效，KV 可能被提前淘汰，
   客户端侧没有任何错误感知。升级前建议先统计存量 `pin` 流量：

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep -cE \
     "Invalid cache_control\.type=.*dropping cache_control|X-Agent-Hint cache_control\.type=.*not engine-representable"
   ```

   命中数即仍需改造的请求量；同时排查配置中已废弃的 `kvc_lifecycle_config.pin_ttl_s`：

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep -c "kvc_lifecycle_config.pin_ttl_s is deprecated"
   ```

   携带 hint 发起推理：

   ```bash
   curl http://<coordinator_ip>:<port>/v1/chat/completions \
     -H "Content-Type: application/json" \
     -H "X-Agent-Hint: ${HINT}" \
     -d '{
         "model": "<model_name>",
         "messages": [{"role": "user", "content": "你好"}],
         "max_tokens": 64,
         "temperature": 0
     }'
   ```

   使用硬优先级时追加请求头：

   ```bash
   -H "X-Strict-Priority-Token: <your-control-plane-token>"
   ```

   仅需会话亲和时，无需构造 `X-Agent-Hint`，直接发送主流 harness 的原生 session 字段即可：

   ```bash
   curl http://<coordinator_ip>:<port>/v1/chat/completions \
     -H "Content-Type: application/json" \
     -H "thread-id: codex-thread-1001" \
     -d '{
         "model": "<model_name>",
         "messages": [{"role": "user", "content": "你好"}],
         "max_tokens": 64,
         "temperature": 0
     }'
   ```

   `/v1/responses` 可将会话 ID 放在 `conversation_params.conversation_id`，或放在
   `client_metadata.thread_id` / `client_metadata.session_id`。Claude Code、Codex、DSH、OpenCode 的完整字段见[原生会话身份](#原生会话身份)。

### 验证特性

1. **查看调度日志**：会话亲和与优先级信息追加在 `scheduled` 行：

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep "scheduled role="
   ```

   关注新增字段：

   ```output
   ... prio=<level> aff=<hit|parent|fresh|stale|epoch|none|-> reason=<...> sp=<level>
   ```

   入口身份解析日志可确认原生字段来源：

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep "session identity resolved"
   ```

   ```output
   session identity resolved req_id=<id> session_id=<id> parent_session_id=<id> session_source=<claude_code|codex|dsh|opencode|responses_conversation|responses_client_metadata|agent_hint|x-agent-hint>
   ```

   - 同一 `session_id` 第二次请求应出现 `aff=hit`（子会话复用父实例为 `aff=parent`）。
   - 使用原生字段时，先确认 `session_source` 与预期 harness 一致；若 ID 超长或含控制字符且没有其他可用身份，Motor 记录 WARN 且不建立亲和。
   - 新建会话（`fresh`）在均衡放置下应出现 affinity INFO 行 `placement=balanced`。
   - 携带 hint 的请求应能看到 `prio=` / `reason=` 回填；可信硬优先级请求 `sp=` 非空。

2. **验证会话粘滞**：对同一 `session_id` 连续发送两次请求，两次应调度到相同 `instance=`（`aff=hit`）。

3. **验证 finalize 释放**：先让会话命中 `aff=hit`，再上报 finalize：

   ```bash
   curl http://<coordinator_ip>:<port>/agent-status \
     -H "Content-Type: application/json" \
     -d '{"session": {"session_id": "s-1001"}, "agent_status": {"state": "finalize"}}'
   ```

   预期返回 HTTP 200 且 `applied=true`；随后同 `session_id` 请求应回到 `aff=fresh`。查询状态：

   ```bash
   curl "http://<coordinator_ip>:<port>/agent-status?session_id=s-1001"
   ```

4. **验证优先级预留**：开启预留后，把普通流量打到接近 `max_requests`，普通请求开始返回 HTTP 429，而带 `priority.level >= priority_admission_level` 的请求仍返回 200。

5. **验证共享表可跨 worker**：开启 `MOTOR_SESSION_AFFINITY_SHARED=1` 后，多 worker 部署下同一会话在不同 worker 命中应保持一致（日志 `aff=hit`）。若亲和表降级为进程内，日志会提示 `shared session affinity table unavailable ... falling back to in-process table`。

6. **验证插件回退与再平衡**：
   - 加载 API v3 插件后，日志应出现 `Scheduling plugin loaded ... api_version=3`，插件成功覆盖时
     `motor_policy_calls_total` 增长；故意抛异常或超时，日志出现 `Scheduling plugin failed`，请求仍由
     Motor 内置路径完成，`motor_policy_errors_total`/`timeouts_total` 与 `fallbacks_total` 增长。
   - 返回非法 `migration` 或 `placement` 时，日志分别出现 `scheduling policy migration rejected` 或
     `scheduling policy placement rejected`；对应能力回退内置策略，插件进程不因语义拒绝而重启。
   - 不配置 `policy_plugin` 时，内置再平衡仍可工作：日志出现 `session affinity rebalance admitted` 后，
     Worker metaserver `/metrics` 中 `motor_session_affinity_rebalance_total{result="migrate"}`、
     target_total 与 cost histogram 同步增长；target_total/cost 表示准入目标与预估成本，不代表后续分配
     一定成功。
   - 将 `session_affinity_rebalance.enabled` 设为 `false`（或保持默认配置）时，不会调用迁移准入层，
     不应出现 `admitted` 日志，own pin 保持命中；若 `enabled=true` 且 `budget=0`，属于启动配置校验错误。

## 调优建议

| 场景 | 关键参数 | 建议取值 | 说明 |
| --- | --- | --- | --- |
| 多轮会话复用优先 | MOTOR_SESSION_AFFINITY + MOTOR_SESSION_AFFINITY_SHARED | 均开启 | 共享表保证多 worker/重启后粘性，否则单 worker 内才能命中。 |
| 并发新会话多、避免落点倾斜 | MOTOR_SESSION_AFFINITY_PLACEMENT | balanced | 按钉扎会话数 + 在途负载摊匀；已在用 `policy` 时切换后观察 `aff=fresh` 分布。 |
| 长会话热点迁移 | `scheduler_config.session_affinity_rebalance` | 从小预算（如 1 个窗口仅允许数次迁移）起步 | 无插件时先调 `load_weight`/`min_cost`/`skew_ratio`；使用插件时先确认其 `migration_cost` 单位与收益阈值，再逐步放宽 `budget`；`enabled=false` 保持关闭。 |
| 过载保护关键链路 | priority_reserve_ratio + priority_admission_level | 预留 0.1–0.3 | 预留越大，普通请求可用额度越小，需结合总容量评估。 |
| 调度侧避让过载实例 | priority_load_threshold | 结合实例容量设置（如 8192） | 过小会频繁过滤导致回退原列表，过大则门槛失效。 |
| 长会话缓存保活 | cache_control.ttl_s + MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S | TTL 按会话活跃间隔，sweep 5s | TTL 越大 pin 保留越久，占用亲和表容量。 |
| 会话密集、状态记录多 | agent_status_config.max_sessions + session_ttl_s | 按会话并发量与时长设置 | 有界 LRU，超限淘汰最旧记录。 |

>[!NOTE] 说明
>以上取值基于通用经验，实际最优值取决于模型、实例规模与流量特征，建议在预生产环境压测后确定。

## 常见问题

### 请求未携带可识别会话身份（日志aff=none、无优先级）

**问题描述**

Agent 框架已接入，但 `scheduled` 日志中 `aff` 恒为 `none`、`prio=` 为空，看不到优先级或缓存声明。

**原因分析**

请求既未携带 `X-Agent-Hint` / legacy `agent_hint`，也未携带受支持的原生 session 字段；或字段值因超长、类型错误、包含控制字符而被忽略。优先级、epoch、缓存保留与状态事件仍依赖 `X-Agent-Hint` / `/agent-status`。

**解决步骤**

1. 仅需会话亲和时，确认请求携带[原生会话身份](#原生会话身份)表中对应的字段；否则按[对接 Agent 框架](#对接agent框架harness插件)安装并启用 agent-hint 插件。
2. 查看日志中的 `session identity resolved`，确认 `session_source` 与预期一致；若只有 WARN，检查 ID 是否非空、不超过 256 UTF-8 字节且不含控制字符。
3. 需要优先级、epoch 或缓存保留时，确认请求携带 `X-Agent-Hint`；若同时启用了多个 hint 生产者，关闭多余插件避免争用同一请求头。

### 开启后亲和完全没有生效（日志无 aff= 变化）

**问题描述**

设置 `MOTOR_SESSION_AFFINITY=1` 后，`scheduled` 日志的 `aff=` 仍固定为 `-` / `none`。

**原因分析**

环境变量在 Coordinator 启动时读取，未重启不生效；或环境变量写入了错误的段（应写到 `motor_coordinator_env`）。

**解决步骤**

1. 确认 `env.json` 中 `motor_coordinator_env` 含 `MOTOR_SESSION_AFFINITY`。
2. 重启 Coordinator（K8s 删除 Pod 或触发滚动重启）。
3. 确认请求携带了 `session_id`（`X-Agent-Hint`、legacy `agent_hint`、受支持的原生 session 字段或 `/v1/responses` body 字段），否则 `aff=none`。

### 多worker部署下同会话经常不命中

**问题描述**

同一 `session_id` 只有部分请求命中，`aff=hit` 不稳定。

**原因分析**

未开启共享表时，每个推理 worker 进程各自持有进程内亲和表，只能看到自己记录的 pin。

**解决步骤**

1. 设置 `MOTOR_SESSION_AFFINITY_SHARED=1` 并重启 Coordinator。
2. 确认容器内 `/dev/shm` 可写；若日志出现 `shared session affinity table unavailable ... falling back to in-process table`，检查 `/dev/shm` 挂载与权限。

### MOTOR_SESSION_AFFINITY_SHARED=1启动后回退进程内表

**问题描述**

日志出现 `session affinity shm reset ...` 或 `shared session affinity table unavailable`。

**原因分析**

`/dev/shm` 不可写、旧版本残留的布局文件被判定为过期、`MOTOR_SESSION_AFFINITY_SHM_KEY` 不符合字符集/长度要求，或导入共享表模块失败。

**解决步骤**

1. 检查 `/dev/shm` 是否可写：`ls -ld /dev/shm`。
2. `session affinity shm reset` 为布局升级/残留清理的正常告警，新表会重建；若反复出现需排查多实例是否共用同一 `MOTOR_SESSION_AFFINITY_SHM_KEY`。
3. 检查 `MOTOR_SESSION_AFFINITY_SHM_KEY` 仅包含 `A-Za-z0-9_.-`、长度 1–64，且不为 `.` 或 `..`。

### 配置了再平衡但迁移始终未生效

**问题描述**

已启用 `scheduler_config.session_affinity_rebalance`，但日志没有 `session affinity rebalance admitted`。

**原因分析**

再平衡采用 fail-closed 准入：配置未启用、角色不在白名单、无正收益候选、成本/收益校验失败、冷却未到、
预算耗尽或 sidecar 不可用都会保持原 pin；其中无候选或收益不正时不会调用准入层。

**解决步骤**

1. 确认已设置 `MOTOR_SESSION_AFFINITY=1`，且 `motor_coordinator_config.scheduler_config.session_affinity_rebalance.enabled=true`。
   不配置 `policy_plugin` 时，Motor 内置 `BuiltinRebalancePolicy` 会独立评分，无需 Boost 插件。
2. 确认 `budget` 为有限正数；`enabled=true` 且 `budget=0`、负数或缺失会在启动校验阶段报错，而不是运行时静默关闭。
3. 检查 `roles` 是否包含当前角色；内置评分还需确认 `load_weight`、`min_cost` 与 `skew_ratio` 适合当前负载差。
   使用 API v3 插件时，确认其仅在 `selection.affinity.migration_allowed=true` 时返回 `migration`，且目标、成本与
   收益满足校验。
4. 确认 tokenizer 可用且 `request_active_tokens` 与实例 `active_tokens` 口径一致；tokenizer 不可用时会回退
   启发值，迁移阈值需按该口径设置。
5. 查看 `motor_session_affinity_rebalance_total{result=...}`，准入结果取值为 `migrate`、`cooldown`、
   `budget`、`disabled` 与 `degraded`；确认 `state_dir` 是合法绝对路径且对 Coordinator 可写。若配置了插件，
   再检查 `motor_policy_errors_total`/`timeouts_total`/`fallbacks_total`、语义拒绝日志与
   `Scheduling plugin failed` 日志。

### 配置了priority_reserve_ratio，但高优先级请求仍被429

**问题描述**

开启预留后，高优先级请求仍被限流拒绝。

**原因分析**

请求的 `priority.level` 未达到 `scheduler_config.priority_admission_level`；或请求体携带的 `priority` 不被识别（优先级仅从 `X-Agent-Hint` 头部解析，请求体不读）。

**解决步骤**

1. 确认 `X-Agent-Hint` 的 `priority.level` ≥ `priority_admission_level`。
2. 需要无条件穿透时，改用 strict 信任门（[步骤5](#step2)）并携带正确的 `X-Strict-Priority-Token`。
3. 确认 `rate_limit_config.enable_rate_limit=true` 且预留比例已热更新生效（观察日志 `priority_reserve=`）。

### 硬优先级被剥离

**问题描述**

日志出现 `strict_priority` 被置空 / WARN，请求未走旁路。

**原因分析**

`strict_priority_config.enabled=false`、`tokens` 为空，或 `X-Strict-Priority-Token` 不匹配。

**解决步骤**

1. 确认 `strict_priority_config.enabled=true` 且 `tokens` 非空（否则启动校验报错）。
2. 确认请求头 `X-Strict-Priority-Token` 与配置完全一致（大小写、空白）。
3. 热更新轮转 token 后旧 token 立即失效，需同步更新客户端。

### /agent-status返回404或400

**问题描述**

调用 `/agent-status` 报 404 或 400。

**原因分析**

`agent_status_config.enabled=false` 时端点不注册（404）；缺失 `session_id` / `agent_status`、非 JSON、或非 UTF-8 body 属结构性错误（400）。

**解决步骤**

1. 设置 `agent_status_config.enabled=true` 并重启 Coordinator。
2. 请求体需为合法 JSON 对象，且同时包含 `session.session_id` 与 `agent_status`。
3. 字段级畸形（如非法 `state`）会返回 HTTP 200 + `applied=false` + WARN，属预期行为，不会失败。

### 升级后旧客户端的cache_control.type=pin静默失效

**问题描述**

升级后请求仍返回 HTTP 200，但会话的 KV 保留/亲和效果不如升级前，客户端没有任何报错。

**原因分析**

`cache_control.type` 已收敛为仅支持 `ephemeral`，`pin` 被移除。旧客户端发送 `pin` 时不会失败，而是丢弃整条 `cache_control`（body 通道）或忽略该声明（`X-Agent-Hint` 通道），属于**静默降级**：pin 语义丢失、KV 可能提前淘汰，客户端无感知。

**解决步骤**

1. 升级前用日志统计存量 `pin` 流量。

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep -cE \
     "Invalid cache_control\.type=.*dropping cache_control|X-Agent-Hint cache_control\.type=.*not engine-representable"
   ```

2. 将客户端 `cache_control.type` 改为 `ephemeral`；如需更长保留，显式携带 `ttl_s`（[60, 3600]）。
3. 若配置中残留 `kvc_lifecycle_config.pin_ttl_s`，会被忽略并打印 `deprecated and ignored` 告警，可一并清理。

### cache_control声明没有保活/提前释放

**问题描述**

设置了 `ttl_s`，但 pin 仍按 LRU 被淘汰，或声明到期后亲和消失。

**原因分析**

本特性交付的是 **affinity TTL**，只维护路由表 LRU 与 pin 生命周期，不改变引擎侧 KV 的驱逐策略；`ttl_s` 明确钳制在 [60, 3600]，超出范围按边界取值。

**解决步骤**

1. 确认客户端显式携带了 `cache_control.ttl_s`（未携带不入账，按默认 LRU 行为）。
2. 将 TTL 设在 [60, 3600] 区间；如需更大值，调整 `MOTOR_CACHE_CONTROL_TTL_MAX_S`。
3. 需要真正的 KV 驻留/置换控制时，等待引擎侧块级 retain/offload/prefetch 能力（当前为后续能力）。
