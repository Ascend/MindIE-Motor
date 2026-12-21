# 三方引擎接入（Controller RAS 纳管）

本文档面向**自行拉起推理引擎**的客户：引擎的创建、组装、启停由客户编排器负责，Motor 的 Controller 不参与拉起，只提供 RAS（Reliability / Availability / Serviceability）能力。每个推理节点运行一个节点级监控进程（下称 **agent**，例如 patio），由 agent 向 Controller 发送纳管注册和心跳。

> 适用版本：Controller 提供 `POST /controller/adopt_instance` 的版本。
> Coordinator 的路由拓扑既可以由 Controller 的 `EventPusher` 自动同步，也可以由用户通过配置文件手动指定。
> External Deployer 协议（`/instances/refresh`）单独维护；两者实例 ID / endpoint ID 必须一致。

## 能力边界

| 事项 | 由谁负责 |
|------|----------|
| 引擎拉起、模型加载、进程守护 | 客户编排器 / 客户自有机制 |
| 实例拓扑（DP rank、PCP 分组、节点分配） | 客户编排器 |
| 纳管注册、心跳、状态上报 | 每节点 agent |
| 实例状态机、心跳超时、故障隔离、Coordinator 事件 | Controller |
| 硬件/软件故障归因、告警、恢复策略 | Controller（按 agent 声明的能力执行） |
| `stop` / `engine_restart` / 引擎 FT 指令 | Controller 仅在 agent 显式声明能力后下发 |

**Controller 永不对纳管实例下发 StartCmd。** 纳管语义是「Controller 获得 RAS 观测与隔离权」，不等于获得引擎生命周期所有权。生命周期动作必须通过 `agent_capabilities` 显式授权。

## 接入流程

```mermaid
sequenceDiagram
    participant O as 客户编排器
    participant A as patio-A (节点 1)
    participant B as patio-B (节点 2)
    participant C as Controller
    participant R as Coordinator

    O->>A: 拉起引擎
    O->>B: 拉起引擎
    A->>C: POST /controller/adopt_instance
    C-->>A: 200 {instance_id, endpoints[].id, state=assembling}
    B->>C: POST /controller/adopt_instance
    C-->>B: 200 {instance_id, endpoints[].id, state=assembling}
    C->>C: 组装完成，进入 InstanceManager
    C->>R: EventPusher 推送 ADD/SET
    A->>C: POST /controller/heartbeat (3s)
    B->>C: POST /controller/heartbeat (3s)
    C->>C: 首次全 NORMAL 心跳 → ACTIVE
    C->>R: EventPusher 推送 READY
```

1. 客户编排器创建实例，确定全局 `job_name`、`instance_id`、DP rank 与各节点 endpoint。
2. 每个节点的 agent 调 `POST /controller/adopt_instance` 注册本节点。
3. Controller 按 `job_name` 聚合多节点；全部就绪后把实例交给 `InstanceManager`，并通过 `EventPusher` 通知 Coordinator。
4. agent 收到 `state=assembled/active` 后，按 3 秒周期发送 `POST /controller/heartbeat`。
5. 首次全部 endpoint `normal` 的心跳把实例从 `INITIAL` 置为 `ACTIVE`。

## 纳管注册接口

### 请求

```http
POST /controller/adopt_instance
Content-Type: application/json
```

最小请求（单节点，两个 endpoint）：

```json
{
  "job_name": "pd-decode-0",
  "model_name": "qwen3-8b",
  "role": "decode",
  "parallel_config": {"dp_size": 2, "tp_size": 1},
  "pod_ip": "10.0.0.21",
  "agent_port": "1027",
  "agent_type": "external",
  "agent_capabilities": ["status"],
  "endpoints": [
    {"business_port": "8000"},
    {"business_port": "8001"}
  ]
}
```

```bash
curl -X POST http://<controller-host>:1026/controller/adopt_instance \
     -H 'Content-Type: application/json' \
     -d @adopt.json
```

字段说明：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `job_name` | string | 是 | 逻辑实例名，多节点组装的聚合键；同一实例所有节点必须一致 |
| `instance_id` | int | 否 | 全局实例 ID；省略时 Controller 分配并通过响应返回 |
| `model_name` | string | 是 | 对外模型名 |
| `engine_type` | string | 否 | `vllm`（默认）或 `sglang`；`agent_type=external` 时仅支持 `vllm` |
| `role` | string | 是 | `prefill` / `decode` / `union` / `encode` |
| `parallel_config` | object | 是 | 最小只需 `dp_size`（必须 ≥1）；`world_size` 按 `dp_size*pcp*tp*pp` 推导，`local_world_size` 按 `pcp*tp*pp` 推导 |
| `nnodes` | int | 否 | 跨节点 PCP 的节点数，默认 1；DP 多 Pod 时保持 1 |
| `enable_multi_endpoints` | bool | 否 | 多 endpoint 模式，默认 `true`；三方实例建议保持 `true` |
| `pod_ip` | string | 是 | agent 所在 Pod/节点 IP；心跳的 `ip` 必须与之一致 |
| `agent_port` | string | 是 | agent 管理端口（兼容旧字段名 `nm_port`） |
| `agent_type` | string | 否 | 纳管接口只接受 `external`；`node_manager` 保留给原生 NodeManager 的 `register/reregister` 路径 |
| `agent_capabilities` | string[] | 否 | Controller 可调用的回调：`status` / `stop` / `engine_restart` / `engine_ft`；省略时仅 `status` |
| `node_rank` | int | 否 | `nnodes>1` 时为 PCP 组内 rank，必须满足 `0 <= node_rank < nnodes`（0 为主，非 0 为 headless）；`nnodes=1` 时为 Pod 序号 |
| `device_num` | int | 否 | 本节点容器内可见 NPU 数；用于构造设备归属。`enable_multi_endpoints=false` 时必填且必须 >0 |
| `endpoints` | array | 是 | 本节点管理的引擎端点，最小只需 `business_port`；`ip` 默认填 `pod_ip`。`nnodes=1` 的多 endpoint 模式下，本请求 endpoint 数不能超过 `dp_size` |
| `dispatch_capabilities` | string[] | 否 | Coordinator 调度计划；一般无需配置，空列表按 handoff 默认处理 |
| `ft_capability` | object | 否 | 引擎 FT 能力；不声明等价于全部 `false`，仅基础 RAS |

> 纳管接口只接受 `agent_type=external`，不会提供 `node_manager` 的默认能力集。
> 需要 stop / restart / FT 的三方 agent 必须在 `agent_capabilities` 中显式声明。
> 声明 `engine_ft` 时还必须提供 `ft_capability.enabled=true`，并为每个 endpoint 显式指定 `id`（FT/DP scale-down 需要 endpoint id 与引擎真实 DP rank 一致）。

`dispatch_capabilities` 取值：

| 值 | 含义 |
|----|------|
| `prefill_handoff_decode` | P→D KV handoff（默认；空列表按此兜底） |
| `concurrent_engine_sync` | trigger / layerwise 同步 |
| `decode_colocation` | Decode 可本地执行裸请求 |

`ft_capability` 字段（启用 `engine_ft` 时必须显式配置且 `enabled=true`）：

| 字段 | 说明 | DP scale-down 门控 |
|------|------|--------------------|
| `enabled` | 引擎 FT 是否开启 | 必须 true |
| `scale_down_supported` | 引擎支持 scale_down apply | 必须 true |
| `external_lb` | vLLM 外部 LB 模式 | 必须 true |

> 主线已将 `FtCapabilitySnapshot` 收敛为以上三项；`auto_recovery` / EPLB / 冗余专家等
> 旧字段不再接收，也不需要再上报。

### Endpoint 字段

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `id` | int | 否 | 全局 endpoint 编号；省略时 Controller 分配并在响应返回 |
| `ip` | string | 否 | 引擎业务 IP；省略时使用请求里的 `pod_ip`。仅 hostNetwork/代理/多网卡等特殊场景需要覆盖 |
| `business_port` | string | 是 | 引擎 HTTP 业务端口 |
| `bootstrap_port` | int | 否 | SGLang PD bootstrap 端口 |
| `kv_events_port` | int | 否 | KV events 端口 |
| `kv_replay_port` | int | 否 | KV replay 端口 |
| `device_infos` | array | 否 | 一般不需要填；仅当容器可见 NPU 号非连续时覆盖。`device_id` 可传字符串或整数；`rank_id` 可选且会被 Controller 重算 |
| `headless` | bool | 否 | 兼容字段；Controller 只按 `nnodes/node_rank` 推导，`nnodes=1` 或单 endpoint 模式下恒为 `false` |

#### endpoint id 分配

- 请求里给了 `id`：Controller 直接采用，并校验同一实例内唯一。
- 省略 `id`：Controller 按 `job_name` 内空闲编号顺序分配（从 0 开始），在响应 `endpoints[].id` 返回，agent 必须用它发送心跳。
- 启用 `engine_ft` 或 `enable_multi_endpoints=false` 时，**必须显式提供 `id`**：
  - FT/DP scale-down 需要 endpoint id 与引擎真实 DP rank 一致。
  - 单 endpoint 模式只把 `id=0` 视为入口，因此请求必须**恰好包含一个** endpoint 且其 `id=0`；其他 id 会被 Controller 拒绝。

#### device_infos 自动构造

Controller 按以下规则构造运行时 `device_infos`，客户端通常无需填写：

```text
E = 本节点 endpoint 数
D = device_num // E            # 要求整除，且必须等于 local_world_size（即 device_num = local_world_size * E）；device_num 省略时 D = local_world_size

对第 k 个 endpoint（请求内顺序），最终 id = endpoint.id：
  device_id = k * D + j        # 容器内本地序号
  rank_id   = endpoint.id * D + j
  j = 0..D-1
```

`D` 与 `local_world_size` 不一致时，Controller 拒绝纳管并返回 400（`invalid_topology`）。

`device_id` 的构造前提是**容器可见 NPU 号连续（0..N-1，device-plugin remap）**。直通物理号（例如 `0,1,12,13`）或单容器 `device_offset` 场景，硬件故障可能归因到错误实例，此时应在 `endpoints[].device_infos` 中显式提供 `device_id`（字符串或整数均可）；即使请求里带了 `rank_id`，Controller 也会忽略并按上述公式重算。

### 响应

```json
{
  "result": 0,
  "job_name": "pd-decode-0",
  "instance_id": 7,
  "state": "assembling",
  "already_managed": false,
  "expected_nodes": null,
  "registered_nodes": 1,
  "expected_endpoints": 2,
  "registered_endpoints": 2,
  "endpoints": [
    {"id": 0, "ip": "10.0.0.21", "business_port": "8000"},
    {"id": 1, "ip": "10.0.0.21", "business_port": "8001"}
  ],
  "heartbeat_interval_seconds": 3,
  "heartbeat_timeout_seconds": 10
}
```

| 字段 | 说明 |
|------|------|
| `state` | `assembling`（等待其他节点）/ `assembled`（已进入实例管理，可开始心跳）/ `active` / `inactive` / `paused` |
| `already_managed` | `true` 表示幂等命中，实例此前已纳管 |
| `endpoints[].id` | 最终 endpoint 编号；agent 心跳必须使用该值 |
| `expected_endpoints` | `nnodes=1` 时的期望 endpoint 数；跨节点 PCP 时为 0 |
| `expected_nodes` | 仅 `nnodes>1` 时有值（`dp_size * nnodes`） |

推荐 agent 启动握手：

1. 发送 adopt，读取 `state`。
2. `assembling`：每 2~5 秒重发 adopt（幂等），直到 `state=assembled|active`。
3. `assembled|active`：开始 3 秒周期心跳。
4. 心跳返回 503：Controller 重启或实例不存在，回到步骤 1。
5. adopt 返回 409：停止重试并上报编排器（ID/拓扑冲突，需要人工修正）。

### 错误码

| HTTP | 场景 | agent 动作 |
|------|------|------------|
| 400 | 字段非法、`dp_size<1`、endpoint 数超过 `dp_size`、`node_rank>=nnodes`、单 endpoint 模式不是 `id=0`、`device_num` 缺失、不整除或与 `local_world_size` 不匹配、`engine_ft` 未给 endpoint id 等 | 修正请求后重试 |
| 409 | `instance_id` / `job_name` / `pod_ip` / endpoint id 冲突，或拓扑（含 `nnodes`、headless、端口、`device_infos`）与首次纳管不一致 | 停止重试并上报编排器 |
| 500 | Controller 内部错误 | 退避重试并告警 |
| 503 | 管理面接口（adopt/heartbeat）不校验 master 角色，非 master 时不返回该码；仅 `GET /readiness` 在非 master（或整体不健康）时返回 503，心跳返回 503 表示实例不存在 | 纳管前先用 `GET /readiness` 确认目标是 master；心跳返回 503 按实例不存在重新 adopt |

错误响应格式：

```json
{
  "detail": {
    "code": 409,
    "message": "instance_id 7 already belongs to job pd-prefill-0",
    "data": {"error": "instance_id_conflict"}
  }
}
```

## 心跳

```http
POST /controller/heartbeat
Content-Type: application/json
```

```json
{
  "job_name": "pd-decode-0",
  "ins_id": 7,
  "ip": "10.0.0.21",
  "status": {"0": "normal", "1": "normal"}
}
```

```bash
curl -X POST http://<controller-host>:1026/controller/heartbeat \
     -H 'Content-Type: application/json' \
     -d @heartbeat.json
```

- `ins_id` 使用 adopt 返回的 `instance_id`。
- `ip` 必须等于纳管时的 `pod_ip`。
- `status` 的 key 是本 Pod 的 endpoint id 集合，必须**精确匹配**；新增或删除 endpoint 前先重新 adopt。
- 心跳周期 3 秒；ACTIVE 状态超时 10 秒，非 ACTIVE 状态超时 300 秒。
- 未知实例返回 503；endpoint 集合不一致返回 500（本次心跳不会部分更新）。

## Controller 回调能力

agent 通过 `agent_capabilities` 声明自己实现了哪些 Controller 回调。未声明的能力对应的恢复动作会被 Controller 跳过并告警。

| 能力 | Controller 调用 | 用途 | 纳管默认 | 原生 NodeManager 默认 |
|------|------------------|------|----------|------------------------|
| `status` | `GET /node-manager/status` | 组装期探活；心跳超时预检；EngineRelaunch 轮询 | ✓ | ✓ |
| `stop` | `POST /node-manager/stop` | 部分节点丢失联锁停机；A2 隔离 | ✗ | ✓ |
| `engine_restart` | `POST /node-manager/engine-restart` | EngineRelaunch 恢复 | ✗ | ✓ |
| `engine_ft` | `/node-manager/fault-tolerance/*` | DP scale-down / fast recovery | ✗ | ✓ |

> 「原生 NodeManager 默认」只适用于 `/controller/register`、`/controller/reregister`。
> 纳管接口固定按 `external` 处理，未显式声明的能力一律不启用。

**`status` 是唯一强制能力**：agent 必须在发送 adopt 前把 HTTP 服务准备好，并能响应：

```http
GET /node-manager/status
200 {"status": true}
```

- 严格模式：全部 endpoint `normal` 才返回 true。
- `?relaxed=true`：没有 `abnormal` 即 true（新拉起、模型加载中的 `initial` 视为恢复中）。
- Controller 与 agent 之间的 HTTP/HTTPS 必须与 Controller 的 `mgmt_tls_config` 保持一致；如 agent 只提供 gRPC/消息总线，需要本地 HTTP shim 适配上述路径。

## 多节点与跨节点 PCP

- **普通 DP 多 Pod**：`nnodes=1`，每个 Pod 上报自己的 endpoint，endpoint id 全局唯一；所有 endpoint 数之和必须等于 `dp_size`。单个请求上报的 endpoint 数不能超过 `dp_size`，跨 Pod 汇总超过 `dp_size` 会被拒绝（400）。
- **跨节点 PCP**：`nnodes>1`，期望节点数为 `dp_size * nnodes`；`node_rank` 为 PCP 组内 rank，必须满足 `0 <= node_rank < nnodes`；`node_rank != 0` 的节点 endpoint 会被标记为 headless（不可路由）。每组必须至少有一个 `node_rank=0` 的节点；如果汇总后所有 endpoint 都是 headless，Controller 会中止组装并记录错误，不会把无入口的实例交给 InstanceManager。
- 同一 `job_name` 的所有节点必须使用一致的 `model_name`/`role`/`engine_type`/`parallel_config`/`nnodes`/`enable_multi_endpoints`/`dispatch_capabilities`/`ft_capability`；不一致返回 409。
- 已接受的重复 adopt 会刷新组装超时；因此某个 Pod 启动较慢时，只要其他 agent 仍在按 2~5 秒周期重发 adopt，实例不会被 `instance_assemble_timeout` 提前清理。

## Controller 重启与幂等

- Controller 重启后，agent 重发 adopt；已恢复的实例返回 `already_managed=true`。
- 首次 adopt 由 Controller 分配的 `instance_id` 和 `endpoints[].id`，agent 必须持久化；重纳管时回传，避免身份/心跳 key 漂移。
- 实例已 `ACTIVE` 时，同 pod_ip + 相同拓扑的重发是幂等成功：Controller 保留已有 endpoint 的 `status` / 心跳时间 / workload，不会把运行态重置回 `INITIAL`；请求中省略的 `bootstrap_port` / KV 端口 / `device_infos` / `device_num` 会沿用已学习值。
- ACTIVE 实例的拓扑变更（endpoint 集合、`nnodes`、headless 属性、业务/引导/端口或 `device_infos` 变化）返回 409，纳管阶段不支持热改拓扑。
- 实例已 `INACTIVE`（或仍在 `assembling`）时，允许复用现有实例并替换该节点 endpoint；替换 Pod 显式上报与被替换 Pod 重叠的 endpoint id 时，Controller 会清理旧 Pod 记录。心跳恢复后实例回到 `ACTIVE`。

## 限制与注意事项

1. **不接管生命周期**：纳管实例不会被 Controller 拉起；`agent_type=external` 默认也不会被 stop/restart，除非显式声明对应能力。
2. **ACTIVE 实例不支持替换节点**：ACTIVE 实例不接受新增 Pod 或拓扑变更；需要先回收旧 Pod 使实例进入 INACTIVE，再重新纳管。组装阶段或 INACTIVE 状态下可替换 Pod，但替换 Pod 应显式上报被替换 Pod 的 endpoint id，Controller 才能识别并清理旧记录。单 endpoint 模式下所有 Pod 的 endpoint id 都是 0，无法据此识别替换 Pod，该模式不支持自动替换。
3. **硬件故障 RAS 依赖 K8s**：Controller 的硬件故障检测来自 K8s Node / Device Plugin ConfigMap；非 K8s 部署只能使用心跳、软件故障上报与告警能力。
4. **精度检测**：依赖客户是否上报精度告警；未接入时该能力不可用。
5. **鉴权**：当前管理面没有 token 鉴权，依赖 `mgmt_tls_config` 与网络隔离；请只在可信网络内开放。
6. **非连续 NPU 号**：如容器可见 NPU 号不是 `0..N-1`，必须显式提供 `device_infos`，否则硬件故障可能归因到错误实例。

## 最小接入检查清单

- [ ] agent 能访问 Controller API 端口（默认 `1026`），TLS 配置一致。
- [ ] 每个节点发送 `POST /controller/adopt_instance`，携带 `job_name`、`model_name`、`role`、`parallel_config`、`pod_ip`、`agent_port`、`endpoints[{ip,business_port}]`。
- [ ] 同一实例各节点的全局字段一致；`node_rank` 在 `nnodes>1` 时满足 `0 <= node_rank < nnodes`。
- [ ] 单 endpoint 模式提供唯一的 `id=0` endpoint，并填写 `device_num>0`。
- [ ] 持久化 adopt 返回的 `instance_id` 与 `endpoints[].id`。
- [ ] 实现 `GET /node-manager/status`。
- [ ] 按 3 秒周期发送 `POST /controller/heartbeat`，`status` 的 id 集合与注册一致。
- [ ] 处理 adopt 的 400/409 与 heartbeat 的 503（重新 adopt）；纳管前用 `GET /readiness` 确认 Controller 是 master。
- [ ] 按需声明 `stop` / `engine_restart` / `engine_ft`。
