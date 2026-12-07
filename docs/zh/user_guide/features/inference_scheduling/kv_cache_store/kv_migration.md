# KV 池化迁移能力

## 特性介绍

MindIE Motor 可在实例主动缩容或故障重配置前尝试迁移 MemCache 中的 KV 缓存，供后续请求复用。成功迁移的缓存可减少后续请求的重复 Prefill 计算。

### 工作原理

1. 缩容或故障重配置前，Motor 尝试在同一缓存池中选择迁移目标。
2. 选到目标后，MemCache 将待迁移的缓存副本复制到目标节点，确认目标副本可读后，再移除源副本。
3. 迁移失败或超时后，Motor 继续退出或恢复流程。后续请求未命中缓存时，可能需要重新计算 Prefill。

### 约束与限制

- 适用引擎为 vLLM Ascend，部署环境为 K8s。
- 使用支持异步 drain 的 MemCache 版本。引擎 Pod 内须运行独立的 LocalService，且 DRAM 池容量大于 0。推荐使用 Atlas 800I A3超节点服务器。
- 同一 MemCache 池内至少有一个模型、引擎和并行配置相同的可用目标实例。主动缩容时，目标实例须在本轮缩容后保留。
- 本文的主动缩容步骤适用于 `multi_deployment` 和 `infer_service_set`。部署时应用部署器生成的 Controller 命名空间只读 Role 和 RoleBinding。

## 特性使用

### 环境准备

已按 [KV 池化能力](./README.md) 和 [MemCache 后端特性](./memcache.md) 部署 K8s 推理服务，且 KV 池化可正常读写。

### 使用场景

- **主动缩容**：缩减实例数时，保留成功迁出的缓存副本。
- **故障重配置**：故障策略需要重配置整个实例时，尝试迁出缓存副本。

### 使用样例

#### 配置与部署

1. 在部署目录的 `user_config.json` 中设置迁移开关。以下为配置片段。

   ```json
   {
     "motor_controller_config": {
       "fault_tolerance_config": {
         "enable_fault_tolerance": true,
         "enable_kv_migration": true,
         "enable_kv_migration_on_reconfiguration": true,
         "kv_migration_timeout_sec": 30
       }
     },
     "kv_cache_store_config": {
       "backend": "memcache",
       "local_service_mode": "standalone",
       "enable_kv_drain_on_scale_in": true
     }
   }
   ```

   | 配置项 | 说明 |
   | --- | --- |
   | `enable_kv_migration` | 迁移总开关，默认值：false。 |
   | `enable_kv_migration_on_reconfiguration` | 整实例故障重配置前尝试迁移，默认值：false。使用该场景时同时启用故障容错。 |
   | `enable_kv_drain_on_scale_in` | 主动缩容前尝试迁移。默认值：false。总开关和本开关同时开启时，须显式配置 `local_service_mode: "standalone"`，后端须为 `memcache`。 |
   | `kv_migration_timeout_sec` | 两个场景共用的迁移预算，单位为秒，接受整数或小数。默认值：30秒。取值范围：[1,600]。重配置按实例计时，缩容按退出的 Pod 计时。 |
   | `drain_api_url` | 可选。默认使用 kv-store Service 和 `metrics_port` 生成地址，端口默认值：50090。 |

   两个迁移场景可独立开启，均需开启总开关。配置项的完整路径见[配置参考](../../../configuration/config_reference.md)。

2. 在部署使用的 `mmc-local-standalone.conf` 中将 `ock.mmc.local_service.dram.size` 设为大于 0 的值。仓库模板位于 `examples/deployer/startup/roles/kv_store_backends/memcache/`。按节点内存和缓存规模配置容量，并在部署后检查实际可用池容量。

3. 使用包含以上配置和配套 `env.json` 的目录部署。把示例中的目录替换为实际路径。

   ```bash
   cd examples/deployer
   python3 deploy.py --config_dir "<已配置的 MemCache 部署目录>" --nostep
   ```

   修改迁移总开关后，重新部署 Controller 和引擎 Pod。修改主动缩容开关或迁移预算后，重新生成并应用引擎工作负载，使环境变量和退出宽限期生效。开启主动缩容迁移时，默认 30 秒的迁移预算对应至少 60 秒的 Pod 退出宽限期。

#### 主动缩容

在同一份 `user_config.json` 中调低 `motor_deploy_config` 下的实例数，再执行以下命令。

```bash
cd examples/deployer
python3 deploy.py --config_dir "<已配置的 MemCache 部署目录>" --update_instance_num --nostep
```

#### 故障重配置

开启对应开关后，由故障策略在需要重配置整个实例时自动触发。

### 验证特性

1. 在日志中查找 `drain_id`。主动缩容时可提前采集退出 Pod 的日志。故障重配置时查看 Controller 日志。

   ```bash
   # 主动缩容
   kubectl logs -f <engine-pod> -n <namespace> | grep --line-buffered 'drain_id'
   # 故障重配置
   kubectl logs <controller-pod> -n <namespace> | grep 'KV migration'
   ```

2. 使用该 ID 查询 MetaService。在能访问 MetaService 且已设置 `MMC_DRAIN_API_URL` 的引擎 Pod 中执行以下命令。

   ```bash
   curl -fsS "$MMC_DRAIN_API_URL/api/v1/drain_jobs/query?drain_id=<drain_id>"
   ```

   查看 `status`、`moved_blobs`、`moved_bytes`，以及 `failed_keys`、`oom_keys`、`skipped_keys` 和 `cancelled_keys`。状态为 `done` 表示作业已结束。结合计数判断搬运结果。源端没有待搬副本时，搬运量可以为 0。

## 常见问题

### 找不到迁移作业

**问题描述**

缩容或重配置后，日志中没有 `drain_id`。

**原因分析**

迁移配置可能尚未生效，或池中没有符合条件的目标实例。

**解决步骤**

核对总开关和对应的场景开关，确认同一池中有可用目标。主动缩容时，确认目标会被保留，并检查退出 Pod 的日志。

### 迁移接口不可用

**问题描述**

访问 NodeManager 的 `GET /node-manager/migration/inventory` 时返回错误。

**原因分析**

管理地址、路由或迁移后端可能不可用。

**解决步骤**

按实际协议、地址和端口访问管理接口，启用 TLS 时使用对应凭据。收到 `404` 时检查地址和启动配置。收到 `502` 或 `503` 时检查本地迁移服务和 MetaService。若缩容日志显示 Controller 的 `exit-targets` 返回 `404`，确认 Controller 已重新部署。

### BM 注册超时

**问题描述**

日志报 `bm register failed` 和 `-3004`。

**原因分析**

`-3004` 表示超时。

**解决步骤**

检查 MetaService 是否就绪、地址和端口是否可达。若问题出现在更换软件包后，再核对两端的 MemCache 和 MemFabric 版本。

### 池中没有缓存可迁移

**问题描述**

迁移作业没有搬运缓存。

**原因分析**

独立 LocalService 的池可能尚未初始化，或没有请求向池中写入缓存。

**解决步骤**

确认独立 LocalService 正常运行、`dram.size` 大于 0，并确认已有请求写入缓存。若报 `Invalid key node_label`，检查 MemCache 版本是否支持该配置项。
