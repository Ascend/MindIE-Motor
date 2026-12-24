# 虚拟推理健康探测

## 特性介绍

虚拟推理用于检测引擎进程仍然存活但无法推理的故障。SGLang 始终使用生成式 `GET /health`。vLLM 默认关闭虚推，开启后可选 Motor 虚推或引擎原生检查。

### vLLM 原生生成式健康检查

在 Prefill、Decode 或 Union 的引擎配置中同时开启两个开关。需要 vLLM 提供 `/health_generate`（如 0.35.0），具体探测能力取决于引擎实现。vLLM 0.35.0 的 MoE 多 DP 模式仅检查各 Rank 的 EngineCore 主循环能否响应，即使空闲时返回 200，也不能证明执行过模型前向计算。

```json
{
  "health_check_config": {
    "enable_virtual_inference": true,
    "use_native_health_generate": true
  }
}
```

- vLLM 基础心跳仍为 `GET /health`，快照场景仍为 `GET /snapshot/health`。NodeManager 在每个非 headless DP Rank 首次就绪后，向该 Rank 的业务端口独立发起探测。各 Rank 分别维护宽限期、失败计数和健康状态。切换 DP Master 不重置探测，缩容时仅停止已移除 Rank 的探测。
- 虚推线程调用 `GET /health_generate`，每轮结束后休眠 3 秒。所有请求（含首个请求）的 `timeout_s` 均使用 `virtual_inference_timeout`（默认 5 秒），HTTP 客户端额外预留 1 秒。不会阻塞基础心跳。
- 如果 `/health_generate` 返回 404 或 405，NodeManager 记录一条包含 Rank 和 HTTP 状态码的 WARNING，随后停止该 Rank 的原生探测，保留基础心跳，不切换到 Motor 虚推。重建探测线程后才会再次请求该接口。
- 每个 Rank 按探测总次数每 60 次记录一次日志。非 200 响应（含休眠）和请求异常立即记录，不重置探测计数。同一次探测只记录一条日志。首次超时触发宽限期时，NodeManager 会打印包含宽限时长的 WARNING。原生模式默认过滤 vLLM 的 `/health_generate` 访问日志，显式配置的 `disable_access_log_for_endpoints` 优先。
- 503 且 `reason=sleeping` 时跳过并清零失败计数。宽限期内收到的客户端超时、HTTP 408、504 和 503（`reason=probe_timeout`）不增加也不清零失败计数。
- 扩容时，若 HTTP 503 的 `error` 包含 `currently scaling`，首次收到该响应后的 30 秒内保留当前失败计数。此后仍收到该响应则按失败处理。收到 HTTP 200 后，下次扩容可重新计时。扩容保护独立于首次超时宽限期。
- DP 缩容保护生效期间，NodeManager 暂停向本地各 Rank 发送原生探测，基础心跳照常执行。已发出的探测若跨过缩容保护起点才超时，不计失败，也不触发首次超时宽限期。缩容提交、回滚或保护到期后，在役 Rank 自动恢复探测。
- 其他探测失败按连续次数累计。达到 `max_failure_count` 后标记异常并继续探测。收到 HTTP 200 后，清除异常并将失败计数归零。快恢期间的故障上报沿用已有的心跳仲裁保护。
- 原生模式不发送 completions 请求，不采样 AI Cube，不查询容量排队指标，不依赖 HDK 采样及日志级别限制。

### vLLM Motor 虚推（兼容模式）

仅设置 `enable_virtual_inference=true` 时保留原有行为。

- NodeManager 每个实例维护单个虚拟推理 monitor（仅 vLLM），初始绑定 DP0，DP 缩容提交后自动迁移到新的 DP Master；周期性探测原生引擎 GET /health，首次观察到当前 target READY 后幂等启动虚拟推理循环。
- 虚拟推理请求直接发往 vLLM 引擎推理面 POST /v1/completions。
- 虚拟推理连续失败达到 `max_failure_count` 后，NodeManager 将该 endpoint 的运行时状态降为 `UNHEALTHY`，并在心跳中上报 `ABNORMAL`。
- NodeManager 对曾观测到 `NORMAL` 的每个 endpoint 单独计数。连续观测到 `ABNORMAL` 的仲裁轮数达到 `heartbeat_fault_report_threshold`（默认 5 轮）后，NodeManager 向 Controller 上报 `ENGINE_DEAD` 故障，不会自行退出。
- 启用 Controller 容错后，由 Controller 选择恢复策略。若需要兜底，开启且支持[引擎重拉](engine_relaunch.md)时先尝试重拉，重拉失败时转为实例重配置。未开启或不支持重拉时，直接进行实例重配置。

使用虚拟推理功能的优势：

- 检测静默故障：覆盖引擎进程存活、`/health`正常但NPU卡死、驱动异常等场景，及时发现推理引擎不可用状态。
- 降低运维开销：无需人工介入即可自动感知引擎异常，联动心跳上报实现节点自愈。
- 减少定位时间：缩短故障发现时间，避免无效流量调度至故障引擎。

### 工作原理

虚拟推理循环在原生`/health`首次READY后启动（`NativeEngineService.runtime_state()`合并二者）。启动时还会通过`npu-smi info watch -h`校验HDK是否支持AI Cube Usage；不支持则自动关闭虚拟推理。虚拟推理请求区分两个超时：

- warmup（首次）请求：使用 `health_check_config.virtual_inference_warmup_timeout`，默认300秒。
- 周期性请求：使用`health_check_config.virtual_inference_timeout`（默认5秒），仅对vLLM生效、用户可配置。

**vLLM引擎**：向推理面`POST /v1/completions`，请求体为`prompt: "1"`、`max_tokens: 1`，`X-Request-Id` 携带 `{微秒时间戳}_virtual` 标识（例如 `1693123456789123_virtual`）。vLLM layerwise decode（`dispatch_profile=trigger`）额外携带`kv_transfer_params.do_virtual: true`及PD分离相关字段；handoff Decode与Prefill/Union角色发送普通completion请求。

**SGLang引擎**：NodeManager拉起SGLang时将`SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION`环境变量显式写入启动命令env并恒为`true`（不受容器外部同名环境变量影响，也不受`enable_virtual_inference`影响），使SGLang的`/health`使用自身生成式健康检查，会自动做虚拟推理请求验证；Motor对SGLang不发起任何虚拟推理请求。SGLang心跳超时使用`health_collector_timeout` / `health_collector_timeout_retry_attempts`，不使用`virtual_inference_timeout`。

**NPU负载采样**：使用`npu-smi info watch -s u`采集AI Cube利用率（5秒采样窗口内取峰值）。

动态探测间隔：

| AI Cube利用率峰值（5秒采样窗口） | 下一轮间隔       |
| -------------------------------- | ---------------- |
| ≥ 80%                           | 20秒             |
| <`npu_usage_threshold`         | 5秒（默认）      |
| `[npu_usage_threshold, 80%)`   | 保持当前间隔不变 |

**异常判定（vLLM）**：

* 当AI Cube利用率峰值低于`npu_usage_threshold`且虚拟推理请求失败时，进一步读取同一引擎的`/metrics`。仅当`vllm:num_requests_waiting_by_reason{reason="capacity"}`可用且所有匹配样本之和为0时，才累计连续失败次数；达到`max_failure_count`后，该endpoint的运行时状态由`READY`降级为`UNHEALTHY`，心跳上报`ABNORMAL`，虚拟推理循环停止。
* `capacity`等待数大于0表示请求因调度容量（包括KV Cache容量）不足而排队，此时虚拟推理超时不代表引擎失活，不累计失败次数。metrics请求失败、指标缺失或值非法时也不累计；这些情况保留已有失败计数，后续探测成功或AI Cube恢复到阈值以上时再重置。
* 主动探测失败但 AI Cube 利用率达到或超过 `npu_usage_threshold` 时，视为引擎繁忙，不累计失败次数。AI Cube 采样不可用时也不累计失败次数。
* 监控循环自身出现未预期异常时，仅记录日志并退避重试，不据此判定引擎异常（不累计失败次数、不降级`UNHEALTHY`）。

### 核心功能

虚拟推理健康探测提供以下核心功能：

- **主动健康探测**：在业务低负载时向推理面发送轻量`POST /v1/completions`请求，结合NPU AI Cube利用率判断推理引擎是否可用。
- **静默故障检测**：覆盖引擎进程存活、`/health`正常但NPU卡死、驱动异常等无法通过常规健康检查发现的故障场景。
- **动态探测间隔**：根据AI Cube利用率峰值自动调整探测频率，在高负载时降低探测频率，低负载时提高探测频率。
- **异常状态上报**：虚拟推理失败阈值决定何时将心跳标记为 `ABNORMAL`，心跳异常阈值决定何时向 Controller 上报故障。
- **SGLang生成式健康检查**：对SGLang引擎通过环境变量`SGLANG_ENABLE_HEALTH_ENDPOINT_GENERATION`启用自身生成式健康检查，Motor不发起虚拟推理请求。

### 约束与限制

| 维度 | 说明 |
| --- | --- |
| 硬件 | <ul><li>Atlas 800I A2推理服务器</li><li>Atlas 800I A3超节点服务器</li><li>Ascend 950PR&950DT系列产品，例如<ul><li>Atlas 850风冷超节点</li><li>Atlas 850E风冷超节点</li><li>Atlas 950 SuperPoD液冷超节点</li><li>Atlas 950 SuperPoD Flex液冷超节点</li></ul></li></ul>               |
| 部署场景 | <ul><li>PD分离服务部署</li><li>PD混部服务部署</li></ul>   |
| 引擎 | 支持vLLM、SGLang引擎   |
| 特性互斥 | 无 |
| Motor 虚推软件依赖 | HDK 26.0.RC1及以后版本，依赖`npu-smi info watch -s u`提供AI Cube Usage指标。 |
| Motor 虚推限制 | `ASCEND_GLOBAL_LOG_LEVEL`日志级别必须设置为ERROR。 |

## 特性使用

### 使用场景

虚拟推理健康探测适用于以下场景：

- PD分离部署场景、PD混部部署场景：在Prefill、Decode、Union引擎配置中启用虚拟推理，检测NPU静默故障。
- 业务低负载时段：在业务低负载时主动发送轻量请求，避免影响正常推理请求。
- 业务高负载时段：在业务高负载时增大发送请求的时间间隔，减少对于服务性能的影响。
- 高可用部署场景：需要快速感知引擎异常并联动心跳上报实现节点自愈。

### 使用样例

1. 配置user_config.json文件。
   在对应引擎配置的`health_check_config`子模块中启用虚拟推理：PD 分离场景使用`motor_engine_prefill_config` / `motor_engine_decode_config`；PD 混部场景使用`motor_engine_union_config`。将`enable_virtual_inference`设为`true`，其余参数按业务需求进行调整，示例如下。

   ```json
   "health_check_config": {
     "enable_virtual_inference": true,
     "npu_usage_threshold": 3,
     "max_failure_count": 6,
     "virtual_inference_warmup_timeout": 300.0,
     "virtual_inference_timeout": 5.0,
     "health_collector_timeout": 5,
     "health_collector_timeout_retry_attempts": 3
   }
   ```

   **配置参数说明**

   | 配置项 | 类型  | 取值范围 | 必填/选填 | 默认值 | 说明 |
   | --- | ---| --- | ---| ------ | --- |
   | enable_virtual_inference | bool | true / false | 选填 | false | vLLM 虚推总开关，不影响 SGLang。 |
   | use_native_health_generate | bool | true / false | 选填 | false | 开启 vLLM 虚推后，选择原生生成式虚推（true）或 Motor 虚推（false）。 |
   | health_generate_grace_seconds | number | ≥ 0 | 选填 | 120 | 单位为秒。每个 Rank 首次探测超时时开始计时，忽略该次及宽限期内的后续超时。探测成功不会重置或延长宽限期。每个监控器只触发一次，设为 0 可关闭。首次启动按此配置执行。同一 NodeManager 重拉引擎时，若引擎环境中的 `TRITON_CACHE_AUTOTUNING` 为 `1`（vLLM 默认值），则跳过宽限期，首次超时即计入失败次数。设为 `0` 时仍保留宽限期。 |
   | npu_usage_threshold | int   | 1–100 | 选填 | 3 | AI Cube利用率阈值（%）；仅vLLM Motor虚拟推理使用   |
   | max_failure_count | int   | ≥ 1 | 选填 | 6  | 连续虚拟推理失败次数上限，两种 vLLM 模式共用  |
   | virtual_inference_warmup_timeout | float | > 0 | 选填 | 300.0 | 仅用于 Motor 首次虚推请求的超时（秒）。 |
   | virtual_inference_timeout | float | > 0  | 选填 | 5.0    | Motor 周期虚推超时（秒），也是所有原生探测请求的 `timeout_s`。 |
   | health_collector_timeout                | int   | > 0          | 选填      | 5      | 推理面`GET /health`探测超时（秒）；vLLM与SGLang心跳均使用 |
   | health_collector_timeout_retry_attempts | int   | ≥ 1         | 选填      | 3      | 推理面`GET /health`超时重试次数（含首次，仅超时触发）；vLLM与SGLang心跳均使用 |

   完整字段说明请参见[user_config.json配置文件全量参数说明](../../configuration/config_reference.md#health_check_config)。
2. 验证 Motor 兼容模式的启动日志。
   配置启用后，NodeManager 在检测到 vLLM 引擎 `/health` 首次 READY 后幂等启动虚拟推理循环。
   在 NodeManager 容器/Pod 日志中，出现以下关键字表示虚拟推理已正常启动。

   ```output
   AI Cube usage check thread started for endpoint 0
   Virtual inference started for endpoint 0, first virtual request warmup timeout is 300.0s, ...
   Virtual inference warmup in progress for endpoint 0, request timeout is 300 seconds
   Virtual inference warmup completed successfully for endpoint 0
   ```

   当引擎被判定异常时，可观察到如下日志。

   ```output
   WARNING: Reach maximum failure count for endpoint 0, set abnormal status
   WARNING: Virtual inference marked endpoint 0 abnormal
   INFO: Native engine rank 0, status change from normal to abnormal
   ERROR: Engine death reported to Controller: endpoint_id=0 (ABNORMAL)
   ```

### 验证 Motor 兼容模式

#### 验证方法一：检查AI Cube利用率

使用`npu-smi`命令查看AI Cube利用率，确认HDK版本支持虚拟推理功能：

```bash
npu-smi info watch -s u
```

预期输出为表格形式，末列为 AI Cube 利用率百分比（`npu-smi info watch -h` 中对应 `u - AI Cube Usage`）。虚拟推理启动后，利用率可能出现周期性波动。

#### 验证方法二：检查虚拟推理请求日志

检查 NodeManager 容器/Pod 日志，确认虚拟推理循环正常运行：

```bash
kubectl logs <node-manager-pod> | grep -E "Virtual inference|AI Cube usage|marked endpoint.*abnormal|status change from"
```

输出示例：

```output
INFO: AI Cube usage rate: 2%, virtual request: successful (endpoint 0)
INFO: AI Cube usage is below 3%, virtual inference sleeps default 5s for endpoint 0
WARNING: AI Cube usage (2%) < threshold (3%), virtual request failed, and no request is waiting for capacity on endpoint 0
WARNING: Current failure count: 1/6 for endpoint 0
```

虚拟推理 HTTP 请求细节（含 `X-Request-Id`）仅在 DEBUG 级别输出；需要时可临时调高 NodeManager 日志级别后检索 `_virtual`。

## 常见问题

### 虚拟推理启用后未生效

**问题描述**

配置`enable_virtual_inference: true`后，虚拟推理未正常启动。

**原因分析**

1. 引擎类型非vLLM（虚拟推理仅支持vLLM，SGLang使用自身生成式健康检查）。
2. 非DP rank 0或headless endpoint。
3. `ASCEND_GLOBAL_LOG_LEVEL`显式设置为非ERROR值。
4. `npu-smi`不支持AI Cube Usage指标（HDK版本低于26.0.RC1）。
5. 引擎`/health`尚未返回READY。

**解决步骤**

1. 确认引擎类型为vLLM。
2. 确认endpoint为DP rank 0且非headless。
3. 检查`ASCEND_GLOBAL_LOG_LEVEL`环境变量，确保为ERROR或未设置。
4. 使用`npu-smi info watch -h`检查HDK是否支持AI Cube Usage。
5. 检查引擎日志，确认`/health`已返回READY。

### 虚拟推理导致引擎日志过多

**问题描述**

启用虚拟推理后，引擎日志中出现大量虚拟推理请求记录。

**原因分析**

虚拟推理请求携带`X-Request-Id: {微秒时间戳}_virtual`标识，vLLM引擎会记录这些请求日志。

**解决步骤**

可通过调整引擎日志级别减少日志输出，或通过日志过滤规则忽略`_virtual`标识的请求。
