# 接口说明

MindIE Motor提供推理[业务接口](#业务接口)、[管理接口](#管理接口)、[指标接口](#指标接口)、[性能采集接口](#性能采集接口)和[观测接口](#观测接口)。

## 业务接口

MindIE Motor提供下列推理业务接口：

- [OpenAI Chat Completion 接口](./service_interfaces.md#openai-chat-completion-接口)：`/v1/chat/completions`
- [OpenAI Responses 接口](./service_interfaces.md#openai-responses-接口)：`/v1/responses`
- [OpenAI Completion 接口](./service_interfaces.md#openai-completion-接口)：`/v1/completions`
- [Anthropic Messages 接口](./service_interfaces.md#anthropic-messages-接口)：`/v1/messages`
- [Anthropic Count Tokens 接口](./service_interfaces.md#anthropic-count-tokens-接口)：`/v1/messages/count_tokens`
- [模型列表查询接口](./service_interfaces.md#模型列表查询接口)：`/v1/models`

### 业务接口的IP/端口与配置

**推理业务接口IP**

- 使用Kubernetes部署时，推理业务接口IP使用主机IP或者域名。
- 在Kubernetes集群内，推理业务接口IP使用`Coordinator`服务的IP。
  - 取值来自于[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_coordinator_config)配置文件中的`coordinator_api_host`配置项。
  - 当配置文件中无此配置项时，则使用`Coordinator`服务部署的环境变量`POD_IP`。
  - 当环境变量`POD_IP`也不存在或为空时，使用默认值`127.0.0.1`。

**推理业务接口端口**

- 使用Kubernetes部署时，推理业务接口端口使用`yaml`文件中`mindie-motor-coordinator-infer`元数据定义的`nodePort`，默认值为`31015`。
  - 当使用CRD模式部署时，`yaml`文件参考[`examples/deployer/yaml_template/infer_service_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/infer_service_template.yaml)。
  - 当使用Multi模式部署时，`yaml`文件参考[`examples/deployer/yaml_template/coordinator_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/coordinator_template.yaml)。
- 在Kubernetes集群内，推理业务接口端口使用[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_coordinator_config)配置文件中`coordinator_api_infer_port`定义的端口。
  - 当配置文件中无此配置项时，使用默认端口`1025`。

## 管理接口

MindIE Motor提供下列管理接口：

- [启动探针接口](./management_interfaces.md#启动探针接口)：`/startup`
- [存活探针接口](./management_interfaces.md#存活探针接口)：`/liveness`
- [就绪探针接口](./management_interfaces.md#就绪探针接口)：`/readiness`，供 ras_monitor 查询业务就绪状态。
- [实例查询接口](./management_interfaces.md#实例查询接口)：`/instances`
- [实例刷新接口](./management_interfaces.md#实例刷新接口)：`/instances/refresh`
- [精度告警状态清理接口](./management_interfaces.md#精度告警状态清理接口)：`/precision/alarm_cleared`
- [DP 扩容恢复接口](./management_interfaces.md#dp-扩容恢复接口)：`POST /controller/fault_tolerance/recover`
- [原地 PD 角色切换接口](./management_interfaces.md#原地-pd-角色切换接口)：`POST /controller/pd_switch`
- [三方引擎纳管接口](../deployment/third_party_engine_integration.md#纳管注册接口)：`POST /controller/adopt_instance`
- [根路径服务信息接口](./management_interfaces.md#根路径服务信息接口)：`/`
- [健康状态查询接口](./management_interfaces.md#健康状态查询接口)：`/health`

>[!NOTE] 说明
>
> - 除实例查询外，管理接口仅限Kubernetes集群内使用，不提供给集群外使用。
> - `/instances` 同时保留在内部管理端口 `1026`，并通过 Coordinator Observability 端口 `1027`（Kubernetes nodePort `31017`）对外提供只读查询。
> - `/health` 与 `/metrics` 同挂 Coordinator Observability 端口（`coordinator_obs_port`，默认 `1027`），**不在**管理接口端口（`coordinator_api_mgmt_port`，默认 `1026`）上，详见[健康状态查询接口](./management_interfaces.md#健康状态查询接口)。
> - `POST /controller/fault_tolerance/recover` 挂在 Controller API 端口（`controller_api_port`，默认 `1026`）。扩容开关 `enable_dp_scale_up` 必须与缩容开关 `enable_dp_scale_down` 同时开启，该接口才可用。
> - `POST /controller/pd_switch` 同样挂在 Controller API 端口（`controller_api_port`，默认 `1026`），仅用于 Docker-only 多容器部署下手动调整 Prefill / Decode 实例配比，详见[原地 PD 角色切换接口](./management_interfaces.md#原地-pd-角色切换接口)。

### 管理接口的IP/端口与配置

**管理接口IP**

- 在Kubernetes集群内，管理接口IP使用Coordinator服务的IP。
  - 取值来自于[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_coordinator_config)配置文件中的`coordinator_api_host`配置项。
  - 当配置文件中无此配置项时，则使用Coordinator服务部署的环境变量`POD_IP`。
  - 当环境变量`POD_IP`也不存在或为空时，使用默认值`127.0.0.1`。

**管理接口端口**

- 在Kubernetes集群内，管理接口端口使用[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_coordinator_config)配置文件中`coordinator_api_mgmt_port`定义的端口。
  - 当配置文件中无此配置项时，使用默认端口`1026`。

## 指标接口

MindIE Motor 的监控指标由 Coordinator 统一汇聚、聚合，通过 Coordinator Observability 端口对外提供。指标接口是**获取指标的唯一推荐途径**：

- [指标查询接口](./metrics_interfaces.md#接口格式)：`/metrics`，支持聚合视图（`full`/`instance`/`role`/`dp`/`node`）与返回格式（Prometheus / OpenTelemetry）。
- [实例查询接口](./management_interfaces.md#实例查询接口)：`/instances`，供运维工具查询实例健康状态。

>[!NOTE] 说明
>
> - 指标由 Coordinator 按周期（默认3秒）从各 Engine 采集并语义化聚合，详情参见[指标接口](./metrics_interfaces.md)。
> - Controller 侧的 `/observability/metrics` 为已弃用的转发接口，**新接入请直接使用本端口**，详见[观测接口](#观测接口)。

### 指标接口的IP/端口与配置

**指标接口IP**

- 使用Kubernetes部署时，指标接口IP使用主机IP或者域名。
- 在Kubernetes集群内，指标接口IP使用Coordinator服务的IP。
  - 取值来自于[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_coordinator_config)配置文件中的`coordinator_api_host`配置项。
  - 当配置文件中无此配置项时，则使用`Coordinator`服务部署的环境变量`POD_IP`。
  - 当环境变量`POD_IP`也不存在或为空时，使用默认值`127.0.0.1`。

**指标接口端口**

- 使用Kubernetes部署时，指标接口端口使用`yaml`文件中`mindie-motor-coordinator-obs`元数据定义的`nodePort`，默认值为`31017`。
  - 当使用CRD模式部署时，`yaml`文件参考[`examples/deployer/yaml_template/infer_service_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/infer_service_template.yaml)。
  - 当使用Multi模式部署时，`yaml`文件参考[`examples/deployer/yaml_template/coordinator_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/coordinator_template.yaml)。
- 在Kubernetes集群内，指标接口端口使用[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_coordinator_config)配置文件中`coordinator_obs_port`定义的端口。
  - 当配置文件中无此配置项时，使用默认端口`1027`。
- 指标接口的TLS由`mgmt_tls_config.enable_tls`控制。

>[!NOTE] 说明
>指标接口端口（`coordinator_obs_port`，默认`1027`）与Controller观测接口端口（`observability_api_port`，默认`1027`）默认值相同，但属于不同组件、不同服务：指标接口位于Coordinator（nodePort `31017`），观测接口位于`Controller`（nodePort `31027`），使用时注意区分。

## 性能采集接口

Profiling（性能采集）由 Coordinator 统一触发，支持按服务、实例、实例内 DP 及 P/D 角色选择采集目标，采集配置及结果使用与指标一致的维度标识：

- [启动采集接口](./profiling_interface.md#post-profilingstart)：`POST /profiling/start`
- [停止采集接口](./profiling_interface.md#post-profilingstop)：`POST /profiling/stop`

>[!NOTE] 说明
>
> - Profiling 接口位于 Coordinator Observability 端口（`coordinator_obs_port`，默认 `1027`；K8s nodePort 默认 `31017`），默认关闭，需配置 `motor_coordinator_config.profiling_config.enable=true` 后生效。
> - 引擎需在 `engine_config` 中配置 `profiler-config`（vLLM Ascend PyTorch Profiler）。引擎调用失败时，该目标返回 `failed`，原因见 `detail`。
> - 采集结果文件由各引擎写入自身 `profiler-config.torch_profiler_dir`，接口返回逐目标的 `service` / `instance_id` / `role` / `dp_rank` 与 `profile_prefix` 用于结果归属。

### 性能采集接口的IP/端口与配置

**IP**：同[指标接口的IP](#指标接口的ip端口与配置)。

**端口**：使用 Coordinator Observability 端口，即 `coordinator_obs_port`（默认 `1027`）或 K8s 中 `mindie-motor-coordinator-obs` 的 `nodePort`（默认 `31017`）。

**TLS 与鉴权**：TLS 由 `mgmt_tls_config.enable_tls` 控制；开启 `mgmt_api_key_config.enable_api_key` 时需携带 `X-Motor-Management-Key`。

## 观测接口

Controller 观测接口提供模型服务清单与告警等运维观测数据（**不含指标**，指标请使用[指标接口](#指标接口)）：

- [模型服务清单查询接口](./observability_interface.md#模型服务清单查询接口)：`/observability/inventory`
- [告警查询接口](./observability_interface.md#告警查询接口)：`/observability/alarms`
- [对接 CCAE 前端平台](./observability_interface.md#对接-ccae-前端平台)

>[!NOTE] 说明
>
> - `/observability/metrics` 已弃用：该接口是转发到 Coordinator `/metrics` 的代理，仅作兼容保留，新接入请直接使用[指标接口](#指标接口)。
> - 观测接口默认关闭，需配置 `observability_config.observability_enable=true` 后生效；主备模式下仅主 Controller 对外提供查询能力。

### 观测接口的IP/端口与配置

**观测接口IP**

- 使用Kubernetes部署时，观测接口IP使用主机IP或者域名。
- 在Kubernetes集群内，观测接口IP使用Controller服务的IP。
  - 取值来自于[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_controller_config)配置文件中的`controller_api_host`配置项。
  - 当配置文件中无此配置项时，则使用`Controller`服务部署的环境变量`POD_IP`。
  - 当环境变量`POD_IP`也不存在或为空时，使用默认值`127.0.0.1`。

**观测接口端口**

- 使用Kubernetes部署时，观测接口端口使用`yaml`文件中`mindie-motor-observability`元数据定义的`nodePort`，默认值为`31027`。
  - 当使用CRD模式部署时，`yaml`文件参考[`examples/deployer/yaml_template/infer_service_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/infer_service_template.yaml)。
  - 当使用Multi模式部署时，`yaml`文件参考[`examples/deployer/yaml_template/controller_template.yaml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/yaml_template/controller_template.yaml)。
- 在Kubernetes集群内，观测接口端口使用[user_config.json配置文件全量参数说明](../configuration/config_reference.md#motor_controller_config)配置文件中`observability_api_port`定义的端口。
  - 当配置文件中无此配置项时，使用默认端口`1027`。

## 安全、认证与限流

- 安全协议：`infer_tls_config.enable_tls` / `mgmt_tls_config.enable_tls` 为 `true` 时，推理/管理接口端口使用 `https`。
- 管理面认证：`mgmt_api_key_config.enable_api_key=true` 时，实例查询、实例刷新、精度告警状态清理和性能采集接口必须携带 `X-Motor-Management-Key`；探针接口免认证。密钥由 `api_key_file` 指定的文件提供。
- 请求头：
  - 必选：`Content-Type: application/json`
  - 可选：API Key
    - 对 `/v1/completions`、`/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/v1/messages/count_tokens` 生效
    - 请求头名称：`api_key_config.header_name`（默认 `Authorization`）
    - 前缀：`api_key_config.key_prefix`（默认 `Bearer`）
- 限流（可选）：`rate_limit_config.enable_rate_limit=true` 时启用，超限返回 `429`。机制与配置见 [服务限流](../features/fault_tolerance/rate_limiting.md)。

## HTTP 错误响应

推理接口与 Controller 的 inventory、metrics 和 alarms 查询接口返回 HTTP `4xx/5xx` 时的响应体处理如下：

- **上游推理引擎错误**：推理接口收到上游推理引擎返回的完整非空 HTTP `4xx/5xx` 响应体时，Motor 原样透传状态码与原始响应体，不做包装、不修改字段，并保留关键响应头（`Content-Type`、`Retry-After`、`Request-Id`、`X-Request-Id`）。
- **Motor 内部错误与 Controller 观测接口错误**：Motor 自身拦截或产生的错误（例如前置入参校验、鉴权、方法不匹配、请求体超限、限流、无可用实例、传输超时、截断兜底，以及 Controller 的 inventory、metrics 和 alarms 查询接口错误）统一返回以下四字段 JSON 结构：

```json
{
  "error": {
    "message": "Service is not available",
    "type": "Service Unavailable",
    "param": null,
    "code": 503
  }
}
```

| 字段 | 说明 |
| --- | --- |
| message | 错误说明。 |
| type | 错误类型。Motor 内部错误使用对应 HTTP 状态短语（例如 `Bad Request`、`Unauthorized`、`Too Many Requests`、`Service Unavailable`）；Render 侧车解包的引擎错误保留原 `type`。 |
| param | 出错的参数名，无对应参数时为 `null`。 |
| code | 错误码。Motor 内部错误为整型 HTTP 状态码；Render 侧车解包的引擎错误保留原 `code`（为空时回退为整型 HTTP 状态码）。 |

上述规则对全部 6 个公开推理接口（`/v1/chat/completions`、`/v1/completions`、`/v1/responses`、`/v1/models`、`/v1/messages`、`/v1/messages/count_tokens`）一致生效。推理接口和 Controller 观测查询接口在方法不匹配返回 `405` 时均保留 `Allow` 响应头，`HEAD` 和 `OPTIONS` 响应直接透传。已进入 HTTP `200` 的 SSE 流中，上游引擎返回的完整 JSON 对象错误透传为单行 `data:` 事件（含换行时压缩为单行），Motor 合成的途中错误同样使用上述四字段结构。

归一化默认最多缓冲 64 KiB 的错误响应体；Coordinator 推理接口同时联动 `exception_config.upstream_error_body_max_bytes`（不低于 64 KiB）。错误响应体超过缓冲上限时记录告警，并将 `message` 回退为 HTTP 状态短语（例如 `Bad Request`）。推理引擎响应体超过 `upstream_error_body_max_bytes` 时，转发层会先生成带简短原文预览的 JSON 错误响应并按上述内部错误格式返回。

> [!NOTE] 说明
> 旧版本的 Motor 内部错误响应体包含 `detail`、限流响应的 `details` 等字段，当前版本不再返回这些字段。限流信息可从响应头 `X-RateLimit-*` 获取。如需暂时保留旧格式，可将 `inference_workers_config.normalize_http_errors` 或 `observability_config.normalize_http_errors` 设为 `false` 并重启对应组件。
