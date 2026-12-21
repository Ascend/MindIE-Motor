# 原地 PD 角色切换设计文档

面向 Docker-only 多容器部署场景，MindIE Motor 提供基于控制面的**原地 PD 角色切换（In-Place PD Role Switch）**能力：在**总 Pod 数不变**（允许 P/D 单实例 Pod 数不等，满足 `ΔP × p_pod_num + ΔD × d_pod_num = 0`）、**不重启 `NodeManager`、不对容器执行重建或启停操作**的前提下，通过同步运维接口 `POST /controller/pd_switch` 手动调整集群中 Prefill 与 Decode 实例配比（例如 `2P2D → 1P3D` 或 `1P3D → 2P2D`）。

本文档说明该特性的适用边界、整体交互时序、关键架构决策及接口契约。

---

## 1. 背景与设计目标

在 Docker-only 多容器部署模式（每实例由一个或多个独立推理容器组成，容器内运行常驻 `NodeManager`）下，不存在 Kubernetes 的 Pod 编排与重建控制器。当在线业务请求特征发生明显变化（如长输入为主转为长输出为主）时，运维人员需要将一部分富余角色实例原地转换为另一角色，以重新平衡 Prefill 与 Decode 算力配比。

**核心设计目标：**

1. **容器零侵入**：不重启/重建 Docker 容器，不重启容器内常驻的 `NodeManager` 进程，仅管理引擎子进程及控制面状态。
2. **配比精确可控**：人工下发目标 `(p_instances_num, d_instances_num)` 后，在满足总实例数相等与拓扑对称约束的前提下确定性收敛到目标配比。
3. **平稳切换、避免流量/状态污染**：切换前停止向待切实例分发新请求并短暂等待在途请求排空；切换过程中阻断误重注册与误重启；新老实例严格隔离。
4. **运维语义简洁**：采用同步调用 + 方法级互斥锁 + 多实例并行推进；单实例失败时不尝试复杂自动回滚，直接如实返回各实例成功/失败明细以便排障或二次下发。

---

## 2. 适用范围与前置约束

特性在控制面入口显式执行快速失败校验（Fail-Fast），仅当以下约束全部满足时才允许切换：

| 维度 | 约束条件 | 原因说明 |
|---|---|---|
| 部署模式 | `deploy_mode != "single_container"`，且 `motor_deploy_config.container_restart_managed != true` | `single_container` 模式多实例共享进程内偏移体系且端口按静态序号划分，不支持原地混切；`container_restart_managed=true` 表示容器退出后由外部监督者重建，与「原地切换、失败不回滚」的语义冲突 |
| 角色配置完整 | `user_config.json` 同时包含 `motor_engine_prefill_config` 与 `motor_engine_decode_config` | `NodeManager` 原地重载配置时需要读取目标角色对应的引擎与并行参数 |
| 实例规格与 Pod 守恒 | `p_pod_npu_num == d_pod_npu_num > 0`；允许 `single_p_instance_pod_num != single_d_instance_pod_num`，但必须满足总 Pod 数守恒 $\Delta P \times p\_pod\_num + \Delta D \times d\_pod\_num = 0$，且目标 P/D 实例数均 $\ge 1$ | 单 Pod 卡数一致即可复用容器；Pod 数不等时释放源实例 Pod 池并按目标实例 Pod 数重分组，分配新 `target_job_name` 完成多合或一拆多 |
| 集群健康态 | 参与配比统计的 P/D 实例必须为 `ACTIVE`（非 `ACTIVE` 实例不计入总数）；目标 `NodeManager` 不可达时该实例执行失败并返回错误 | 非 `ACTIVE` 实例不参与配比计算；失联节点在 RPC 阶段失败而非预检拦截 |

> [!NOTE]
>
> 本特性面向 **Docker-only 多容器部署**设计，K8s 环境应由上层编排器调整副本。但控制面入口**不再**依据 `KUBERNETES_SERVICE_HOST` / `POD_NAMESPACE` 环境变量拦截（实测该判断在部分环境中不可靠），是否允许切换仅由上表中来自 `user_config.json` 的判据决定。

---

## 3. 架构交互与状态时序

整个切换由 Controller 的 `PDSwitchManager` 同步编排，通过 `ThreadPoolExecutor` 对所有待切换实例并发执行，每个实例内部的节点操作亦并发下发。

```mermaid
sequenceDiagram
    autonumber
    actor Operator as 运维调用方
    participant Ctrl as "Controller (PDSwitchManager)"
    participant IM as "Controller (InstanceManager / InstanceAssembler)"
    participant Coord as Coordinator
    participant NM as "NodeManager (Daemon / Heartbeat)"

    Operator->>Ctrl: "POST /controller/pd_switch {p_instances_num, d_instances_num, drain_timeout_sec}"
    Ctrl->>Ctrl: "抢占方法互斥锁 + 校验 Docker-only/单 Pod NPU 一致/Pod 数守恒（ACTIVE 基数）"

    rect rgb(245, 248, 255)
        Note over Ctrl,NM: Phase 1：隔离停流与在途请求排空
        Ctrl->>NM: "POST /node-manager/pause"
        NM-->>Ctrl: "200 OK (endpoints 置为 PAUSED)"
        Ctrl->>IM: "pause_instance(old_id) -> INSTANCE_PAUSED"
        IM->>Coord: "POST /instances/refresh (PAUSE)"
        opt drain_timeout_sec > 0
            Ctrl->>NM: "POST /node-manager/drain {timeout_sec}"
            NM->>NM: "轮询本地 /metrics (waiting+running == 0 或超时)"
            NM-->>Ctrl: "200 OK {drained, remaining_requests}"
        end
    end

    rect rgb(255, 248, 240)
        Note over Ctrl,NM: Phase 2：移除旧实例，冻结心跳、停旧进程并原地重载后重新注册
        Ctrl->>IM: "remove_instance(old_id) -> INSTANCE_REMOVED"
        IM->>Coord: "POST /instances/refresh (DEL)"
        Ctrl->>NM: "POST /node-manager/switch-role {target_role}"
        NM->>NM: "1. freeze_heartbeat + pause EngineFt"
        NM->>NM: "2. NativeEngineService.stop() 停止旧引擎进程组"
        NM->>NM: "3. 仅在内存刷新 ROLE/env，从内存 user_config 重建角色配置并复用原端口"
        NM->>NM: "4. 刷新 Daemon/EngineFt/RegisterManager/HeartbeatManager"
        NM->>IM: "5. POST /controller/register (复用原生注册)"
        NM-->>Ctrl: "200 OK {status, role}"
    end

    Ctrl-->>Operator: "200 / 500 返回各新实例 {job_name, old_instance_ids, from_role, to_role, success, error}"

    rect rgb(240, 255, 245)
        Note over IM,NM: Phase 3（异步后台）：原生 InstanceAssembler 组装新实例、下发 start 并恢复心跳
        IM->>IM: "InstanceAssembler 攒齐节点、分配新 id、add_instance(INITIAL)"
        IM->>NM: "POST /node-manager/start (StartCmdMsg)"
        NM->>NM: "pull_engine(新 role) + update_endpoint + unfreeze_heartbeat"
        NM-->>IM: "200 OK {}"
    end

    Note over NM,Coord: 异步后台加载：INITIAL 心跳 -> 就绪后 NORMAL -> ACTIVE -> Coordinator ADD
```

---

## 4. 关键架构决策与设计取舍

### 4.1 为什么必须由 NodeManager 冻结心跳与状态探测

若只在 Controller 侧移除旧实例而不冻结 `NodeManager` 心跳，在停旧进程和重载配置的窗口期内：

- `HeartbeatManager` 上报的旧 `instance_id` 心跳会被 Controller 以 `503` 拒绝，触发 `NodeManager` 自动 `_reregister()`，导致 Controller 用**旧角色**将该实例重新装配回集群（幽灵复活）。
- 引擎进程停止期间的状态探测会产生无效 `ABNORMAL` 计数，触发心跳仲裁误上报或 `EngineFtManager` 误报故障。

因此，`switch_role` 的第一步同时冻结心跳上报/探测（`_heartbeat_frozen`）并暂停旧的 `EngineFtManager` 轮询：冻结期间状态探测直接返回，`HeartbeatManager` 不会产出 `ABNORMAL` 状态，心跳仲裁读不到异常端点；随后 `apply_role_switch_config` 清空旧端点并递增 `_endpoints_generation`，仲裁计数随之重置。直到 Phase 3 收到新实例的 `StartCmdMsg` 并调用 `update_endpoint(start_msg)` 后再在 `/node-manager/start` 内执行 `unfreeze_heartbeat()`。

此外，`HeartbeatManager` 收到 503 时，若心跳已冻结或当前全部 endpoint 均为 `PAUSED`，只记录日志而不再触发 `_reregister()`：切换流程中 Controller 先移除旧实例、再下发 `switch-role`，该判断消除了"移除后、冻结前"窗口内旧角色被重新装配的幽灵复活路径。

### 4.2 为什么采用 `NM.pause` → `IM.pause_instance` → `NM.drain` 的隔离排空顺序

1. **`NM.pause` 先于 `IM.pause_instance`**：Controller 状态机存在 `(PAUSED, INSTANCE_NORMAL) → ACTIVE` 的转换。先在 `NodeManager` 侧把所有 endpoint 置为 `PAUSED`，再由 Controller 标记实例 `PAUSED` 并推送 `PAUSE` 给 Coordinator，可确保过渡期心跳携带的仍然是 `PAUSED` 状态，不会把实例意外切回 `ACTIVE`。
2. **复用 `/metrics` 指标做本地短时 Drain**：Docker-only 部署没有 Kubernetes `PreStop` 钩子。由 `NodeManager` 直接复用本地已有的 `metrics_target` 与引擎探针 `tls_config`，沿用与 `prestop.py` 相同的 Prometheus 指标名（vLLM 为 `vllm:num_requests_waiting + vllm:num_requests_running`，SGLang 为 `sglang:num_waiting_reqs + sglang:num_running_reqs`）轮询等待在途请求完成或超时放行，无需向 Controller 引入引擎 TLS/指标解析逻辑，也支持调用方传 `drain_timeout_sec=0` 跳过等待。

### 4.3 为什么先 `remove_instance(old_id)` 再由 NodeManager 重新注册

在调用 `NodeManager` `/node-manager/switch-role` 前先由 Controller 执行 `InstanceManager.remove_instance(old_id)` 并推送 Coordinator `DEL`：

- `NodeManager` 停旧引擎、重载新角色配置后，直接复用原生 `RegisterManager.post_register_msg()` 向 Controller 发送 `POST /controller/register`；
- 因旧实例已从 `InstanceManager` 移除，`InstanceAssembler._eval_register_status(job_name)` 返回 `NOT_REGISTERED`，直接复用冷启动组装流水线（分配新 `instance_id`、等齐多机节点、下发 `StartCmdMsg`），无需维护第二套切换组装逻辑。

### 4.4 为什么分配新的递增 `instance_id` 并重新分配 `job_name`

切换不重建容器，但控制面会为切换后的实例**重新分配 `job_name`**（`<role>-sw-<8 位随机十六进制>`），并由 `InstanceAssembler` 分配**新的递增 `instance_id`**，执行**先 `DEL` 旧 ID、后 `ADD` 新 ID**：

- **统一多合/一拆多的命名**：Pod 数不等时需要跨旧实例重组，新实例可能由多个旧实例的 Pod 组成，没有天然可继承的名称；统一分配新名可让对称与非对称场景共用同一套注册流程。
- **避免重名冲突**：随机后缀不会与历史实例名、装配中的临时名或并发注册冲突；切换完成后旧名从 Controller / Coordinator 消失，不存在"同名覆盖"。
- **避免 `409` 与角色冲突**：Coordinator 拒绝同 ID 重复注册，且 `EventPusher` 针对 `live_id > removed_id` 的保护依赖新实例拥有更大的 `instance_id` 才能防止延迟到达的 `DEL` 误删新实例。
- **隔离共享状态表**：Coordinator 调度热路径（`kv_usage`、DP 统计、熔断器、会话亲和映射等）均以 `instance_id` 为键；换发新 ID 可保证切换后新角色从零开始建立状态，零残留串扰。

> [!NOTE]
> `job_name` 每次切换都会变化且后缀随机，运维脚本、日志检索与监控对接应以 `instance_id` 或接口返回的最新 `job_name` 为准，不要假设名称跨切换稳定。

### 4.5 为什么复用原容器端口且不改写磁盘上的 `env.json`

- **端口复用（同机多引擎容器避让）**：在宿主机 host 网络共享 IP 部署多个容器时，部署工具仅为容器初始角色配置段注入了错开冲突的 `node_manager_port`、`base_port`、`kv_port` 与 `dp_rpc_port`（`--base-port`、`--kv-port`、`--data-parallel-rpc-port`）；另一角色配置段可能保留默认值。`Daemon.switch_role` 在重载新角色 `NodeManagerConfig` 前捕获容器当前生效端口，并在重载后回填复用（同时通过 `NativeEngineService.reconfigure()` 透传 `kv_port` 与 `dp_rpc_port`），从机制上避免同机切换后的端口碰撞。

> [!NOTE]
> 当目标角色单容器 `endpoint_num` 小于等于原角色时，复用后的 `base_port` 区间完全落在原已分配范围之内；若目标角色 `endpoint_num` 严格更大且同机容器端口紧邻排布，仍需确保高位新增端口未被邻近容器占用。

- **环境变量仅内存生效**：`Daemon` 只读读取 `env.json`（若存在）移除旧角色特有环境变量并注入目标角色 `motor_engine_{target_role}_env` 到当前进程 `os.environ`（新拉起的引擎子进程继承该环境），**不改写磁盘上的 `env.json`**，避免多容器共享同一宿主配置挂载目录时互相覆盖污染。

### 4.6 为什么采用同步调用、简单方法锁与无回滚策略

`POST /controller/pd_switch` 定位为低频运维管理接口：

- **同步直出结构化结果**：同步执行到所有目标 `NodeManager` 完成停旧引擎、重载配置并成功向 Controller 触发原生 `/controller/register` 为止（后续 `InstanceAssembler` 异步组装并下发 `/node-manager/start`，引擎模型加载与就绪由正常心跳完成 `INITIAL → ACTIVE` 并推送 Coordinator `ADD`，通过现有 `GET /instances` 观察），避免引入异步任务状态机与轮询接口。
- **方法级互斥**：`PDSwitchManager` 使用非阻塞互斥锁防并发重入，冲突直接返回 HTTP `409`；`Daemon.switch_role` 仅校验是否有引擎重启正在进行，冲突时同样返回 `409`。
- **并行执行、Fail-Fast 无回滚**：若单次需要切换多个实例，各实例通过线程池并发切换；任一实例失败直接捕获异常并在响应中如实标明 `success: false` 与具体 `error`，不做复杂自动回滚，确保故障现场清晰、排障直接。

---

## 5. 接口契约

### 5.1 Controller：`POST /controller/pd_switch`

- **请求体（`PDSwitchMsg`）**：

  ```json
  {
    "p_instances_num": 1,
    "d_instances_num": 3,
    "drain_timeout_sec": 15.0
  }
  ```

  - `p_instances_num` / `d_instances_num`：`int >= 1`，二者需满足总 Pod 数守恒 `ΔP × p_pod_num + ΔD × d_pod_num = 0`（原始实例数均以 `ACTIVE` 实例为基数）。
  - `drain_timeout_sec`：`float`，范围 `[0.0, 300.0]`，默认 `15.0`；传 `0` 跳过在途请求排空直接停进程。

- **HTTP 状态码与响应语义**：

  - `200 OK`：全部目标实例成功停旧引擎、重载角色并触发原生注册（或当前已满足目标配比），返回 `data.status = "succeeded"` 及 `data.instances` 列表（每条为新实例：`job_name`、`old_instance_ids`、`from_role`、`to_role`、`success`、`error`）。
  - `400 Bad Request`：请求参数非法，或环境/拓扑违反 Docker-only、单 Pod NPU 数一致或总 Pod 数守恒约束。
  - `409 Conflict`：已有切换任务正在执行，或目标实例无已注册 `NodeManager`。
  - `500 Internal Server Error`：执行阶段部分或全部实例失败，`data.status` 为 `"partial_failed"` 或 `"failed"`，`data.instances[]` 中保留每实例的 `old_instance_ids`、`success` 与 `error`；无法凑成完整目标实例的多余 Pod 会以 `job_name` 为空串的失败项返回。
  - `503 Service Unavailable`：开启主备模式且当前 Controller 为 standby。

### 5.2 NodeManager 内部接口

- `POST /node-manager/drain`：请求体 `{ "timeout_sec": 15.0 }`（支持空体默认 15s），返回 `{ "drained": bool, "remaining_requests": int | null }`。
- `POST /node-manager/switch-role`：请求体 `{ "target_role": "prefill" | "decode", "target_job_name": "<可选，切换后的实例名>", "target_dp_rpc_port": <可选，组内对齐的 DP RPC 端口> }`；未传 `target_job_name` 时沿用当前 `job_name`，传入时同时更新进程环境 `ROLE` / `JOB_NAME` 与重载后的配置；多 Pod 目标实例由 Controller 先切换组内首节点取回其 `dp_rpc_port`，再通过 `target_dp_rpc_port` 统一对齐组内其余节点，避免跨 Pod DP 连接端口不一致。停旧引擎、原地重载角色配置并触发原生注册，成功返回 `{ "status": "ok", "role": "...", "job_name": "...", "dp_rpc_port": int | null }`；目标角色非法返回 `400`，与引擎重启并发冲突返回 `409`。
