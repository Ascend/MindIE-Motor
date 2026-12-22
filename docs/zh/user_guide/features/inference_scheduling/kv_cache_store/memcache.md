# MemCache 后端特性

## 特性介绍

MemCache 是 MindIE Motor 默认的 KV 池化后端，基于镜像预装的 [memcache_hybrid](https://gitcode.com/Ascend/memcache) 实现跨请求 KV Cache 复用，可提升缓存命中率并降低 TTFT。Ascend 950PR&950DT系列产品跨超节点场景（UB_RTP / UBoE / 1825 网卡 Host RoCE）的增量配置参见 [Ascend 950PR&950DT系列产品跨超节点场景 MemCache 部署指导](memcache_950.md)。

### 工作原理

MemCache 由集中式的 `MetaService`（管理全局元数据）和运行在各引擎节点上的 `LocalService`（管理本地 DRAM 池）组成。`LocalService` 支持同进程（`inprocess`）和独立进程（`standalone`）两种部署模式。开启可选的 KV Events 广播后，`MetaService` 通过 ZMQ 发布池化层（DRAM / SSD）块事件（携带所在节点 `backend_id`），与引擎侧事件共同接入 `kv-conductor` 索引，供 Coordinator 优先将请求路由到缓存所在的本地节点、减少跨节点拉取；开启可选的 UBSIO 后，可将冷数据下沉到本地 NVMe SSD，构成 HBM → DRAM → SSD 三级缓存。

### 核心功能

- **LocalService 双模式**：支持 `inprocess`（集成在 vLLM 进程内，部署简单）和 `standalone`（独立进程，由 NodeManager 拉起并守护，内存隔离更好）。
- **KV Events 广播（对接缓存感知调度）**：`MetaService` 通过 ZMQ 广播池化层 KV 块事件并标识数据所在节点（`backend_id`），接入 `kv-conductor` 后供 Coordinator 优先命中本地缓存、降低跨节点读取开销。
- **SSD 三级缓存（UBSIO）**：接入本地独占 NVMe SSD 扩展缓存总容量，承接从 DRAM 淘汰的冷 KV Cache，延长缓存保留周期。
- **多服务 `kv_store` 共享**：支持跨推理服务复用 `kv_store`，通过 `target_job_id` 配置指向目标服务的 `kv_store`，减少重复缓存开销。

### 约束与限制

| 约束维度 | 要求 |
|----------|------|
| 硬件 | 支持 Atlas 800I A2推理服务器、Ascend 950PR系列产品、Atlas 800I A3超节点服务器。 |
| 部署场景 | 仅支持 PD 分离部署场景。 |
| 引擎 | 仅支持 vLLM 推理引擎。 |
| 部署模式 | Atlas 800I A2推理服务器固定使用 `inprocess`。Atlas 800I A3超节点服务器支持 `inprocess` 和 `standalone`（推荐，启用独立进程须显式设置为 `standalone`）。Ascend 950PR 系列产品在独立 Kubernetes vLLM 引擎 Pod 中使用 Device UB 纯 DRAM 池时，推荐显式设置 `local_service_mode=standalone`。 |
| 软件依赖 | 基础能力开箱即用（`memcache_hybrid` 已预装）；开启 KV Events 广播需 `memcache_hybrid` v1.2.0 及以上版本。 |
| 其他限制 | 最小入池粒度为 128 token（更短的 prompt 不会入池）；新写入须先在 DRAM 分配连续空间。 |

## 特性使用

### 环境准备

已完成基础 P/D 分离服务部署且运行正常（`memcache_hybrid` 已预装在 MindIE Motor 镜像中，无需额外安装）。

若部署使用大页，在每个提供 DRAM 池的节点上按实际页大小核对容量：

- **A2/A5（Linux HugeTLB）**：运行 `ls /sys/kernel/mm/hugepages` 查看支持的页大小。以 2 MiB 为例，在 `/sys/kernel/mm/hugepages/hugepages-2048kB/` 下读取 `nr_hugepages` 和 `free_hugepages`，分别核对总页数和空闲页数。空闲容量等于空闲页数乘以单页大小。
- **A3（使用内存语义 HDK 时）**：运行 `ls /proc/ka/rsv_mem/` 查看驱动提供的页大小。以 1 GiB 为例，读取 `/proc/ka/rsv_mem/1GB_gran/allocated`，核对各 NUMA 节点及整机的实际分配块数和已用块数。

调整预留容量的步骤见 [MemFabric 大页配置](https://memfabric-hybrid.readthedocs.io/zh-cn/latest/wiki/user_guide/memory_transport/大页配置/)。

### A2/A5 的 MemCache 大页配置

在 Kubernetes 上使用 2 MiB 静态大页时，先按下文表 2 选择 `kv_cache_store_config.local_service_mode`。两种模式的 `ock.mmc.local_service.dram.size` 含义不同。

- **`inprocess` 按 worker 数计算。** 每个使用 MemCache 的 vLLM worker 在进程内分配自己的 DRAM 池。单个 Pod 的大页配额 = 每个 worker 的有效容量 × 该 Pod 内使用 MemCache 的 worker 数。仅当每张卡运行一个这样的 worker 时，才可直接乘以卡数。
- **`standalone` 按独立服务的总容量计算，不乘卡数或 worker 数。** 在 A5 Device UB 环境中，NodeManager 在同一节点上最多拉起一个独立的 LocalService。运行该服务的 Pod 按池容量申请一次大页，其他 worker 作为客户端共享该池。

下表以 `16GB` 为例对比两种模式。`inprocess` 每卡运行一个使用 MemCache 的 worker，`standalone` 的配额针对运行独立服务的 Pod。

| 模式 | 设置 `dram.size` 的文件 | 4 卡 Pod | 8 卡 Pod |
| --- | --- | --- | --- |
| A2、A5 `inprocess` | `mmc-local-inprocess.conf`，每个 worker 为 `16GB` | `64Gi` | `128Gi` |
| A5 `standalone` | `mmc-local-standalone.conf`，独立服务总容量为 `16GB` | `16Gi` | `16Gi` |

1. 在 `examples/deployer/startup/roles/kv_store_backends/memcache/` 下按需修改上表中的配置文件。修改容量、切换模式或调整 `inprocess` 的 worker 数后，请重新计算配额并手动修改 YAML。

   - A5 `inprocess` 保留模板的 `0GB` 时，启动脚本使用 `env.json` 中的 `motor_common_env.MMC_A5_INPROCESS_DRAM_SIZE`，未设置时每个 worker 使用 `16GB`。按替换后的值计算配额。
   - A5 `standalone` 的 worker 配置 `mmc-local-inprocess.conf` 保持 `0GB`。部署前必须将 `mmc-local-standalone.conf` 中的 `0GB` 改为正数，否则 NodeManager 启动校验失败。

2. 在 `examples/deployer/yaml_template/` 下修改实际使用的模板。`infer_service_set` 使用 `infer_service_template.yaml`，`multi_deployment` 使用 `engine_template.yaml`。将引擎容器的 `resources.requests.hugepages-2Mi` 和 `resources.limits.hugepages-2Mi` 设为相同的计算值。多个 Pod 组成一个实例时，分别计算各 Pod 的配额。

   例如，8 卡 Pod 运行一个 `standalone` 服务时，在 `mmc-local-standalone.conf` 中设置 `ock.mmc.local_service.dram.size = 16GB`，在 `mmc-local-inprocess.conf` 中保持 `0GB`。将以下两项合并到引擎容器已有的 `resources` 中，保留其他资源配置。

   ```yaml
   resources:
     requests:
       hugepages-2Mi: 16Gi
     limits:
       hugepages-2Mi: 16Gi
   ```

   如果进程通过 `/dev/hugepages` 使用宿主机大页，请确认节点已在该目录挂载 2 MiB 的 `hugetlbfs`，并用 `hostPath` 将该目录挂载到容器内的同一路径。已有挂载可直接复用，同一容器的两个挂载路径无需重复计算配额。

3. 在 `examples/deployer/` 下运行 `python3 deploy.py --config_dir <配置目录> --dry-run`。检查 `output_yamls/` 中生成的配额和挂载，确认候选节点有足够的空闲大页和可调度的 `hugepages-2Mi` 资源。配额过大可能导致 Pod 无法调度，过小可能导致池分配失败或实际容量不足。

### 使用样例

在 P/D 分离服务部署基础上，先完成步骤 1～3，启用基础 DRAM 池化；根据需要完成步骤 4～6 的可选配置，最后按步骤 7 部署服务。

**操作步骤**

1. 配置 LocalService 通信协议

   打开 `examples/deployer/startup/roles/kv_store_backends/memcache/` 目录下的 `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf`，根据硬件和组网方式，将两份文件中的 `ock.mmc.local_service.protocol` 都设置为表 1 对应的值。

   **表 1** LocalService 通信协议选型

   | 硬件平台 | 组网场景 | `ock.mmc.local_service.protocol` |
   | --- | --- | --- |
   | Atlas 800I A2推理服务器 | RoCE | `device_rdma` |
   | Atlas 800I A3超节点服务器 | HCCS | `device_sdma` |
   | Ascend 950PR系列产品 | Device UB | `device_urma` |
   | Ascend 950PR系列产品 | 1825 网卡 / Host RoCE | `device_rdma` |
   | Ascend 950PR系列产品 | UB_RTP | `device_ub_rtp` |
   | Ascend 950PR系列产品 | UBoE | `device_urma` |

   >[!NOTE] 说明
   >Ascend 950PR系列产品在 Device UB 环境选择 `standalone` 时，标准部署脚本（`common.sh`）会自动将两份运行文件的协议和部署模式写为 `ock.mmc.local_service.protocol = device_urma`、`ock.mmc.local_service.deployment_mode = standalone`。手工部署并绕过该脚本时，两份文件的协议须一致；使用 `host_shm:device_urma` 时，两份均须显式设置 `deployment_mode=standalone`，历史 `device_urma` 配置可省略该字段。

2. 选择 `local_service_mode`，配置 DRAM 容量和 `kv_cache_store_config`

   先根据表 2 选择当前硬件支持的 `local_service_mode`，再按对应模式配置 DRAM 容量和 `user_config.json`。

   >[!NOTE] 说明
   >两份 `.conf` 配置模板中的以下参数适用于两种部署模式。
   >- `ock.mmc.local_service.dram.best_effort.enabled` 默认为 `true`，建议保持开启。当配置的 DRAM 容量超过实际可用内存时，LocalService 会尝试按实际可用内存分配。
   >- `ock.mmc.local_service.max.dram.size` 表示单个进程的 DRAM 池容量上限，默认为 `1024GB`。
   >- `ock.mmc.local_service.world_size` 表示最大支持的 Rank 数量，默认为 `256`，请根据实际部署规模配置。

   **表 2** `local_service_mode` 硬件支持情况

   | 硬件平台 | 支持的 `local_service_mode` |
   | --- | --- |
   | Atlas 800I A2推理服务器 | `inprocess` |
   | Atlas 800I A3超节点服务器 | `inprocess` / `standalone`（推荐） |
   | Ascend 950PR系列产品 | `inprocess` / `standalone`（推荐，仅支持 Device UB 纯 DRAM 池） |

   A3 和 A5 的 MemCache 典配均在 `user_config.json` 的 `kv_cache_store_config` 中显式设置 `"local_service_mode": "standalone"`。自定义配置也推荐在此显式指定模式。`deploy.py` 根据该字段判断是否为 A5 独立池下发 `MMC_DRAIN_API_URL`，仅设置环境变量不能替代这一步。

   未指定 `local_service_mode` 时，启动脚本读取当时生效的 `MMC_LOCAL_SERVICE_MODE`。两者均未设置时，仍使用 `inprocess`。

   在 A5 上使用 Host RoCE、UB_RTP、SSD、Slurm 或单容器（`single_container`）部署时，请在 `user_config.json` 中将 `local_service_mode` 改为 `inprocess`。单容器不支持 A5 独立 LocalService，标准 Slurm 脚本未挂载节点共享锁目录。切换后请按表 1 配置通信协议，并按每个 worker 核算 DRAM 容量。

   **`inprocess` 模式配置**

     1. 配置 DRAM 容量（`mmc-local-inprocess.conf` 中的默认值为 `0GB`）：
        - Atlas 800I A2推理服务器和 Atlas 800I A3超节点服务器：将 `ock.mmc.local_service.dram.size` 设为每个 worker 的 DRAM 容量，且须大于 0，例如 `16GB`。
        - Ascend 950PR系列产品：在 `mmc-local-inprocess.conf` 中将 `ock.mmc.local_service.dram.size` 设为每个 worker 的容量，例如 `16GB`。仅当保留模板的 `0GB` 时，启动脚本才读取 `env.json` 中的 `motor_common_env.MMC_A5_INPROCESS_DRAM_SIZE`，未配置该值时使用 `16GB`。
     2. 在 `user_config.json` 顶层配置 `kv_cache_store_config`（`local_service_mode` 可省略或设为 `"inprocess"`）：

        ```json
        "kv_cache_store_config": {
          "backend": "memcache"
        }
        ```

   **`standalone` 模式配置**

     1. 分别配置两份 `.conf` 文件中的 DRAM 容量：
        - `mmc-local-inprocess.conf`（vLLM worker 客户端）：保持 `ock.mmc.local_service.dram.size = 0GB`。
        - `mmc-local-standalone.conf`（独立 LocalService 进程）：A3 和 A5 均须在部署前按主机内存预算将 `ock.mmc.local_service.dram.size` 设为正数容量（如 `100GB`）。在 A5 上，若该字段缺失或仍为 `0GB`，NodeManager 会在引擎启动前报错。
     2. 在 `user_config.json` 顶层配置 `kv_cache_store_config`（须显式设置 `"local_service_mode": "standalone"`）：

        ```json
        "kv_cache_store_config": {
          "backend": "memcache",
          "local_service_mode": "standalone"
        }
        ```

     >[!NOTE] 说明
     >Ascend 950PR系列产品启用 Device UB `standalone` 时的补充要点：
     >- 仅支持纯 DRAM 池，不启用 SSD，`ock.mmc.local_service.hbm.size` 须保持为 `0GB`。

   **表 3** `kv_cache_store_config` 参数说明

   | 配置项 | 类型 | 取值 | 必填 | 说明 |
   | --- | --- | --- | --- | --- |
   | `backend` | string | `"memcache"` | 是 | 须与 `AscendStoreConnector` 中的 `backend` 一致。 |
   | `local_service_mode` | string | `"inprocess"` / `"standalone"` | 否 | 按表 2 选择当前硬件支持的模式。 |
   | `mode` | string | `"combined"` | 否 | A5 Device UB 独立 DRAM 池要求使用合设模式，默认值为 `"combined"`，可省略该字段。 |
   | `target_job_id` | string | 目标服务 `job_id` | 否 | 复用其他推理服务的 `kv_store`，配置及回退规则见步骤 4。 |

   **A5 Device UB 的 `standalone` 补充配置**

   P/D 分别部署为独立的 Kubernetes vLLM 引擎 Pod 时，在前述配置基础上还需：

   1. 在 P/D 的 `env.json` 中将 `ASCEND_LOCAL_COMM_RES` 设为 `{"version":"1.3"}`，保持 `ASCEND_LOCAL_COMM_RES_PATH` 为空，且 `MF_HYBM_RDMA_USE_HCOMM` 不能为 `1`。
   2. 同节点的 P/D Pod 须将宿主机目录 `/run/mindie-motor/memcache` 读写挂载到容器内的同一路径，并确保 NodeManager 有写权限。标准 Kubernetes 部署器会自动挂载此目录。
   3. 同节点多个 Pod 共享一个 LocalService 时，保持 `motor_controller_config.fault_tolerance_config.enable_kv_migration` 关闭（默认值为 `false`）。启用 [KV 池化迁移](./kv_migration.md) 时，每个参与迁移的 Pod 都须拥有独立的本地 LocalService，并能访问 MetaService 的 HTTP 接口。

3. 配置 Prefill 和 Decode 实例的 `kv_transfer_config`

   在 `user_config.json` 中，分别修改 `motor_engine_prefill_config.engine_config.kv_transfer_config` 和 `motor_engine_decode_config.engine_config.kv_transfer_config`，按以下顺序将原有的单个 Connector 配置改为 `MultiConnector`：

   1. **设置外层 Connector**：将外层 `kv_connector` 设为 `"MultiConnector"`，保留原有的 `kv_role`（Prefill 为 `"kv_producer"`，Decode 为 `"kv_consumer"`），并添加 `kv_connector_extra_config.connectors` 数组。原有的 `kv_port` 等传输字段应移入子 Connector。
   2. **保留 P/D 实时传输配置**：将原有传输 Connector 的配置（包括 `kv_connector`、`kv_role`、`kv_port` 和自定义参数）移入数组第一位 `connectors[0]`。根据模型典配和配套版本选择 `MooncakeConnectorV1`、`MooncakeConnectorV2` 或 `MooncakeHybridConnector`，参见 [P/D 传输 Connector 选型](README.md#table_Connector)。
   3. **添加 MemCache 池化配置**：在数组第二位 `connectors[1]` 添加 `AscendStoreConnector`。其 `kv_role` 与当前实例保持一致，并在 `kv_connector_extra_config` 中设置 `"backend": "memcache"`。

   修改后的配置示例如下（以 `MooncakeConnectorV2` 为例）：

   - `motor_engine_prefill_config`（Prefill）：

     ```json
     "motor_engine_prefill_config": {
       "engine_type": "vllm",
       "engine_config": {
         "...": "模型、并行度等常规配置省略",
         "kv_transfer_config": {
           "kv_connector": "MultiConnector",
           "kv_role": "kv_producer",
           "kv_connector_extra_config": {
             "connectors": [
               {
                 "kv_connector": "MooncakeConnectorV2",
                 "kv_role": "kv_producer",
                 "kv_port": "30000"
               },
               {
                 "kv_connector": "AscendStoreConnector",
                 "kv_role": "kv_producer",
                 "kv_connector_extra_config": {
                   "backend": "memcache"
                 }
               }
             ]
           }
         }
       }
     }
     ```

   - `motor_engine_decode_config`（Decode）：

     ```json
     "motor_engine_decode_config": {
       "engine_type": "vllm",
       "engine_config": {
         "...": "模型、并行度等常规配置省略",
         "kv_transfer_config": {
           "kv_connector": "MultiConnector",
           "kv_role": "kv_consumer",
           "kv_connector_extra_config": {
             "connectors": [
               {
                 "kv_connector": "MooncakeConnectorV2",
                 "kv_role": "kv_consumer",
                 "kv_port": "30100"
               },
               {
                 "kv_connector": "AscendStoreConnector",
                 "kv_role": "kv_consumer",
                 "kv_connector_extra_config": {
                   "backend": "memcache"
                 }
               }
             ]
           }
         }
       }
     }
     ```

   **表 4** `kv_transfer_config` 关键字段说明

   | 字段 | 必填 | 说明 |
   | --- | --- | --- |
   | `kv_connector` | 是 | 固定为 `"MultiConnector"`，组合实时传输与池化后端两个子 Connector。 |
   | `kv_role` | 是 | Prefill 为 `"kv_producer"`，Decode 为 `"kv_consumer"`（外层与各子 Connector 保持一致）。 |
   | `connectors[0]` | 是 | P/D 实时传输 Connector（如 `MooncakeConnectorV1` / `MooncakeConnectorV2` / `MooncakeHybridConnector`），**须排在第一位**。 |
   | `connectors[0].kv_port` | 建议 | P/D 传输监听起始端口，按单 Pod NPU 卡数连续占用（`kv_port` ~ `kv_port + 卡数 - 1`）；P/D 建议预留足够间隔（如 `"30000"` 与 `"30100"`），避免同机或多服务冲突。 |
   | `connectors[1]` | 是 | `AscendStoreConnector`，负责读写共享 KV 池，**须排在第二位**，其 `backend` 须配置为 `"memcache"`。 |

   >[!NOTE] 说明
   >`engine_id`、`connectors[0]` 的 P/D 并行拓扑（`dp_size`/`tp_size`/`pp_size`）以及 `AscendStoreConnector` 的 `lookup_rpc_port` 均由 Motor 启动引擎时自动注入或覆盖，无需手动填写。

   A5 Device UB `standalone` 场景若需要 Decode 写入生成阶段的 KV，在 Decode 的 `MultiConnector` 中保留 P→D 实时传输子 Connector，并为 `AscendStoreConnector` 子项设置以下参数：

   ```json
   {
     "kv_connector": "AscendStoreConnector",
     "kv_role": "kv_consumer",
     "kv_connector_extra_config": {
       "backend": "memcache",
       "use_layerwise": false,
       "consumer_is_to_load": true,
       "consumer_is_to_put": true,
       "save_decode_cache": true
     }
   }
   ```

4. （可选）配置多服务共享 `kv_store`

   **适用场景**：集群中部署多套 Kubernetes 推理服务，希望后续服务复用已有服务的 `kv_store`。只有一套服务或各服务需独立池化时，跳过本步骤。

   在后续服务的 `user_config.json` 中，将 `kv_cache_store_config.target_job_id` 设为已有服务的 `motor_deploy_config.job_id`，即可避免重复启动 `MetaService` Pod：

   ```json
   "kv_cache_store_config": {
     "backend": "memcache",
     "target_job_id": "service-a"
   }
   ```

   - 两套服务的 `deploy_mode` 须保持一致。如果未配置 `target_job_id`、其值与自身 `job_id` 相同、目标不可用，或两套服务的 `deploy_mode` 不一致，部署器会在当前 namespace 新建 `kv_store`。
   - 完整行为说明与多服务示例参见 [多套服务共享 kv_store](README.md#step3)。

5. （可选）开启 KV Events 广播 <a id="kv-events-affinity"></a>

   **适用场景**：需要让 Coordinator 按 DRAM / SSD 池化缓存位置选择 Prefill 节点。只需基础 MemCache 池化、无需按缓存位置调度时，跳过本步骤。

   启用 PD 分离 + MemCache 共享池 L2 亲和需同时核对 **3 个文件**（完整可复制配置与部署后 3 步自检见 [PD 分离 + MemCache 共享池 L2 亲和最小配置清单](../kvcache_affinity.md#memcache-l2-checklist)）：
   - **`user_config.json`**：配置 `prefill_scheduler_type: "kv_cache_affinity"`、引擎 `kv-events-config`，以及顶层 `kv_conductor_config`（**须同时显式设置 `"store_backend": "Memcache"` 与 `pool_endpoint`**；仅省略 `store_backend` 会按默认 `Mooncake` 注册为 `mooncake-pool` 影响观测与排障，若同时漏配 `pool_endpoint` 或未注入 `KVS_MASTER_SERVICE` 则会输出 `No pool_endpoint for Mooncake, skipping pool registration` 并跳过注册导致 `cpu_blocks=0`；另须配置 `block_size`、`global_hit: true` 及 `kv_affinity.w_cpu_remote`）。
   - **`examples/deployer/startup/roles/kv_store_backends/memcache/memcache_meta_service.py`**：取消 4 行 `kv_events_*` 注释，确保 `kv_events_model_name` 严格等于引擎 `served_model_name`（不要填权重目录路径 `model`）。
   - **`examples/deployer/startup/roles/kv_store_backends/memcache/mmc-local-standalone.conf`**（`inprocess` 模式对应 `mmc-local-inprocess.conf`）：确认提供 DRAM 池的进程在启动脚本处理后实际生效的 `ock.mmc.local_service.dram.size` 大于 `0GB`，且 `protocol` 与当前硬件平台匹配。

   启用前请确认 `memcache_hybrid` 版本不低于 v1.2.0。MemCache 侧事件广播操作步骤如下：

   **步骤一：开启 MetaService 广播**

      取消 `examples/deployer/startup/roles/kv_store_backends/memcache/memcache_meta_service.py` 中「KV events broadcast」配置块的 4 行注释并填写参数：
      - `kv_events_model_name`：填写模型服务名（严格等于引擎 `served_model_name` / P/D/U 注册的 `model_name`，不要填权重目录路径 `model`）。
      - `kv_events_block_size`：与 `kv_conductor_config.block_size` 保持一致。

   **步骤二：配置订阅地址与后端标识**

      在 `user_config.json` 顶层 `kv_conductor_config` 中显式设置 `"store_backend": "Memcache"`，并在 `pool_endpoint` 中填写广播地址，如 `"tcp://*:5557"`（`*` 会自动替换为 `KVS_MASTER_SERVICE` 域名，端口须与 `kv_events_endpoint` 及 K8s Service `kv-events` 端口一致，默认 `5557`）。

   **步骤三：配置生效**

      首次部署时，按后续步骤继续部署即可。若在已有服务上开启，先运行 `python3 deploy.py --config_dir <配置目录> --update_config`，将修改后的 `memcache_meta_service.py` 同步到 `motor-config` ConfigMap，再重启 `kv_store` Pod。

   >[!NOTE] 说明
   >`ock.mmc.local_service.backend_id` 会在部署时由启动脚本自动替换为本节点 Pod IP，无需手工配置。部署后可按[部署后 3 步快速自检与日志解读](../kvcache_affinity.md#pool-affinity-self-check)快速核验注册、入池容量与索引指标。

6. （可选）开启 SSD 三级缓存

   **适用场景**：DRAM 池化容量不足以保留所需前缀，且节点有可供 UBSIO 使用的独占块设备。只需 DRAM 池化或不具备块设备时，跳过本步骤。

   A5 Device UB `standalone` 共享池使用纯 DRAM，不执行本步骤。

   开启前还需确认 `deploy_mode` 设为 `multi_deployment`（`InferServiceSet` 会丢弃 `volumeDevices`）；节点可用内存须大于 `ubsio.mem.size_in_gb × device_count` 与 vLLM 占用之和。

   **步骤一：准备块设备与 StorageClass**

      参照 [DRAM + SSD 多级池化 Kubernetes 配置示例](https://gitcode.com/Ascend/memcache/wiki/DRAM%20+%20SSD%20多级池化%20Kubernetes%20配置示例.md) 完成集群侧准备：
      - 安装 `local-static-provisioner.yaml`（创建 `reclaimPolicy: Delete` 的 StorageClass `memcache-ubsio-local`）。
      - 为节点打标 `memcache.io/ubsio-node`，并在 `/mnt/local-pv/memcache-ubsio` 下建立指向未分区、未格式化的独占裸盘（或 `losetup` 镜像）的符号链接，使 provisioner 自动创建 `volumeMode: Block` 的 local PV。

      >[!NOTE] 说明
      >若手工创建且回收策略为 `Retain` 的静态 PV，删 Pod 后 PV 会停留在 `Released`，重建前需手动清除 `claimRef` 使其恢复 `Available`。

   **步骤二：修改引擎模板添加块设备挂载**

      `examples/deployer` 暂不自动生成 `volumeDevices`，且每次运行 `deploy.py` 都会重新生成输出 YAML。请在输入模板 `examples/deployer/yaml_template/engine_template.yaml` 中，按如下层级添加 `volumeDevices`（引擎容器级）和 `volumes`（Pod 级）。`storageClassName` 应与本节第 1 步创建的 StorageClass 同名；`storage` 不应大于 PV 实际容量，以免 PVC 一直处于 Pending 状态：

      ```yaml
      spec:
        template:
          spec:
            containers:
              - name: mindie-server
                volumeDevices:
                  - name: ubsio0
                    devicePath: /dev/memcache-ubsio0   # 容器内路径，与 ubsio.disk.path 一致
            volumes:
              - name: ubsio0
                ephemeral:
                  volumeClaimTemplate:
                    spec:
                      accessModes:
                        - ReadWriteOnce
                      storageClassName: memcache-ubsio-local
                      volumeMode: Block
                      resources:
                        requests:
                          storage: <DISK_SIZE>
      ```

   **步骤三：在 `.conf` 中开启 UBSIO**

      在基础配置之上，仅对管理 DRAM（`dram.size > 0`）的进程开启 SSD，`ubsio.disk.path` 填写容器内路径（多盘以冒号拼接，如 `/dev/memcache-ubsio0:/dev/memcache-ubsio1`）：

      - **Atlas 800I A2推理服务器（`inprocess`）**：在 `mmc-local-inprocess.conf` 中补充：

        ```ini
        ock.mmc.local_service.storage.enabled = true
        ubsio.disk.path = /dev/memcache-ubsio0
        ubsio.mem.size_in_gb = <UBSIO内存GB>
        ubsio.wcache.evict_water_level = 0
        ubsio.wcache.disk_evict_water_level = 90
        ubsio.standalone.device_count = <endpoints × local_world_size，取值 0～16>
        ```

      - **Atlas 800I A3超节点服务器（`standalone`）**：`mmc-local-inprocess.conf` 保持 `dram.size = 0GB`、`storage.enabled = false`、`ubsio.disk.path =`；在 `mmc-local-standalone.conf` 中补充：

        ```ini
        ock.mmc.local_service.dram.size = 2GB          # 并发写入高时按需调大，避免连续空间不足
        ock.mmc.local_service.storage.enabled = true
        ubsio.disk.path = /dev/memcache-ubsio0
        ubsio.mem.size_in_gb = 8
        ubsio.wcache.evict_water_level = 0
        ubsio.wcache.disk_evict_water_level = 90
        ubsio.standalone.device_count = 1
        ubsio.standalone.force_new_disk = false        # 仅首次清盘初始化设为 true，成功后改回 false
        ```

7. 部署服务

   完成必选配置和所需的可选配置后，在 `examples/deployer` 目录下执行：

   ```bash
   python3 deploy.py --config_dir <配置目录>
   ```

   >[!NOTE] 说明
   >长序列请求占用共享内存较大。若 Decode 实例出现 `shm_crash`，请在 `user_config.json` 的 `motor_deploy_config` 中将 `dshm_size` 调大至超过默认的 `256Gi`（例如 `"512Gi"`），然后重新部署。

### 验证特性

1. **基础池化与 LocalService**
   - 启动日志中无 `"backend"` 加载错误或 `"memcache"` 初始化失败日志。
   - `inprocess` 模式：vLLM 日志中可见 DRAM 池分配信息。
   - `standalone` 模式：在引擎 Pod 内执行 `ps -eo pid,ppid,etime,args`，确认每个提供池段的 Pod 存在一个父进程为 NodeManager 的独立 `LocalService`，且 NodeManager 日志中出现 `Starting standalone LocalService`（Atlas 800I A3超节点服务器每个引擎 Pod 各一个，并依次出现一次 `Start boostio success` 和 `bm register succeed`；Ascend 950PR系列产品同机 1P1D 两 Pod 合计一个独立进程、跨机 1P1D 每台机器各一个，可通过 MetaService 的 `/query_segment` 核对已注册池段数量与容量，仅重启 vLLM 引擎后已有池段与 KV 保持可用）。
   - A5 Device UB `standalone`：在目标镜像上用至少两张 NPU 写入可识别的 KV，记录对象标识、rank、大小和内容摘要；仅重启引擎后核对提供者 PID、rank 和读回摘要。验证 D 写入时启用上述 Connector 开关并生成完整新块，检查 P/D 的 `ClientBatchPut` 成功记录及相同 key 的读回摘要。
2. **KV Events（如已开启）**
   - 默认 `info` 日志级别下，在 `kv-conductor` 日志中搜索 `"ZMQ subscriber starting"` 确认订阅器已启动；如需确认收到并解析了 MemCache 事件批次，可将 `kv-conductor` 日志级别调至 `debug`（如配置 `RUST_LOG=info,kv_conductor=debug`）后搜索 `"kv_event parsed backend=memcache"`。
   - 如需验证调度命中，参见 [池化亲和验收](../kvcache_affinity.md#pool-affinity-validation) 检查 `/workers` 注册状态及查询返回的 `cpu_blocks` / `disk_blocks`。
3. **SSD 三级缓存（如已启用）**
   - 日志校验：搜索 `storage.enabled` 与 `InitUbsIo`，确认输出 `storage.enabled=true`、`InitUbsIo success`，且无 IO error、`No free standalone disk slot` 或 `Invalid value for ubsio.standalone.device_count`。
   - 读写扇区校验：
     1. 在引擎容器内执行 `ls -l /dev/memcache-ubsio0` 获取主次设备号 `MAJ:MIN`，查看 `/sys/dev/block/MAJ:MIN/stat`（第 3 列读扇区、第 7 列写扇区，每扇区 512B）。
     2. 缓存策略为 `WRITE_BACK`：发送 ≥128 token 的新前缀会触发写扇区增长（DRAM 未淘汰前复读，读写扇区增量均为 0）；待前缀总量超过 `dram.size` 发生淘汰后再复读首个前缀，观察到**读扇区增长且写扇区增量为 0**，即说明回读命中 SSD。

## 常见问题

### 启用 KV events 后，kv-conductor 日志中未出现订阅成功信息

**问题描述**

按照步骤开启 KV events 广播后，kv-conductor 日志中未出现 `"subscribe kv_events success"` 或类似关键字。

**原因分析**

`kv_conductor_config.pool_endpoint` 漏配或未注入 `KVS_MASTER_SERVICE`（同时省略 `store_backend` 时会按默认 `Mooncake` 打印 `No pool_endpoint for Mooncake, skipping pool registration` 并跳过注册；仅省略 `store_backend` 则会误注册为 `mooncake-pool`）、`pool_endpoint` 与 `memcache_meta_service.py` 中的 `kv_events_endpoint` 端口不一致，或 `kv_events_model_name` / `kv_events_block_size` 与 `kv_conductor_config` 中注册的值不匹配。

**解决步骤**

1. 确认 `user_config.json` 顶层 `kv_conductor_config` 已显式填写 `"store_backend": "Memcache"`，且 `pool_endpoint` 中的端口与脚本中 `kv_events_endpoint` 一致。
2. 确认 `kv_events_model_name` 填写的是引擎 `served_model_name`（与 P/D/U 注册的 `model_name` 一致，不要填 `model` / `model_path` 权重目录），`kv_events_block_size` 与 `kv_conductor_config.block_size` 一致。
3. 执行 `--update_config` 同步 ConfigMap 并重启 `kv_store` 使配置生效。

### 使用 MultiConnector 时，KV events 无法订阅

**问题描述**

`kv_transfer_config.kv_connector` 使用 `MultiConnector` 时，引擎 offload 事件无法到达 kv-conductor，两阶段匹配永远缺少引擎侧。

**原因分析**

vLLM 上游 `MultiConnector` 仍未实现 `get_kv_connector_kv_cache_events()`。旧版 vLLM-Ascend（配套 vLLM 0.20.2～0.26.0）的 `AscendMultiConnector` 也缺少子 connector 事件代理，worker 侧 `AscendStoreConnector` 收集的 KV 事件会被静默丢弃。vLLM-Ascend **0.30.0 及以后**已内置该方法，官方配套镜像不会再出现此问题。

**解决步骤**

1. 确认镜像中的 vLLM-Ascend 版本。**0.30.0 / 0.32.0 无需打 MultiConnector 转发补丁**，请改查 MetaService 广播、`pool_endpoint` 和 `kv_events_model_name`（若在 `vllm_ascend 0.30.0` 上运行 DeepSeek-V4 出现 `zmq_pool > 0` 但 `tier="cpu" = 0`，参见下一节排查）。
2. 仅当引擎为 vLLM 0.20.2～0.26.0 时，应用 `examples/deployer/patch/vllm_ascend_multi_connector_kv_events.patch`，再重启服务。

<a id="vllm-ascend-030-deepseek-v4-cpu-zero"></a>

### vllm_ascend 0.30.0 + DeepSeek-V4 下 zmq_pool 事件递增但 tier="cpu" 为 0

**问题描述**

在 `vllm_ascend 0.30.0` 镜像上部署 DeepSeek-V4（如引擎配置 `block-size: 32` 或 `PCP > 1`）并开启 MemCache 共享池亲和调度时，KV Conductor `/metrics` 中的 `kv_conductor_events_total{source="zmq_pool",status="applied"}` 持续递增，但 `kv_conductor_index_blocks{tier="cpu"}` 与查询返回的 `cpu_blocks` / `cpu_global_hit` 始终为 `0`。

**原因分析**

KV Conductor 建立 CPU 索引需要“引擎 offload 事件 + MemCache 池确认事件”两阶段匹配。由于 PR `!1529` 在 `examples/deployer/patch/patch_apply_ascend_store_connector.py` 中跳过了 `vLLM 0.30.0` 正式版的 AscendStore 运行时补丁（脚本按 `vllm` 包版本号匹配 `TARGET_VLLM_VERSIONS`，原补丁按 `v0.30.0rc2` 源码上下文编写，无法直接应用于正式 `0.30.0` 镜像），`vLLM / vLLM-Ascend 0.30.0` 缺少针对 DeepSeek-V4 混合 KV 压缩粒度（`block-size: 32` 对齐 C4 主组 `128`）与 `PCP > 1` 场景的 AscendStore CPU offload 事件补丁，导致引擎侧 offload 事件缺失或粒度不匹配、两阶段匹配无法合拢。

**解决步骤**

1. **推荐方案**：升级至 **`vLLM / vLLM-Ascend 0.32.0` 及以上**配套镜像。`0.32.0` 已提供适配后的独立补丁集（`examples/deployer/patch/0.32.0/`）并在部署时按版本号自动应用；更高版本镜像依赖上游原生实现（不套用 `0.32.0/` 补丁）。
2. **临时适配方案**：若必须停留在 `vllm_ascend 0.30.0`，请参考 `examples/deployer/patch/0.32.0/` 下的 3 个 AscendStore 补丁（`vllm_ascend_store_metadata_infer_ratio.patch`、`vllm_ascend_store_connector_kv_events.patch`、`vllm_ascend_store_cpu_event_grain.patch`），对照镜像内 `vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/` 源码适配并合入后重启引擎，再通过 `/metrics` 确认 `kv_conductor_index_blocks{tier="cpu"} > 0`。

### 把宿主机盘路径写进 ubsio.disk.path 后 SSD 不生效

**问题描述**

conf 中填写了 `/dev/nvme0n1` 或 `/dev/loop0`，容器内 LocalService 找不到设备，或者请求期间块设备写扇区不增加。

**原因分析**

`ubsio.disk.path` 是容器内路径。宿主机设备必须通过 `volumeDevices` 映射为 `/dev/memcache-ubsio0`。另外，本进程 `dram.size = 0GB` 时不会打开 SSD。Atlas 800I A3超节点服务器 standalone 下这是 worker 客户端的预期状态，SSD 是否打开要看 LocalService 加载的 standalone 文件。Atlas 800I A2推理服务器若仍使用模板中的 `device_sdma`，协议与硬件不匹配。

**解决步骤**

1. 引擎卷使用 `ephemeral.volumeClaimTemplate`，`volumeMode: Block`。`storageClassName` 与步骤 1 创建的 StorageClass 同名，memcache 示例是 `memcache-ubsio-local`。删 Pod 时 PVC 一起删除，旧 PV 先进入 Released；provisioner 按 StorageClass 的 `reclaimPolicy: Delete` 删除旧 PV 并重新发现为 Available。手工 `Retain` 的静态 PV 会停在 Released。`volumeDevices.devicePath` 与 standalone 文件中的 `ubsio.disk.path` 都设为 `/dev/memcache-ubsio0`。
2. Atlas 800I A2推理服务器的 `ock.mmc.local_service.protocol` 设为 `device_rdma`，并由 `dram.size > 0` 的进程打开 SSD。Atlas 800I A3超节点服务器只在 `mmc-local-standalone.conf` 中把 `dram.size` 设为大于 0、`storage.enabled` 设为 `true`。
3. `deploy_mode` 使用 `multi_deployment`，避免 InferServiceSet 丢掉 `volumeDevices`。
4. 块设备准备方式见 [DRAM + SSD 多级池化 Kubernetes 配置示例](https://gitcode.com/Ascend/memcache/wiki/DRAM%20+%20SSD%20多级池化%20Kubernetes%20配置示例.md)。

### 开启 MemCache 池化后，长序列请求导致 Decode 崩溃并报 shm_crash 错误

**问题描述**

开启 MemCache 池化后，短请求可正常推理；长序列请求会把 Decode 实例打挂，日志出现 `shm_crash`。

**原因分析**

引擎 Pod 的 `/dev/shm` 默认是 `256Gi`（Docker 部署默认 `--shm-size=256g`）。若 MemCache 池化的长序列负载超过该容量，Decode 侧仍会因 shm 不足崩溃。

**解决步骤**

1. 在 `user_config.json` 的 `motor_deploy_config` 中把 `dshm_size` 调到大于 `256Gi`（例如 `"512Gi"`）。
2. 重新部署使 `dshm` emptyDir `sizeLimit`（Docker 部署时为 `--shm-size`）生效。
