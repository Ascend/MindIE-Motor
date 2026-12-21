# 管理接口

本文档介绍Coordinator的管理接口，涵盖管理面API Key认证、启动/存活/就绪探针、健康状态查询、实例查询与刷新、精度告警状态清理及根路径服务信息等接口的请求格式与响应示例，适用于需要对Coordinator进行运维或对接管理面接口的用户。

>[!NOTE] 说明
>
> Kubernetes部署应通过ClusterIP、NetworkPolicy等限制管理端口的访问范围。裸机独立部署如需对外监听，建议同时启用管理面API Key和mgmt_tls_config；API Key负责身份校验，TLS负责防窃听。

## 管理面API Key认证

配置`mgmt_api_key_config.enable_api_key=true`后，下列特权接口必须携带请求头`X-Motor-Management-Key: <key>`：

- `GET /instances`
- `POST /instances/refresh`
- `POST /precision/alarm_cleared`

`/startup`、`/liveness`、`/readiness`和根路径保持免认证，Kubernetes探针无需改动。缺少请求头返回`401`，密钥错误返回`403`。密钥从`mgmt_api_key_config.api_key_file`指定的单行文件读取，不应直接写入JSON配置。API Key本身不加密传输，跨主机访问应同时开启管理面TLS。

## 启动探针接口

**接口功能**

供探针查询服务启动状态。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/startup`

IP与端口参见[管理接口的IP/端口与配置](./README.md#管理接口的ip端口与配置)。

**请求参数**
无

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/startup"
```

**响应示例**

```json
{ "status": "ok", "message": "Coordinator is starting up" }
```

## 存活探针接口

**接口功能**

供探针查询服务存活状态。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/liveness`

IP与端口参见[管理接口的IP/端口与配置](./README.md#管理接口的ip端口与配置)。

**请求参数**
无

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/liveness"
```

**响应示例**

```json
{ "status": "ok", "message": "Coordinator is alive" }
```

## 就绪探针接口

**接口功能**

查询服务是否就绪。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/readiness`

IP与端口参见[管理接口的IP/端口与配置](./README.md#管理接口的ip端口与配置)。

**请求参数**
无

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/readiness"
```

**响应示例**

```json
{ "status": "ok", "message": "Coordinator is ok", "ready": true }
```

>[!NOTE] 说明
>若启用主备模式且当前节点非主节点，返回 `503`，并提示 `Coordinator is not master`。

## 健康状态查询接口

**接口功能**

查询服务的健康状态。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/health`

IP与端口参见[指标接口的IP/端口与配置](./README.md#指标接口的ip端口与配置)。

**请求参数**

无

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/health"
```

**响应示例**

```json
{ "status": "ok", "timestamp": "2026-07-02T10:00:00+00:00" }
```

>[!NOTE] 说明
>`/health` 与 `/metrics` 同挂 Coordinator Observability 端口（`coordinator_obs_port`，默认 `1027`，Kubernetes nodePort `31017`），**不在**管理接口端口（`coordinator_api_mgmt_port`，默认 `1026`）上提供服务。

## 实例查询接口

**接口功能**

查询 Coordinator 当前登记的实例（含 available / unavailable / paused）。
`status` 来自 Controller（或独立注册）推送，熔断不会改写它；`pool` 是 Coordinator 内部池；`circuit_breaker` 是熔断状态机快照；`healthy` 仅当 `pool=available` 且 `status=active` 且熔断`closed` 时为 `true`。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/instances`

实例查询对外服务位于 Coordinator Observability 端口：容器内或裸机默认使用`coordinator_obs_port`（`1027`）；Kubernetes 集群外使用`mindie-motor-coordinator-obs` Service 的 NodePort（默认 `31017`）。原管理接口端口`coordinator_api_mgmt_port`（默认 `1026`）继续保留该接口，仅用于集群内兼容调用。

**请求参数**
无

**使用样例**

```bash
curl -X GET "http://{服务器IP}:31017/instances" \
  -H "X-Motor-Management-Key: <key>"
```

裸机或端口直通部署可使用 `http(s)://{服务器IP}:1027/instances`。未启用`mgmt_api_key_config` 时无需携带上述请求头。

独立部署也可用：

```bash
python3 -m motor.coordinator.register list
```

**响应示例**

```json
{
  "count": 2,
  "instances": [
    {
      "id": 7,
      "role": "decode",
      "job_name": "Qwen3-8B-decode-10.10.0.12-8000",
      "model_name": "Qwen3-8B",
      "engine_type": "sglang",
      "dispatch_capabilities": ["concurrent_engine_sync"],
      "status": "active",
      "pool": "available",
      "healthy": true,
      "circuit_breaker": {
        "state": "closed",
        "trip_count": 0,
        "failure_count": 0,
        "current_timeout": 0.0
      },
      "endpoints": [
        {
          "id": 0,
          "ip": "10.10.0.12",
          "business_port": "8000",
          "headless": false,
          "bootstrap_port": null
        }
      ]
    },
    {
      "id": 42,
      "role": "prefill",
      "job_name": "Qwen3-8B-prefill-10.10.0.11-8000",
      "model_name": "Qwen3-8B",
      "engine_type": "sglang",
      "dispatch_capabilities": ["concurrent_engine_sync"],
      "status": "active",
      "pool": "available",
      "healthy": true,
      "circuit_breaker": {
        "state": "closed",
        "trip_count": 0,
        "failure_count": 0,
        "current_timeout": 0.0
      },
      "endpoints": [
        {
          "id": 0,
          "ip": "10.10.0.11",
          "business_port": "8000",
          "headless": false,
          "bootstrap_port": 9100
        }
      ]
    }
  ]
}
```

**输出说明**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| count | int | 当前登记的实例数量。 |
| instances | array | 实例摘要列表，按 `role`、`id` 排序。 |
| instances[].id | int | 实例 ID。独立部署注册时由 `role` + 排序后的完整 endpoint 组派生。 |
| instances[].role | string | 实例角色：`prefill` / `decode` / `union`。 |
| instances[].job_name | string | 实例作业名。 |
| instances[].model_name | string | 模型名。 |
| instances[].dispatch_capabilities | string[] | 实例已登记的调度能力，如 `concurrent_engine_sync` 或 `prefill_handoff_decode`。空数组表示未显式声明能力。 |
| instances[].status | string | Controller 推送的实例状态，如 `active` / `inactive` / `paused`。熔断不会改写它。 |
| instances[].pool | string | Coordinator 内部池：`available` / `unavailable` / `paused`；查不到归属时为 `unknown`。 |
| instances[].healthy | bool | 仅当 `pool=available` 且 `status=active` 且熔断 `closed` 时为 `true`。 |
| instances[].circuit_breaker | object | 熔断状态机快照。 |
| instances[].circuit_breaker.state | string | `closed`（未熔断）/ `open`（已熔断）。 |
| instances[].circuit_breaker.trip_count | int | 累计 trip 次数。 |
| instances[].circuit_breaker.failure_count | int | 当前连续失败次数。 |
| instances[].circuit_breaker.current_timeout | float | 当前熔断超时秒数。 |
| instances[].engine_type | string | 推理引擎类型 `vllm` / `sglang`；未设置时输出 `vllm`。删除 SGLang Prefill 时 CLI 用它回填请求的引擎类型。 |
| instances[].endpoints | array | 该实例下的业务 endpoint；当前独立部署按每原生实例一个 HTTP 端点登记，多 DP KV 亲和暂不支持。 |
| instances[].endpoints[].ip | string | 引擎主机 IP。 |
| instances[].endpoints[].business_port | string | 引擎 HTTP 端口。 |
| instances[].endpoints[].bootstrap_port | int \| null | SGLang Prefill 的 bootstrap 会合端口；非 SGLang Prefill 为 `null`。删除 SGLang Prefill 时 CLI 用它补齐按端点删除所需的身份字段。 |

## 实例刷新接口

**接口功能**

刷新Coordinator中的实例列表（add/del/set）。

**接口格式**

请求类型：**POST**
> URL：`http(s)://{IP}:{Port}/instances/refresh`

IP与端口参见[管理接口的IP/端口与配置](./README.md#管理接口的ip端口与配置)。

请求头：

- 必选：`Content-Type: application/json`
- 启用管理面 API Key 时必选：`X-Motor-Management-Key: <key>`

**请求参数**

| 参数名 | 类型 | 说明 |
|---|---|---|
| event | string | 必选；事件类型：`add` / `del` / `set`。 |
| instances | array | 必选；实例列表。 |

**使用样例**

>[!NOTE] 说明
>
>- 请求体必须为JSON格式，且大小不得超过10MB。
>- `Endpoint` 注册协议已删除不再使用的 `mgmt_port`，并严格拒绝未知字段。Controller、Coordinator 和 NodeManager 必须同步升级，不支持新旧组件混合运行。

```bash
curl -X POST "http://{IP}:{Port}/instances/refresh" \
  -H "Content-Type: application/json" \
  -H "X-Motor-Management-Key: <key>" \
  -d '{
    "event": "add",
    "instances": [
      {
        "job_name": "test-job",
        "model_name": "test-model",
        "id": 1,
        "role": "prefill",
        "endpoints": {
          "192.168.1.1": {
            "0": {
              "id": 0,
              "ip": "192.168.1.1",
              "business_port": "8080",
              "bootstrap_port": 21000
            }
          }
        }
      }
    ]
  }'
```

**响应示例**

```json
{
  "request_id": "refresh_request",
  "status": "success",
  "message": "Instance refresh completed",
  "data": {
    "timestamp": "2026-01-29T12:00:00+00:00",
    "event_type": "add",
    "instance_count": 1
  }
}
```

**输出说明**

`instances[].endpoints` 中的 `bootstrap_port` 为可选字段，仅用于 SGLang PD 原生 bootstrap
对接。

| 参数名 | 类型 | 说明 |
|---|---|---|
| request_id | string | 请求标识。 |
| status | string | 请求状态。 |
| message | string | 响应消息。 |
| data | object | 响应数据。 |
| data.timestamp | string | 事件时间。 |
| data.event_type | string | 事件类型，与请求`event`对应。 |
| data.instance_count | integer | 实例数量。 |

### External Deployer 精简实例事件

Coordinator 独立部署复用同一 URL，支持 `event=set/add/del` 的精简协议。原 Controller
完整协议保持不变。请求满足以下任一条件时按精简协议解析：顶层包含 `model_name`、
`dispatch_capabilities` 或 `engine_type`；或 `instances[].endpoints` 为
`[{"address": "host:port"}]` 数组且实例不含 `job_name`。未命中上述形态时按 Controller
完整协议解析。同一请求混用两种实例形态时返回错误。

精简请求顶层字段：

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| event | string | 是 | `set` 全量替换、`add` 加入纳管、`del` 踢出纳管。 |
| model_name | string | 否（多模型时必填） | 单模型时可省略，Coordinator 从第一个可达引擎 `/v1/models` 自动发现；引擎返回多个模型时必须显式指定。若 Coordinator 配置了 `motor_coordinator_config.aigw.id`，须与其一致（忽略大小写）。 |
| dispatch_capabilities | string | 否 | 仅允许 `prefill_handoff_decode`（默认，handoff）与 `concurrent_engine_sync`（trigger/sync）。`decode_colocation` 等其余值会被拒绝。`engine_type=sglang` 时内部统一为 `concurrent_engine_sync`（显式传入其他值会被拒绝），与标准链路 SGLang 调度能力一致。 |
| engine_type | string | 否 | 默认 `vllm`；支持 `vllm` 与 `sglang`，所有实例必须同引擎。 |
| instances | array | 是 | 待全量或增量处理的实例。 |
| instances[].id | integer | 是 | 全局唯一实例 ID，必须大于 0。 |
| instances[].role | string | 是 | 仅支持 `prefill` 或 `decode`。 |
| instances[].endpoints | array | 是 | 至少一个业务 Endpoint；当前独立部署按每原生实例一个 HTTP 端点登记，多 DP KV 亲和暂不支持。 |
| instances[].endpoints[].id | integer | 是 | 实例内 DP 序号，整数 ≥ 0；同一实例内不可重复。 |
| instances[].endpoints[].address | string | 是 | 引擎 `host:port`；IPv6 使用 `[addr]:port`。 |
| instances[].endpoints[].bootstrap_port | integer | 否 | SGLang PD bootstrap 会合端口（引擎 `--disaggregation-bootstrap-port`），1-65535。仅 `engine_type=sglang` 的 prefill 端点可携带且必填；`set/add` 时 decode 端点携带会被拒绝（`del` 时允许携带，用于删除身份匹配）；`set/add` 时非 sglang 引擎携带也会被拒绝（`del` 时允许携带，用于删除身份匹配）。**按端点删除（del）时该端口参与删除身份匹配**：缺失返回 400，与注册时的值不一致返回 409。 |

```json
{
  "event": "set",
  "model_name": "qwen3-8b",
  "instances": [
    {
      "id": 1,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.11:8000"}
      ]
    },
    {
      "id": 2,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.12:8000"}
      ]
    },
    {
      "id": 3,
      "role": "decode",
      "endpoints": [
        {"id": 0, "address": "10.0.0.21:8000"}
      ]
    }
  ]
}
```

Coordinator 会生成 `job_name`、`status` 和 `parallel_config` 等内部字段。省略`model_name` 时由引擎 `/v1/models` 自动发现；省略 `dispatch_capabilities` 与`engine_type` 时分别默认为 `prefill_handoff_decode` 与 `vllm`。`add/del` 只改变Coordinator 纳管状态，不管理 P/D 生命周期；重启后必须由 External Deployer重放完整 `set`。为避免同一实例 ID 误删已更新的实例，`del` 必须携带与注册时一致的
`role` 和 Endpoint 物理身份（外部协议中为 `address`）；不一致时接口返回HTTP 409。

## 精度告警状态清理接口

**接口功能**

清理 Coordinator 调度器中指定 P/D 实例组的精度告警状态。该接口供 Controller/运维编排在精度告警已处理后调用，不负责终止实例。

**接口格式**

请求类型：**POST**
> URL：`http(s)://{IP}:{Port}/precision/alarm_cleared`

IP与端口参见[管理接口的IP/端口与配置](./README.md#管理接口的ip端口与配置)。

请求头：

- 必选：`Content-Type: application/json`
- 启用管理面 API Key 时必选：`X-Motor-Management-Key: <key>`

**请求参数**

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| d_instance_id | integer | 是 | Decode 实例 ID。 |
| p_instance_id | integer | 否 | Prefill 实例 ID；不传表示仅按 Decode 实例清理。 |

**使用样例**

```bash
curl -X POST "http://{IP}:{Port}/precision/alarm_cleared" \
  -H "Content-Type: application/json" \
  -H "X-Motor-Management-Key: <key>" \
  -d '{"d_instance_id": 2, "p_instance_id": 1}'
```

**响应示例**

```json
{
  "request_id": "precision_alarm_cleared",
  "status": "success",
  "message": "Precision alarm state cleared",
  "data": {"dismissed": true}
}
```

## DP 扩容恢复接口

**接口功能**

减卡缩容之后，触发实例扩容恢复。扩容开关 `enable_dp_scale_up` 必须与缩容开关 `enable_dp_scale_down` 同时开启，该接口才可用。

**接口格式**

请求类型：**POST**
> URL：`http(s)://{IP}:{Port}/controller/fault_tolerance/recover`

IP为 Controller 服务地址，端口为 [user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_controller_config) 中 `controller_api_port`，默认 `1026`。

**请求参数**
无

**使用样例**

```bash
curl -X POST "http://{IP}:{Port}/controller/fault_tolerance/recover"
```

**响应示例**

```json
{
  "code": 200,
  "message": "scale-up accepted via /scale_elastic_ep after empty-shell recycle",
  "data": {
    "instances": [
      {"instance_id": 1, "action": "scale_up"}
    ]
  }
}
```

**常见错误**

| HTTP 状态码 | 说明 |
|---|---|
| 400 | 开关未开。故障自愈或缩容开关未开时返回 `DP scale-down is not enabled`；扩容开关未开时返回 `DP scale-up is not enabled`。 |
| 404 | 无可恢复实例。没有处于缩容后状态的实例时返回 `no recoverable instance (need scaled-down state)`；找不到故障实例时返回 `no faulted instance to recover`。 |
| 409 | 已有恢复进行中，返回 `recovery already in progress`。 |

## 原地 PD 角色切换接口

**接口功能**

在 Docker-only 多容器部署模式下，保持**总 Pod 数不变**（允许 P/D 单实例 Pod 数不等，满足 `ΔP × single_p_instance_pod_num + ΔD × single_d_instance_pod_num = 0`）、不重启 `NodeManager`、不重建或启停容器的前提下，将部分富余角色的实例原地切换为另一角色（例如 `2P2D` 调整为 `1P3D`）。接口同步执行至停旧引擎、重载角色并触发原生注册后返回各实例结果；后续实例组装、启动与就绪由原生注册链路异步完成（可通过 `GET /instances` 观察）。原理说明参见[原地 PD 角色切换设计文档](../../design/pd_role_switch.md)。

使用前提约束：

- 面向 Docker-only 多容器部署：入口校验 `deploy_mode` 不为 `single_container`、`motor_deploy_config.container_restart_managed` 不为 `true`；不依据 Kubernetes 环境变量拦截。
- `user_config.json` 中同时配置 `motor_engine_prefill_config` 与 `motor_engine_decode_config`。
- 单 Pod NPU 数一致且大于 0（`p_pod_npu_num == d_pod_npu_num`）；允许 `single_p_instance_pod_num != single_d_instance_pod_num`，但必须满足总 Pod 数守恒，且目标 P/D 实例数均 $\ge 1$。
- 配比以当前 **`ACTIVE`** 的 P/D 实例为基数：非 `ACTIVE` 实例（`INITIAL`/`INACTIVE`/`PAUSED`）不参与统计、也不会被本接口触碰；这些实例恢复为 `ACTIVE` 后集群实际配比可能偏离本次请求值，需要重新下发。
- 目标 `NodeManager` 不可达时，对应实例执行失败并在 `data.instances[]` 返回具体错误。

**接口格式**

请求类型：**POST**
> URL：`http(s)://{IP}:{Port}/controller/pd_switch`

IP 为 Controller 服务地址，端口为 [user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_controller_config) 中 `controller_api_port`，默认 `1026`。启用 `mgmt_tls_config.enable_tls=true` 时需使用 `https`。

**请求参数**

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| p_instances_num | integer | 是 | - | 目标 Prefill 实例数量，须 $\ge 1$。 |
| d_instances_num | integer | 是 | - | 目标 Decode 实例数量，须 $\ge 1$，且需与 `p_instances_num` 一起满足总 Pod 数守恒。 |
| drain_timeout_sec | float | 否 | `15.0` | 停止旧引擎进程前等待在途请求排空的最大超时时间（秒），范围 `[0.0, 300.0]`；传 `0` 跳过排空直接停旧进程。 |

**使用样例**

```bash
curl -X POST "http://{IP}:{Port}/controller/pd_switch" \
  -H "Content-Type: application/json" \
  -d '{"p_instances_num": 1, "d_instances_num": 3, "drain_timeout_sec": 15.0}'
```

**响应示例**

```json
{
  "code": 200,
  "message": "PD switch succeeded: 1/1 instance(s) switched",
  "data": {
    "status": "succeeded",
    "message": "PD switch succeeded: 1/1 instance(s) switched",
    "instances": [
      {
        "job_name": "decode-sw-a1b2c3d4",
        "old_instance_ids": [2],
        "from_role": "prefill",
        "to_role": "decode",
        "success": true,
        "error": null
      }
    ]
  }
}
```

**输出说明**

| 参数 | 类型 | 说明 |
|---|---|---|
| code | int | 业务状态码，`200` 表示全部切换目标成功，部分或全部失败返回 `500`。 |
| message | string | 总体执行摘要信息。 |
| data.status | string | 切换总结果：`succeeded` / `partial_failed` / `failed`。 |
| data.instances | array | 本次切换产生的新实例明细列表；若当前集群已满足目标配比则返回空列表 `[]`。 |
| data.instances[].job_name | string | 切换后重新分配的实例作业名，格式 `<role>-sw-<8 位随机十六进制>`；旧名不再保留。无法凑成完整实例的多余 Pod 以空串返回。 |
| data.instances[].old_instance_ids | array | 该条目消费的旧实例 ID 列表；对称场景长度为 1，多合场景可能包含多个旧实例。 |
| data.instances[].from_role | string | 原角色（`prefill` / `decode`）。 |
| data.instances[].to_role | string | 目标角色（`prefill` / `decode`）。 |
| data.instances[].success | bool | 该实例是否成功停旧引擎、重载角色并触发重新注册。 |
| data.instances[].error | string \| null | 失败时的具体错误原因；成功时为 `null`。 |

**常见错误**

| HTTP 状态码 | 说明 |
|---|---|
| 400 | 请求参数格式或取值非法（如目标数为 0），或违背非 `single_container`、`container_restart_managed` 不为 `true`、双角色配置完整、单 Pod NPU 数一致或总 Pod 数守恒约束。 |
| 409 | 已有 PD 切换正在执行（`PD switch is already in progress`），或目标实例无已注册 `NodeManager`。 |
| 500 | 切换执行阶段部分或全部实例失败（不做自动回滚），响应体 `data.status` 为 `partial_failed` 或 `failed`，`data.instances[]` 返回各实例具体 `error`。 |
| 503 | 开启 Controller 主备模式且当前节点处于 standby 状态（`This controller is not master`）。 |

## 根路径服务信息接口

**接口功能**

返回Coordinator服务信息与接口索引。

**接口格式**

请求类型：**GET**
> URL：`http(s)://{IP}:{Port}/`

IP与端口参见[管理接口的IP/端口与配置](./README.md#管理接口的ip端口与配置)。

**请求参数**
无

**使用样例**

```bash
curl -X GET "http://{IP}:{Port}/"
```

**响应示例**

```json
{
  "service": "Motor Coordinator Management Server",
  "version": "1.0.0",
  "description": "Management plane: liveness, startup, readiness, metrics, instance list/refresh",
  "endpoints": {
    "GET /liveness": "liveness check",
    "GET /startup": "startup probe",
    "GET /readiness": "readiness check",
    "GET /instances": "list registered instances",
    "POST /instances/refresh": "refresh instances",
    "POST /precision/alarm_cleared": "clear precision alarm scheduler state"
  }
}
```

**输出说明**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| service | string | 服务名称。 |
| version | string | 服务版本号。 |
| description | string | 服务描述。 |
| endpoints | object | 接口索引信息，以 `HTTP方法 路径` 为键，说明为值。 |
