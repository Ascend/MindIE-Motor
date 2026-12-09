# 引擎快恢

## 特性介绍

引擎快恢用于推理引擎发生硬件相关故障时，在保持引擎进程和 Pod 存活的前提下，由 Motor 与引擎故障容错（FT）框架协同完成原地恢复，省去 Pod 重启和模型加载耗时。本文介绍两类带专用故障码的快恢能力：

- **HBM UCE 快恢**：处理 HBM 多 bit 不可纠正错误（`0x80E01801`）。引擎进程不退出，Motor 与引擎原地恢复设备与通信组，清理被故障污染的 KV block 后恢复推理服务。
- **灵衢网络故障 Token 重推**：处理灵衢链路故障（`0x00F1FEF5` / `0x08520003`）。引擎保存在途请求的输入和已确认生成的 token，设备与通信恢复后重建 KV cache，实现原连接续推。

详细设计参考[引擎快恢执行策略设计](../../../design/fault_tolerance/fast_recovery_strategy.md)、[HBM UCE 原地快恢设计](../../../design/fault_tolerance/hbm_uce_recover.md)与[Token 重推快恢设计](../../../design/fault_tolerance/token_reinference.md)。

### 工作原理

1. NodeManager 轮询原生引擎 FT 状态；Controller FaultManager 结合 MindCluster ConfigMap 中的硬件故障码与各 DP 的软件状态，在故障收集窗口内汇总故障证据。
2. 首个软件 UNHEALTHY 上报时，Motor 暂停实例新调度并保留在途连接；全部活动 DP 均为 UNHEALTHY 后，按故障码选择策略：存在 `0x80E01801` 时选择 HBM UCE 快恢，存在灵衢故障码时选择 Token 重推。
3. Motor 向实例全部 NodeManager 下发恢复命令（同一轮共用一个 `request_id`），引擎原地恢复设备、通信组与推理状态：HBM 分支终止在途请求并清理被污染的 KV block；Token 重推分支保存请求上下文，恢复后重建 KV 并继续生成。
4. 全部 DP 恢复 HEALTHY 后实例重新进入调度；HBM 分支还需等待实例所在节点全部设备的 `0x80E01801` 清除。快恢失败时按[故障引擎重启](./engine_relaunch.md)、实例重配置等既有路径回退。

快恢期间引擎进程不退出，Pod 保持存活；HBM 分支会终止在途请求，Token 重推分支保留请求连接。

### 约束与限制

| 约束维度 | 说明 |
| -------- | ---- |
| 硬件 | HBM UCE 快恢支持 **Atlas 800I A3超节点服务器** 与 **Ascend 950PR&950DT系列产品**（例如 Atlas 850风冷超节点、Atlas 850E风冷超节点、Atlas 950 SuperPoD液冷超节点、Atlas 950 SuperPoD Flex液冷超节点）。灵衢网络故障快恢暂不支持 **A5 Server 128P/96P 组网**。 |
| 部署与角色 | 灵衢网络故障快恢要求 **Decode 跨机部署**：一个 Decode 实例由两个 Pod 组成，且两个 Pod 分布在不同节点；仅支持 Decode 网络故障的 Token 重推。 |
| 推理引擎 | 仅 **vLLM**（含 vLLM-Ascend）支持，SGLang 不支持。引擎侧须开启 `enable_fault_tolerance`；Token 重推还须将 `fault_tolerance_config.request_failure_policy` 配置为 `recompute`。 |
| Motor 开关 | `motor_controller_config.fault_tolerance_config` 中 `enable_fault_tolerance` 与 `enable_fast_recovery` 须同时为 `true`，并按故障类型保留 `enable_hbm_uce_recovery`、`enable_token_reinference` 分支开关（默认均为 `true`）。关闭 `enable_fast_recovery` 时直接走常规恢复路径。 |
| 部署方式 | 需要 K8s 部署：HBM 与灵衢故障码由 DevicePlugin 写入 ConfigMap，Docker 部署无法获取，HBM UCE 快恢与 Token 重推不可用。启用快恢后，Deployer 为推理 Pod 生成 `fault-scheduling: external-force-pod-failed`，硬件故障不触发集群自动驱逐，由 Motor 完成原地恢复。 |
| 特性互斥 | Token 重推与[请求重调度](./request_rescheduler.md)冲突，不能同时开启；HBM UCE 快恢不受此限制。 |
| 业务连续性 | 恢复期间实例短暂摘流。HBM UCE 快恢终止在途请求；Token 重推保留请求连接，恢复后继续生成，客户端无感知。 |

#### RAS能力边界（特性叠加）

| 粒度 | 能力 | 与 HBM UCE 快恢叠加 | 与 Token 重推叠加 |
| ---- | ---- | ------------------- | ----------------- |
| 服务级 | RAS-Monitor | 支持 | 支持 |
| 实例级 | [虚推健康探测](./sim_inference.md) | 支持 | 支持 |
| 实例级 | [故障引擎重启](./engine_relaunch.md) | 支持 | 支持 |
| 实例级 | [实例重调度](./instance_rescheduling.md) | 支持 | 支持 |
| 实例级 | [ScaleP2D 故障恢复](./scale_p2d.md) | 支持 | 支持 |
| 实例级 | [主备倒换](./standby.md) | 支持 | 支持 |
| 实例级 | [D2D 权重加载](../scaling_deployment/startup_acceleration.md) | 支持 | 支持 |
| 实例级 | [容器快照](../scaling_deployment/container_snapshot.md) | **不支持** | **不支持** |
| 请求级 | [请求重调度](./request_rescheduler.md) | 支持 | **冲突** |
| 请求级 | 故障实例熔断 | 支持 | 支持 |
| 高阶 RAS | [精度检测](../maintenance_testing_security/precision_detection.md) | 支持 | 支持 |

## 特性使用

### 配置示例

快恢开关集中在 `motor_controller_config.fault_tolerance_config`：`enable_fast_recovery` 为总开关，默认关闭；开启后由 `enable_hbm_uce_recovery`、`enable_token_reinference` 分支开关决定允许的快恢类型（分支开关默认开启）。引擎侧须在对应角色的 `engine_config` 中开启 vLLM 原生 FT；vLLM 的 `enable_fault_tolerance` 默认为 `false`，必须显式配置为 `true`。以下示例仅保留快恢相关配置，`...` 表示沿用现有部署配置；`additional-config.npu_op_timeout_seconds` 与 `cpu_distributed_timeout_seconds` 一般配置为 30 秒。

#### 灵衢网络故障 Token 重推

Decode 需跨机部署：一个 Decode 实例由两个 Pod 组成，两个 Pod 分布在不同节点（`single_d_instance_pod_num` 配置为 2）。并行参数按模型典配填写（验证拓扑为 DP=2、TP=2、PP=1，并开启 EP）。

```json
{
  "version": "v2.0",
  "motor_deploy_config": {
    "...": "...",
    "single_d_instance_pod_num": 2
  },
  "motor_controller_config": {
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "enable_fast_recovery": true,
      "enable_token_reinference": true
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "...": "...",
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "additional-config": {
        "...": "...",
        "npu_op_timeout_seconds": 30
      },
      "fault_tolerance_config": {
        "request_failure_policy": "recompute"
      }
    },
    "additional_labels": {
      "fault-scheduling": "external-force-pod-failed"
    }
  }
}
```

#### HBM UCE 快恢

快恢开关打开即可，无额外的引擎策略配置。HBM UCE 可发生在 Decode 或 Prefill，对应角色均需开启引擎侧 `enable_fault_tolerance`；以下以 Decode 为例。

```json
{
  "version": "v2.0",
  "motor_controller_config": {
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "enable_fast_recovery": true,
      "enable_hbm_uce_recovery": true
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "...": "...",
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "additional-config": {
        "...": "...",
        "npu_op_timeout_seconds": 30
      }
    },
    "additional_labels": {
      "fault-scheduling": "external-force-pod-failed"
    }
  }
}
```

`request_failure_policy` 默认值为 `fail`。使用默认值时，引擎在故障时刻直接 abort 在途请求，快恢只能恢复服务，不能续推；Token 重推必须显式配置 `recompute`。

示例中的 `additional_labels` 用于自定义部署清单；使用 Deployer 时，启用快恢后会自动为引擎 Pod 添加该标签。

**参数说明**

| 参数 | 说明 |
| ---- | ---- |
| enable_fault_tolerance | Controller 侧为 Motor FT 总开关，默认 `true`；引擎侧为 vLLM 原生 FT 开关，默认 `false`，快恢场景必须显式配置为 `true`。 |
| enable_fast_recovery | 快恢总开关，默认 `false`；开启后由分支开关决定策略，关闭时直接走常规恢复路径。 |
| enable_hbm_uce_recovery | HBM 分支开关，默认 `true`；对应 `0x80E01801` 故障。 |
| enable_token_reinference | Token 重推分支开关，默认 `true`；对应灵衢 `0x00F1FEF5` / `0x08520003` 故障。 |
| fault_tolerance_config.request_failure_policy | 引擎侧（vLLM）请求恢复策略；Token 重推须配置为 `"recompute"`。该配置段属于 vLLM，与 Controller 的同名配置段不同。 |
| cpu_distributed_timeout_seconds | 引擎 CPU 分布式通信组超时时间（秒），快恢场景建议配置为 30。 |
| additional-config.npu_op_timeout_seconds | NPU 算子执行超时时间（秒），并派生 `HCCL_EXEC_TIMEOUT` / `HCCL_EVENT_TIMEOUT`；仅开启引擎 FT 时生效，快恢场景建议配置为 30。 |
| additional_labels | 为引擎 Pod 附加标签；`fault-scheduling: external-force-pod-failed` 使硬件故障不触发集群自动驱逐。 |

更多参数见 [user_config.json 配置参考](../../configuration/config_reference.md#fault_tolerance_config) 与 [motor_engine_prefill_config / motor_engine_decode_config](../../configuration/config_reference.md#motor_engine_prefill_configmotor_engine_decode_config)。

## 快恢性能指标

下表为从快恢指令下发到引擎全部 DP 恢复 HEALTHY 的参考时长，不含故障感知与故障收集窗口（默认 120 秒，见 `fault_collection_timeout_seconds`）。

| 特性 | 部署条件 | 恢复时长 |
| ---- | -------- | -------- |
| HBM UCE 快恢 | 开启整图（Full Graph）；不开池化或使用池化 standalone 部署模式 | < 30 秒 |
| HBM UCE 快恢 | 池化 inprocess 部署模式 | > 1 分钟 |
| 灵衢网络故障快恢（Token 重推） | 不开池化或使用池化 standalone 部署模式 | < 15 秒 |
| 灵衢网络故障快恢（Token 重推） | 池化 inprocess 部署模式 | > 1 分钟 |

HBM UCE 快恢在引擎 HEALTHY 后还需等待实例所在节点全部设备的 `0x80E01801` 清除，清码等待单独计时（默认最长 60 秒），不计入上表。

池化 inprocess 部署模式下，池化后端与引擎同进程（如 MemCache `local_service_mode=inprocess`），引擎恢复需要同步重建进程内的池化内存，两种快恢的恢复时长均大于 1 分钟，且与池化申请内存大小正相关。因此推荐使用池化 standalone 部署模式。池化部署模式说明见 [KV 池化能力](../inference_scheduling/kv_cache_store/README.md)。
