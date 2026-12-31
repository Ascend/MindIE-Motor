# Coordinator 自熔断需求设计文档

## 1. 需求背景与目的

### 1.1 背景

MindIE Motor 的 Coordinator 承担请求路由职责，将推理请求转发到后端推理实例（P/D/U）。在生产环境中，推理实例可能因进程崩溃、OOM、网络分区等原因发生故障。

传统做法依赖 Controller 感知故障后推送实例变更事件（SET/DEL），再由 Coordinator 停止路由到故障实例。这一链路存在以下问题：

- **依赖 Controller 可用性**：若 Controller 自身故障，Coordinator 无法获得故障通知，持续路由到坏实例。
- **PD 分离场景请求丢失**：在 1P1D 部署下，请求已选择 PD 分离路由后，若 D 实例故障导致无可用 D 实例，该请求无法继续完成推理，直接丢失。Controller 重新摘除 D 实例后，新请求可以改走其他路由，但已在途的请求无法挽回。

### 1.2 目的

在 Coordinator 内部引入**自熔断机制**，使 Coordinator 能够基于请求成败和主动探活结果，主动隔离故障实例，并在 D 池耗尽时将请求降级到单 P 或 U 实例继续完成推理。具体目标：

- **快速隔离**：连续失败达到阈值后立即熔断，不再路由到故障实例。
- **自动恢复**：熔断超时后自动尝试恢复，实例恢复正常后解除熔断。
- **Controller 独立性**：Controller 故障期间，Coordinator 依然能够正确规避坏实例。
- **PD 分离降级保全请求**：D 实例全部熔断时，自动降级到单 P 或 U 实例完成推理，避免请求丢失，保障业务可用性。

## 2. 架构设计

### 2.1 整体架构

![熔断需求整体架构](../imgs/circuit_breaker_arch.png)

> 进程归属：熔断中枢在 **Mgmt 进程**内的 `AsyncSchedulerServer`（无独立 Scheduler 子进程）。状态机与 ZMQ PUB 语义见 [调度热路径 Rust 重构](coordinator_scheduler_rust.md)。热路径最终闸是 schema-4 SHM 槽位的 `flags.BLOCKED`：Worker allocate CAS 在 OPEN 时拒绝。

熔断功能涉及 Coordinator 内的两类角色：

| 角色 | 组件 | 职责 |
|---|---|---|
| 熔断控制 | `_SchedulerRequestDispatcher` | 根据业务上报和探测结果更新熔断状态，写入 SHM 后通过 PUB 广播 |
| 实例探活 | `CircuitBreakerProber` | 管理周期探活、恢复定时器和 HTTP 客户端，向熔断控制模块返回探测结果 |
| 熔断执行者 | `InferenceWorker`（`SchedulerClient`） | 上报请求成败，本地缓存熔断状态，路由时跳过被熔断实例；CAS 再校验 BLOCKED |

**Controller** 通过 `POST /instances/refresh` 推送实例变更。SET 仅清除快照中已移除实例的熔断状态。

**Inference Instances** 是最终接收请求的推理实例（P 实例负责 Prefill，D 实例负责 Decode，P 或 U 实例在降级时承担完整推理）。

### 2.2 熔断状态机

每个推理实例对应一个独立的熔断状态机，状态转换规则如下：

```text
正常（CLOSED）
    │
    │  连续 failure 达到阈值（默认 3 次）或主动探活确认失败
    ▼
熔断（OPEN）──── 恢复探活成功 ────► 正常（CLOSED）
    │                                      ▲
    │  满足提前恢复条件的业务成功         │
    └──────────────────────────────────────┘
```

- **触发熔断**：连续 failure 上报达到阈值，立即进入 OPEN 状态。
- **主动探活**：Mgmt 定期检查可用池中的 CLOSED 实例。近期业务成功不跳过探活，同一实例已有探活任务时不重复启动。
- **恢复探测**：OPEN 实例等待 `probe_interval_s` 后探活。所有端点均返回 200 才解除熔断，失败则等待同一间隔再试。配置见[参数说明](../user_guide/configuration/config_reference.md)。
- **提前恢复**：仅当业务失败触发熔断、恢复探测尚未失败且实例未处于暂停状态时，业务成功上报才可提前解除熔断。
- **实例移除**：DEL、SET 移除的实例和 ADD 同名替换的旧实例均清除熔断记录。

### 2.3 状态同步机制

Mgmt 控制面是熔断状态的**权威来源**，`InferenceWorker` 侧维护**最终一致的本地缓存**，SHM `BLOCKED` 是 allocate 的最终闸：

- `InferenceWorker` 通过 `SchedulerClient` 以 fire-and-forget 方式异步上报 success/failure，不阻塞请求路径。
- Mgmt 状态变更后，通过 **ZMQ PUB/SUB** 广播 `{instance_id, open/closed}` 给所有 Worker，并镜像到 schema-4 SHM 对应槽的 `BLOCKED` 标志。
- Worker 收到广播后更新本地 `_cb_blocked_instances` 集合，后续路由直接读取本地集合，无需远程查询。

### 2.4 PD 分离降级设计

在 1P1D 部署场景下，若 D 实例全部熔断，`UnifiedPDRouter` 检测到 D 池无可用实例后，将请求降级到 `PDHybridRouter`，由单个 P 或 U 实例完成完整推理。

降级分三种情形：

| 情形 | 触发条件 | 处理方式 |
|---|---|---|
| 非流式降级 | 非流式请求，D 池耗尽 | 将原始 prompt 重新发送到 P/U 实例，等待完整响应 |
| 流式重启（restart） | 流式请求，HTTP 200 尚未提交，客户端未收到任何 token | 将原始 prompt 重新发送到 P/U 实例，重新开始流式输出 |
| 流式续推（resume） | 流式请求，已向客户端返回部分 token | 利用已生成的 token 构造续推请求，在 P/U 实例上继续流式输出，对客户端透明 |

## 3. 时序说明

### 3.1 基础熔断功能时序

![基础熔断功能时序图](../imgs/circuit_base_seq.jpg)

**流程说明：**

1. 外部 client 发送推理请求，Worker 选取推理实例后，实例返回故障。
2. Worker 向 Mgmt 控制面上报故障（第 1 次），故障计数 +1，Worker 重试。
3. 连续上报故障达到阈值（第 3 次）后，Mgmt 触发熔断：
   - 将该实例标记为 OPEN。
   - 按 `probe_interval_s` 调度恢复探测。
   - 通过 ZMQ PUB 广播**熔断开启**事件。
4. Worker 收到广播，更新本地熔断状态，后续请求路由时跳过该实例。
5. 当所有端点恢复探测成功后，Mgmt 解除熔断，广播**熔断关闭**事件并清除 SHM `BLOCKED`。
6. Worker 更新本地状态，恢复正常路由。

> 业务失败触发熔断后，首次恢复探测失败前可由在途请求成功上报提前解除。

### 3.2 PD 分离降级混部时序

![PD 分离降级混部时序图](../imgs/circuit_fallback_seq.jpg)

**流程说明：**

1. 外部 client 发送推理请求，Worker 选择 PD 分离路由，选取 D 实例，D 实例返回故障。
2. Worker 连续上报 D 实例故障 ×3，Mgmt 熔断该 D 实例，广播**熔断开启**事件并设置 SHM `BLOCKED`。
3. Worker 更新本地熔断状态，重试时发现 D 池中已无可用实例。
4. Worker 触发降级逻辑，根据当前请求状态选择降级方式：
   - **非流式**：将完整 prompt 重新发送到 P 实例，等待完整响应后返回。
   - **流式未返回 token**：将完整 prompt 重新发送到 P 实例，以流式方式输出。
   - **流式已返回 token**：基于已生成 token 构造续推请求，在 P 实例上继续流式输出。
5. Worker 选取 P 实例，完成推理，将结果返回给外部 client。

## 4. 关键设计决策

### 4.1 熔断状态集中管理，本地缓存消费

熔断状态由 Mgmt 集中维护，保证多 Worker 视图一致。Worker 本地仅维护影子缓存；路由决策不产生额外 RPC。allocate 最终闸是 SHM CAS 看到 `BLOCKED`。

### 4.2 上报异步 fire-and-forget

Worker 的 success/failure 上报通过 `asyncio.create_task` 异步执行，与请求处理并行，不引入额外时延。

### 4.3 主动探活与故障确认

EngineCore 挂起时，请求可能一直等待，Worker 暂时没有失败可上报。Mgmt 在每个周期的前 5 秒内按实例错峰探活（周期不足 5 秒时按周期均摊），并发探测同一实例的各端点，仅对普通异常进行复核。vLLM 生成探测的请求参数 `timeout_s` 取自 `circuit_config.probe_timeout_s`。HTTP 读取超时在此基础上增加 5 秒，供引擎返回超时原因。

SGLang 使用 `GET /health`。vLLM 使用 `GET /health_generate`，端点首次返回 404 或 405 时，当轮改用 `GET /health`，后续沿用该接口。熔断、解除熔断及暂停探测（`recovery_paused`）均保留缓存，仅在实例删除、重新注册或端点集合变化后重新识别。

若 Coordinator 无法初始化探测客户端，则告警并跳过本轮，保留熔断状态和计数。OPEN 实例等待 `probe_interval_s` 后重试。

**CLOSED 实例的主动探活**

| 端点返回结果 | 处理方式 |
|---|---|
| 200 | 该端点正常，无需复核 |
| 503 且 `reason` 为 `engine_dead`、`sleeping` 或 `scaling`（缺少有效 `reason` 时，将 `error` 中的 `currently scaling` 归为 `scaling`） | 立即熔断，不复核 |
| 503 且 `reason` 为 `probe_timeout`，或等待读取响应头超时 | 立即熔断，不复核 |
| 除上述结果外的 HTTP 响应、连接失败或其他异常 | 每隔 1 秒复核一次，最多两次 |

同一轮有多个端点时，任一端点满足立即熔断条件就熔断整个实例，普通异常才需要复核。复核时若所有端点的最终结果均为 200，停止复核。若出现立即熔断的结果，直接熔断。实例离开可用池、端点变更或已熔断时停止复核。

**OPEN 实例的恢复探测**

所有端点的最终结果均为 200 才解除熔断。探测失败时，实例保持 OPEN。本轮结束后等待 `probe_interval_s` 再探测，不做轮内复核。

主动探活与请求失败计数独立，均由 Mgmt 设置 SHM 的 `BLOCKED` 标记并广播状态。熔断阻止新调度，已下发的请求可能仍需等待引擎恢复。

### 4.4 实例刷新与熔断状态

SET 仅清除快照中不再存在的实例 ID。ADD 用新 ID 替换同名实例时，清除旧 ID 的熔断记录和 SHM `BLOCKED`。同 ID 刷新保留熔断状态。

`PAUSE` 或 `recovery_paused` 期间停止探测，忽略业务成功和失败上报，保留熔断状态和计数。暂停结束后，CLOSED 实例沿用原周期探活，OPEN 实例立即发起恢复探测。端点变化时，OPEN 实例也会立即重新探测。

### 4.5 流式降级对客户端透明

流式续推（resume）场景下，`Rescheduler` 缓存已生成的 token 信息，在 P 实例上构造续推请求，客户端无感知地继续接收后续 token，不发生连接中断。
