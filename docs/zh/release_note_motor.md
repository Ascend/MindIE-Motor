# MindIE Motor 3.3.0 版本说明书

[English](https://gitcode.com/Ascend/MindIE-Motor/blob/v3.3.0/docs/en/release_note_motor_en.md)

## 产品版本信息

**表 1** 产品版本信息

| 项目 | 内容 |
| --- | --- |
| 产品名称 | MindIE Motor |
| 产品版本 | 3.3.0 |
| 版本类型 | Release版本 |
| 维护周期 | 三个月 |

## 相关产品版本配套说明

**表 2** 版本配套表

| 产品名称 | 版本 |
| --- | --- |
| MindIE Motor | 3.3.0 |
| MindCluster | 26.3.0 |
| vLLM | v0.34.0 |
| vLLM Ascend | releases/v0.34.0 |
| MemCache | 1.5.0  |
| Mooncake | 0.3.14.post1 |

## 版本兼容性说明

MindIE Motor与各组件需要配套使用，请勿跨版本混用各组件。

> [!NOTE] 说明
> 下方表格中的“/”表示不配套，“Y”表示可配套。

**表 3** MindIE Motor 与 MindCluster 版本兼容性

| MindIE Motor | 26.0.X | 26.1.X | 26.2.X | 26.3.X |
| --- | --- | --- | --- | --- |
| 3.0.0 | Y | / | / | / |
| 3.1.0 | Y | Y | / | / |
| 3.2.0 | Y | Y | Y | / |
| 3.3.0 | Y | Y | Y | Y |

**表 4** MindIE Motor 与 vLLM Ascend 版本兼容性

| MindIE Motor | releases/v0.18.0 | releases/v0.23.0 | releases/v0.30.0 | releases/v0.34.0 |
| --- | --- | --- | --- | --- |
| 3.0.0 | Y | / | / | / |
| 3.1.0 | Y | Y | / | / |
| 3.2.0 | Y | Y | Y | / |
| 3.3.0 | Y | Y | Y | Y |

## 版本使用注意事项

无

## 3.3.0 更新说明

### 新增特性

- 新增 Kubernetes [RoleBasedGroup（RBG）部署模式](user_guide/deployment/k8s/README.md)，支持手动扩缩容和基于 HPA 的自动扩缩容。
- 支持按推理角色分别配置[自定义调度算法插件](user_guide/features/inference_scheduling/scheduler_policy_plugin.md)，对该角色的候选推理端点进行排序。插件异常、超时或繁忙时，Motor 自动回退到该角色的内置调度策略。
- 新增 [KV 迁移](user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md)功能，支持在实例主动缩容或故障重配置前迁移 MemCache 中的 KV 缓存，供后续请求复用。
- 新增[引擎快恢](user_guide/features/fault_tolerance/fast_recovery.md)能力，支持 HBM UCE 原地恢复和灵衢网络故障后的 Token 重推。
- 支持通过 Controller [纳管第三方 vLLM 推理实例](user_guide/deployment/third_party_engine_integration.md)，提供故障感知、告警和故障隔离能力。
- 支持[独立部署的 Coordinator](user_guide/deployment/standalone.md) 接入 SGLang 推理引擎，向已有的 Prefill 和 Decode 实例转发请求。
- 增强 KV Conductor [共享池感知能力](user_guide/features/inference_scheduling/kvcache_affinity.md)，支持查询共享池全局缓存命中情况，并按配置的权重将远端命中计入调度评分。
- 支持按实例配置[多桶动态调度](user_guide/features/inference_scheduling/dynamic_bucket.md)，根据请求的输入 Token 数和各桶负载动态选择目标桶。
- 支持在 Ascend 950PR 系列产品的 Device UB 场景下部署 [MemCache 独立 DRAM 池](user_guide/features/inference_scheduling/kv_cache_store/memcache.md)。

### 修改特性

- [Render](user_guide/features/inference_scheduling/render.md) 默认使用 Rust 后端。在 vLLM 部署中，开启 KV Cache 亲和性调度时，若未显式设置 `render_config.enable`，Motor 会自动启用 Render。
- vLLM [虚推健康探测](user_guide/configuration/config_reference.md)支持单独配置首次预热超时时间（`health_check_config.virtual_inference_warmup_timeout`），默认 300 秒。周期性虚推超时时间（`virtual_inference_timeout`）仍默认为 5 秒。
- Coordinator 的[就绪探针](user_guide/api/management_interfaces.md)（`GET /readiness`）与推理请求采用相同的路由判定逻辑。PD 分离部署时，若仅一侧实例可用，探针返回未就绪。

### 删除特性

- 移除 MindIE Motor 原有的 RankTable 生成与管理机制。Controller 改用 NodeManager 上报的物理设备 ID 确定设备归属。
- 移除 [MemCache](user_guide/features/inference_scheduling/kv_cache_store/memcache.md) 客户端配置项 `kv_cache_store_config.local_config_path`。自定义路径请迁移至环境变量 `MMC_LOCAL_CONFIG_PATH`，未设置时使用默认路径。

### 接口变更说明

- **新增[性能采集接口](user_guide/api/profiling_interface.md)**。运维人员可通过 Coordinator 的观测端口调用 `POST /profiling/start` 启动采集，调用 `POST /profiling/stop` 停止采集。两个接口均支持按服务、实例、DP rank 或推理角色（Prefill、Decode）选择采集目标。
- **统一 HTTP 错误响应格式**。对于公开推理接口和 Controller 的资源清单、指标及告警查询接口，Motor 生成的 HTTP 4xx 和 5xx 错误响应统一在 `error` 对象中返回错误信息（`message`）、错误类型（`type`）、相关参数（`param`）和错误码（`code`）。上游推理引擎返回的完整非空错误响应体仍原样透传。
- **新增[第三方实例纳管接口](user_guide/deployment/third_party_engine_integration.md)**。节点代理可通过 `POST /controller/adopt_instance` 向 Controller 注册外部启动的推理实例。`agent_type=external` 仅支持 vLLM。
- **新增 [KV Conductor 指标查询接口](user_guide/features/maintenance_testing_security/scheduling_observability.md)**。通过 `GET /metrics` 可采集缓存查询次数、各阶段耗时、索引及事件序列号等 Prometheus 指标。

### 已解决的问题

- 修复多模态请求通过 `image_url.url` 指定本地文件时可能读取服务端文件的问题。现在会拒绝本地路径。
- 修复 MooncakeConnectorV2 开启逐层传输（`use_layerwise=true`）时可能误判 PD 调度方式的问题。
- 修复 KV Conductor 淘汰缓存时可能误删其他存储介质上有效缓存块记录的问题。
- 修复多 DP 场景下重复卸载缓存块后，KV Conductor 可能残留无效记录的问题。
- 修复 IPv6 部署时 KV Conductor 可能无法正确匹配节点的问题。
- 修复 Pod 故障重建后 DP rank 变化导致实例注册失败的问题。
- 修复故障信息收集或无需中止请求的 Token 重推期间，在途请求可能被提前中断的问题。

### 遗留问题

无

## 升级影响

### 升级过程对现行系统的影响

- 对业务的影响

  升级期间服务可能中断，请预留维护窗口。

- 对网络通信的影响

  对网络通信无影响。

### 升级后对现行系统的影响

- 对业务的影响

  升级后，依赖原有 HTTP 错误响应格式的客户端和告警规则可能无法正确提取错误信息。请按“接口变更说明”调整解析逻辑。

  使用服务器本地路径传入图片的多模态请求可能失败。请在升级前将图片改为通过 Base64 数据 URI 传入。

- 对网络通信的影响

  对网络通信无影响。

- 升级到 master 分支时的额外影响

  升级前还需完成以下客户端适配。

  - 移除 `X-Agent-Hint` 请求头入口，生命周期状态改为通过请求体 `agent_hint.session.state` 传递。
  - 移除公开的 `/agent-status` 路由。
  - 移除 `agent_status_config.require_infer_auth`、`kvc_lifecycle_config.idle_offload_s`、`kvc_lifecycle_config.idle_evict_s` 和 `kvc_lifecycle_config.offload_kv_usage_high_water` 配置项；存量配置中的这些键会被忽略并打印弃用告警，生命周期动作改由请求内的会话状态驱动。
  - `cache_control.type=pin` 已移除：旧客户端继续发送 `pin` 时请求不失败，只是 `pin` 语义被静默丢弃，KV 可能被提前淘汰。升级前可执行
    `kubectl logs -n <namespace> <coordinator-pod> | grep -cE "Invalid cache_control\.type=.*dropping cache_control|cache_control\.type=.*not engine-representable"`
    统计存量`pin`流量，并改造为`ephemeral`后再升级。

## 病毒扫描及漏洞修补列表

### 病毒扫描结果

通过病毒扫描，未发现病毒。

### 漏洞修补列表

无

## 修订记录

| 文档版本 | 发布日期 | 修改说明 |
| --- | --- | --- |
| 01 | 2026-12-31 | 3.3.0版本发布 |
