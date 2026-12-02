# KV 池化迁移能力

## 特性介绍

KV 池化迁移能力用于在推理实例被主动缩容或故障重配置前，先把该实例所在节点的 standalone MemCache KV Cache 迁移到其他活跃实例，使被迁出实例上的缓存前缀仍可被后续请求复用，减少重复 Prefill 计算，缩短实例恢复后的首字时延。

该特性默认关闭。开启后由总开关统一控制迁移接口注册、环境变量注入和 standalone MemCache 的 drain 标签写入；两条迁移链路分别由两个子开关控制：实例重配置前迁移、主动缩容前迁移。

### 工作原理

1. Motor 在启动时读取 `fault_tolerance_config.enable_kv_migration`。关闭时 Controller 与 NodeManager 只注册原有管理接口，preStop 仅摘流并等待请求排空；开启时才注册 `/node-manager/migration/*` 一组接口，并在引擎 Pod 中注入迁移所需的 drain 地址和 Pod UID。
2. **实例重配置链路**：故障策略判定需要重配置整个实例时，Controller 先将实例从调度池隔离，再向其他活跃实例发现迁移目标；对有注册 Pod UID 的源 Pod 并行提交 drain 作业，各源共用整个实例的截止时间，全部处理完或预算到期后再停止实例，随后按原有流程完成实例重建。
3. **主动缩容链路**：实例数减少时，被缩实例的 Pod 进入终止流程。preStop 先按 `--max-wait` 摘流并等待在途请求排空，再提交一次 drain；NodeManager 向 Controller 申请退出目标，Controller 依据幸存实例的注册信息规划目标，drain 完成后 preStop 才放行 Pod 退出。
4. 两条链路共用同一个预算参数 `kv_migration_timeout_sec`，但起算点不同：

    - **实例重配置**：实例被隔离出调度后立即开始计时。`evacuate_instance` 以 `time.monotonic() + kv_migration_timeout_sec` 作为整个实例的截止时间，有 Pod UID 的源 Pod 共用该截止时间；这条路径不等待请求排空。
    - **主动缩容**：preStop 先按 `--max-wait` 完成摘流与请求排空，再把 `kv_migration_timeout_sec` 传给 `POST /node-manager/migration/prepare-exit`，按退出的 Pod 单独计时。

    两条链路的目标发现、提交和轮询都在各自预算内完成；到期后都会尽力取消已知作业，然后继续原有的停止或退出流程。
5. 迁移以 KV 段的所有权转移完成，不在节点间复制全量数据，因此迁移耗时与池内数据量弱相关，主要取决于目标发现与元数据提交。

### 核心功能

- **重配置前迁移**：整实例重配置前把源实例的池化数据迁出，避免实例重建后缓存全部失效。
- **缩容前自动迁移**：减少实例数时在 preStop 阶段完成迁移，缩容后剩余实例可直接命中被迁出的前缀。
- **预算与宽限期联动**：仅在开启主动缩容迁移并重新生成工作负载时生效。部署器在 `enable_kv_migration` 与 `enable_kv_drain_on_scale_in` 同时为 `true` 时，把引擎 Pod 的 `terminationGracePeriodSeconds` 写成 `max(原值, 30 + ceil(kv_migration_timeout_sec))`。只开启重配置迁移不会修改该值；原值大于计算结果时保留原值。
- **失败降级**：迁移失败、目标不可达或超出预算时不阻断 Pod 退出，请求退化为重新 Prefill 计算，业务不返回错误。

### 约束与限制

| 约束维度 | 要求 |
|----------|------|
| 硬件 | 建议使用 Atlas 800I A3超节点服务器。Atlas 800I A2推理服务器与 Ascend 950PR&950DT系列产品运行时会强制 `inprocess`，不满足 standalone 前提，暂不推荐使用。 |
| 部署方式 | 仅支持 K8s 部署。`single_container` 形态将所有实例部署在同一个 Pod 内，无法启用跨 Pod 的主动缩容迁移。 |
| 部署场景 | 除待迁出实例外，至少还有一个模型、引擎和并行配置相同且处于 ACTIVE 的实例。没有兼容目标时，重配置与缩容都会跳过迁移，继续原有的停止或退出流程。 |
| 存储后端 | 仅支持 `kv_cache_store_config.backend` 为 `memcache`，且 `local_service_mode` 必须为 `standalone`。部署器在 `enable_kv_drain_on_scale_in` 开启时会校验这两项，不满足直接报错。 |
| 软件依赖 | 需要支持 drain 作业的 memcache_hybrid 版本，且引擎侧与 kv-store 侧必须为同一版本。两侧版本不一致时，LocalService 启动报 `bm register failed, error code -3004`。 |
| 特性互斥 | standalone 与 `inprocess` 互斥。drain 依赖独立 LocalService 持有的 DRAM 池，改用 `inprocess` 绕开 standalone 的启动问题等于放弃迁移能力。 |
| 触发方式 | preStop 是所有 Pod 终止的统一入口，缩容、删除 Pod、滚动更新和节点驱逐都会执行。接口不区分终止原因，开启缩容迁移后，任何 Pod 重建都会带来一次 drain 等待。 |
| 生效方式 | 总开关为进程级开关，由 Controller、NodeManager 和 preStop 在启动时读取。修改后必须重新部署引擎 Pod，只刷新 ConfigMap 不会改变已运行进程的行为。 |
| 容量 | 完整迁移要求目标实例有可写空间，当空间不足时，将损失部分迁移数据。 |

## 特性使用

### 环境准备

- 已参见 [KV 池化能力](./README.md) 与 [MemCache 后端特性](./memcache.md)，完成 PD 分离或 PD 混部服务的 K8s 部署，KV 池化链路正常。
- 已确认 `kv_cache_store_config.backend` 为 `memcache`，`local_service_mode` 为 `standalone`，且引擎 Pod 内存在独立的 LocalService 进程。
- 已按节点内存规划设置 `mmc-local-standalone.conf` 的 `dram.size`，保证 DRAM 池容量大于 0。
- 已确认引擎侧与 kv-store 侧使用同一版本的 memcache_hybrid 与 memfabric_hybrid。
- 具备 K8s 集群管理员的 kubectl 权限，集群内已存在全量部署生成的 ConfigMap `motor-config`。

### 使用样例

**操作步骤**

1. 配置迁移开关。

   在 `user_config.json` 的 `motor_controller_config.fault_tolerance_config` 中开启总开关，并按需要开启重配置前迁移：

   ```json
   "motor_controller_config": {
     "fault_tolerance_config": {
       "enable_fault_tolerance": true,
       "enable_kv_migration": true,
       "enable_kv_migration_on_reconfiguration": true,
       "kv_migration_timeout_sec": 30
     }
   }
   ```

   **表 1** 迁移相关参数说明

   | 配置项 | 类型 | 取值范围 | 必填/选填 | 默认值 | 说明 |
   |--------|------|----------|-----------|--------|------|
   | enable_kv_migration | bool | true / false | 选填 | false | 迁移总开关。关闭时迁移接口不注册、相关环境变量不注入、standalone 配置不写 drain 标签。 |
   | enable_kv_migration_on_reconfiguration | bool | true / false | 选填 | false | 实例重配置前迁移子开关。需先开启总开关，且故障策略判定需要重配置整个实例时才生效。 |
   | kv_migration_timeout_sec | int / float | 1～600 | 选填 | 30 | 重配置与主动缩容共用的迁移预算，单位：秒。重配置按整个实例共用截止时间，缩容按退出的 Pod 单独计时；开启缩容迁移时同时决定引擎 Pod 的终止宽限期。 |

2. 开启主动缩容前迁移。

   在 `kv_cache_store_config` 中确认后端与部署模式，并开启缩容 drain：

   ```json
   "kv_cache_store_config": {
     "backend": "memcache",
     "local_service_mode": "standalone",
     "enable_kv_drain_on_scale_in": true
   }
   ```

   **表 2** 缩容迁移参数说明

   | 配置项 | 类型 | 取值范围 | 必填/选填 | 默认值 | 说明 |
   |--------|------|----------|-----------|--------|------|
   | backend | string | memcache | 必填 | memcache | 迁移只支持 MemCache 后端。 |
   | local_service_mode | string | standalone | 开启缩容迁移时必填 | 未填写时为空字符串，不会套用硬件默认值 | 开启缩容迁移时，部署器直接比较该字段是否为字面量 `standalone`。留空或填 `inprocess` 都会报错 `enable_kv_drain_on_scale_in requires standalone Memcache`；总开关为 `false` 时不做该校验。 |
   | enable_kv_drain_on_scale_in | bool | true / false | 选填 | 未配置，关闭 | 主动缩容前迁移子开关。同时受总开关控制，总开关关闭时不生效。 |
   | drain_api_url | string | HTTP 地址 | 选填 | `http://<kv-store 服务名>:50090` | drain 作业接口地址。一般无需配置，由部署器根据 kv-store Service 生成。 |

3. 设置 standalone 的 DRAM 池。

   编辑 `examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-standalone.conf`，把 `dram.size` 设为大于 0 的值：

   ```text
   ock.mmc.local_service.dram.size = 2GB
   ock.mmc.local_service.max.dram.size = 1024GB
   ock.mmc.local_service.dram.best_effort.enabled = true
   ```

   > [!NOTE] 说明
   > 仓库模板中该文件默认 `dram.size = 0GB`，表示该进程不管理 DRAM。启用迁移前必须改为大于 0，否则 LocalService 无法分配池内存，引擎日志出现 `Alloc blob failed code=-1`，池始终为空。示例中的 2GB 仅为模板量级，需按并发写入量与节点内存重新规划。引擎侧读取的 `mmc-local-inprocess.conf` 在 standalone 模式下保持 `dram.size = 0GB`，不要修改。

4. 重新部署服务。

   ```bash
   cd examples/deployer
   python3 deploy.py --config_dir ../../model_configs/vllm --nostep
   ```

   **部署注意**

   - 迁移开关属于进程级配置。`deploy.py --update_config` 只刷新 ConfigMap，不会改变已运行进程的开关状态，必须重新部署引擎 Pod。
   - 部署器在开启缩容迁移时会按预算抬高 `terminationGracePeriodSeconds`。若调整 `kv_migration_timeout_sec`，需要重新生成并部署工作负载。
   - 引擎节点 DRAM 池按 `dram.size` 预留。多实例同节点部署时，预留总量随实例数线性增长，需要提前确认节点内存余量。

5. 触发主动缩容链路。

   修改 `motor_deploy_config` 中的实例数后，执行扩缩容：

   ```bash
   python3 deploy.py --config_dir ../../model_configs/vllm --update_instance_num --nostep
   ```

   预期日志中出现 preStop 的迁移记录，随后 Pod 正常退出，实例数更新完成。

6. 触发实例重配置链路。

   由故障策略判定需要重配置整个实例时自动触发，无需单独调用接口。可在 Pod 日志中确认 Controller 先发起迁移、再停止实例的顺序：

   ```bash
   kubectl logs <controller-pod> -n <namespace> | grep -iE "evacuate|migration"
   ```

### 验证特性

1. 确认迁移环境变量已注入引擎 Pod。

   ```bash
   kubectl exec <engine-pod> -n <namespace> -- env | grep -E "MMC_ENABLE_KV_DRAIN_ON_SCALE_IN|MMC_DRAIN_API_URL|POD_UID"
   ```

   三项同时存在，说明总开关已生效（`backend` 为 `memcache` 且 `enable_kv_migration` 为 `true` 时注入）。其中 `MMC_ENABLE_KV_DRAIN_ON_SCALE_IN` 的取值由缩容子开关决定：只开启重配置迁移时为 `false`，值为 `false` 不代表总开关失效。

2. 确认迁移接口已注册。

   ```bash
   kubectl exec <engine-pod> -n <namespace> -- \
     curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:1026/node-manager/migration/inventory
   ```

   开启时返回 200（MemCache 尚未就绪时可能返回 503）；关闭时返回 404。`/status` 必须带 `drain_id` 查询参数，不带参数时开启态返回 422、关闭态返回 404，不能用它区分接口是否正常。

3. 确认 standalone 配置已写入 drain 标签。

   ```bash
   kubectl exec <engine-pod> -n <namespace> -- \
     grep -n "node_label" /usr/local/Ascend/Motor/conf/mmc-local-standalone.conf
   ```

   开启时应出现一行 `ock.mmc.local_service.node_label = <Pod IP>`；关闭时不应写入。标签只写入 standalone 的 LocalService 配置，不写入引擎侧配置。

4. 采集迁移前后的池使用量。

   ```bash
   kubectl exec <engine-pod> -n <namespace> -- sh -c \
     'curl -s "$MMC_DRAIN_API_URL/api/v1/capacity/segment_remaining"'
   ```

   `segment_remaining` 由 kv-store 上的 MetaService 提供，默认端口 `50090` 绑在 kv-store Pod 上；引擎侧需通过 `MMC_DRAIN_API_URL`（形如 `http://<kv-store 服务>:50090`）访问，`127.0.0.1:50090` 在引擎 Pod 内不可达。响应是全集群的 `segments[]`，在缩容或重配置前后各采集一次，比较各 segment 的 `used_bytes`：源段减少、目标段增加，总量基本守恒。

5. 发送两次相同长前缀的请求，验证迁移后的缓存复用。

   ```bash
   curl -X POST http://<服务IP>:<服务端口>/v1/chat/completions \
        -H "Content-Type: application/json" \
        -d '{"model":"<model_name>","messages":[{"role":"user","content":"<相同的长前缀和问题>"}]}'
   ```

**预期输出**

- 引擎 Pod 中存在三项环境变量；`MMC_ENABLE_KV_DRAIN_ON_SCALE_IN` 为 `true` 表示缩容迁移会执行，为 `false` 表示只开启了重配置迁移。
- `inventory` 接口在开启时返回 200（或 MemCache 未就绪时 503），关闭总开关后返回 404。
- standalone 配置中存在 `node_label`，值为本 Pod IP。
- 缩容或重配置完成后，对应 segment 的 `used_bytes` 在目标侧增长、源侧减少，总量基本守恒。
- 两次请求均返回 HTTP 200，第二次请求的首字时延明显低于首次，且池 `used_bytes` 有增长。

> [!NOTE] 说明
> 仅凭"请求返回 200"或"第二次请求更快"不能证明迁移生效。vLLM 自身的前缀缓存也会让第二次请求变快，必须以池 `used_bytes` 的变化和 drain 终态为准。

## 常见问题

### 开启后引擎启动失败，日志报 bm register failed，错误码 -3004

**问题描述**

开启迁移并重启后，LocalService 无法完成 BM 注册，引擎反复重启，推理服务不可用。

**原因分析**

引擎侧与 kv-store 侧的 memcache_hybrid 版本不一致，元数据服务与客户端 ABI 不匹配。常见于只替换了其中一侧的安装包。

**解决步骤**

1. 分别确认引擎 Pod 与 kv-store Pod 内 memcache_hybrid 的版本。
2. 将两侧升级到同一版本后重新部署。
3. 确认 memfabric_hybrid 与 memcache_hybrid 成对替换，单独替换 memcache 会报 `ImportError`。

### 缩容时 preStop 失败，日志报 exit-targets 404

**问题描述**

开启缩容迁移后缩容实例，preStop 返回失败，Pod 仍被终止，但没有发生迁移。

**原因分析**

`/controller/migration/exit-targets` 只在 Controller 进程启动时读到 `enable_kv_migration=true` 才会注册。返回 404 说明当前进程没有这条路由：总开关未打开，或镜像/部署版本不含该特性、没有按新配置重新部署。

**解决步骤**

1. 确认 `fault_tolerance_config.enable_kv_migration` 为 `true`，且修改后已重新部署 Controller（该开关在启动时读取，不支持热更新）。
2. 确认 Controller 使用的镜像包含该特性，且与引擎、kv-store 的版本一致。
3. 重新部署后确认该接口不再返回 404，再执行缩容并核对池字节合并。

### 开启后服务返回 503，引擎日志报 Invalid key node_label

**问题描述**

开启迁移后 Pod 处于 Running，但推理请求返回 503，引擎反复重启。

**原因分析**

standalone 配置写入了 `ock.mmc.local_service.node_label`，而当前 memcache_hybrid 版本不识别该键，配置加载失败导致池初始化返回 -1。

**解决步骤**

1. 确认 memcache_hybrid 版本支持 drain 与 node_label。
2. 关闭总开关并重建 Pod，确认配置中不再写入该键。
3. 若环境曾以开启态运行过，关闭开关不会清除已有的 `node_label`，需要重建 Pod 以恢复镜像内原始配置。

### 池始终为空，引擎日志报 Alloc blob failed

**问题描述**

服务和推理都正常，但池 `used_bytes` 始终为 0，迁移也无数据可迁。

**原因分析**

`mmc-local-standalone.conf` 的 `dram.size` 为 0GB，独立 LocalService 没有可管理的 DRAM 池。

**解决步骤**

1. 把 standalone 配置中的 `dram.size` 设为大于 0。
2. 重新部署，使 ConfigMap 与容器内配置同步更新。
3. 发送长前缀请求后确认池 `used_bytes` 增长。

### 缩容后业务变快不明显，怀疑迁移未生效

**问题描述**

缩容成功，Pod 正常退出，但剩余实例的首字时延没有明显改善。

**原因分析**

可能是迁移未发生，也可能是请求前缀未命中被迁移的数据。前缀缓存有最小入池粒度，且请求需与迁移数据的前缀一致才会命中。

**解决步骤**

1. 用相同的长前缀分别发送两次请求，确认第二次的池 `used_bytes` 有增长。
2. 检查 preStop 日志中是否出现 drain 终态与迁移字节数。
3. 对比缩容前后目标实例池的已用字节，确认源实例数据已合并。
