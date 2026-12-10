# MemCache 后端特性

## 特性介绍

MemCache为MindIE Motor默认池化后端，基于 [memcache_hybrid](https://gitcode.com/Ascend/memcache) 提供高效KV池化能力，已预装在MindIE Motor镜像中，无需额外安装。通过池化机制实现KV Cache跨请求复用，提升缓存命中率，降低推理TTFT，减少重复计算，提升推理吞吐。跨超节点场景（基于1825网卡进行参数面数据传输）、跨超节点场景（基于UB_RTP协议进行参数面数据传输）和跨超节点场景（基于 UBoE 协议进行参数面数据传输）的参数面池化部署，见 [Ascend 950PR&950DT系列产品跨超节点场景memcache池化后端服务部署指导](memcache_950.md)。

### 工作原理

MemCache 通过 LocalService 提供 DRAM 池段，支持同进程（inprocess）和独立进程（standalone）两种部署模式。多个推理引擎可共享同一池。A5 standalone 在每个计算节点运行一个提供池段的 LocalService。同节点的所有引擎 Pod 均可通过客户端访问共享池。通过 MetaService 广播 KV 块元数据事件（STORED / REMOVED / CLEARED），Motor 的 kv-conductor 基于 `backend_id` 计算 KV 亲和度，实现缓存感知 prefill 调度，将请求优先路由到已缓存前缀的节点。
此外，MemCache 支持通过 UBSIO 引擎接入本地 NVMe SSD 作为第三级缓存（HBM → DRAM → SSD），将冷 KV Cache 自动下沉到 SSD，仅保留热数据在内存中。

### 核心功能

- LocalService 部署模式：支持inprocess（同进程，vLLM 内集成）和standalone（独立进程，NodeManager 自动拉起）两种模式，可根据硬件场景和隔离需求灵活选择。
- KV events 广播（缓存感知调度）：MetaService 在 KV 块元数据写入/删除后通过 ZMQ PUB 广播事件，kv-conductor 订阅后计算 KV 亲和度，实现基于缓存的请求路由，提升 prefill 效率。
- UBSIO/SSD 三级缓存：支持通过 UBSIO 引擎接入本地 NVMe SSD 作为第三级缓存，实现 HBM → DRAM → SSD 三级缓存架构，扩展缓存容量。Kubernetes 块设备准备见 [DRAM + SSD 多级池化 Kubernetes 配置示例](https://gitcode.com/Ascend/memcache/wiki/DRAM%20+%20SSD%20多级池化%20Kubernetes%20配置示例.md)。生产环境仍需独占块设备，暂不直接按默认模板上线。
- 多服务 kv_store 共享：支持跨推理服务复用 kv_store，通过target_job_id配置指向目标服务的 kv_store，减少重复缓存开销。

### 约束与限制

| 约束维度 | 要求 |
|----------|------|
| 硬件 | 支持 Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器，以及 Atlas 850风冷超节点、Atlas 850E风冷超节点等 Ascend 950PR&950DT系列产品。 |
| 部署场景 | 仅支持 PD 分离部署场景。 |
| 引擎 | 仅支持 vLLM 推理引擎。 |
| 部署模式 | Atlas 800I A2推理服务器使用 `inprocess`。Atlas 800I A3超节点服务器支持 `inprocess` 和 `standalone`，启用独立 LocalService 时须显式设置为 `standalone`。Ascend 950PR&950DT系列产品典配使用 `inprocess`。在该系列的 Device UB 环境中，独立的 Kubernetes vLLM 引擎 Pod 可显式选择 `standalone` 部署 DRAM 池。 |
| 特性互斥 | <ul><li>请勿将 `"backend"` 配置为 `"ucm"`，UCM 不通过 `AscendStoreConnector` 的 backend 机制接入。</li><li>`AscendStoreConnector` 与 `kv_cache_store_config` 必须配置一致，且均为 `"memcache"`。</li><li>`MooncakeConnectorV1` / `MooncakeHybridConnector` 等属于 P/D 实时传输层，与 MemCache 池化后端不是同一层配置，切勿混淆。</li></ul> |
| 软件依赖 | 基础能力开箱即用，无需额外安装（memcache_hybrid 已预装）。开启 KV events 时，memcache_hybrid 版本需包含 KvEvent 功能（**MemCache Hybrid v1.2.0 及以后版本**，对应 memcache PR #334）。 |
| 其他限制 | <ul><li>SSD 需要独占块设备。已经带文件系统的整盘不要分区、不要格式化。</li><li>`ubsio.disk.path` 填写容器内路径 `/dev/memcache-ubsio0`，不要填写宿主机 `/dev/nvme*` 或 `/dev/loop*`。</li><li>`ubsio.standalone.device_count` 的合法范围是 0～16，等于本节点上 `dram.size` 大于 0 的 LocalService 进程数。standalone 填 `1`。它不等于 vLLM worker 数，填 32 会在启动时被 UBSIO 拒绝。</li><li>入池粒度是 128 token。短于 128 token 的 prompt 不会 put，也不会在 SSD 上留下对应写入。</li><li>新 put 必须先在 DRAM 分配连续 blob。SSD 盘剩余空间很大时，DRAM 碎片仍会使这次 put 返回 -1。</li><li>`MooncakeConnectorV1` 的 P2P 失败不能当成 SSD 失败，二者不是同一层。</li></ul> |

## 特性使用

### 环境准备

已安装并部署MindIE Motor环境，MemCache已预装在MindIE Motor镜像中。

### 使用样例

以下步骤展示如何配置和使用MemCache后端。

>[!NOTE] 说明
>混合attention模型的 `connectors[0]` 需使用 `MooncakeHybridConnector`，详情请参见[P/D传输Connector选型](README.md#table_Connector)。

**操作步骤**

1. 配置 backend 为 memcache。

    在 `AscendStoreConnector` 中配置 `"backend": "memcache"`：

    ```json
    "backend": "memcache"
    ```

2. 配置 kv_cache_store_config。
   kv_cache_store_config 中配置 "backend": "memcache"，可选配置 LocalService 部署模式及跨服务复用 kv_store。

    NodeManager 使用部署环境中的 `MMC_LOCAL_CONFIG_PATH` 定位客户端配置。未设置时，使用 `/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf`。启用 `standalone` 后，独立 LocalService 子进程使用同目录的 `mmc-local-standalone.conf`。该路径同时适用于 Atlas 800I A3超节点服务器和采用 Device UB 的 Ascend 950PR&950DT系列产品。

    升级时，如果原来通过 `user_config.json` 的 `local_config_path` 指向自定义位置，请改为在启动 NodeManager 时传入 `MMC_LOCAL_CONFIG_PATH`。标准部署脚本会在同步配置文件后将该变量设为 `$CONFIG_PATH/mmc-local-inprocess.conf`。

    ```json
    "kv_cache_store_config": {
      "backend": "memcache",
      "local_service_mode": "standalone",
      "target_job_id": "service-a"
    }
    ```

    **表 1** 配置参数说明

    | 配置项 | 类型 | 取值范围 | 必填/选填 | 默认值 | 说明 |
    |--------|------|----------|-----------|--------|------|
    | backend | 字符串 | "memcache" | 必填 | — | 指定后端类型为 memcache |
    | local_service_mode | 字符串 | "inprocess" / "standalone" | 选填 | — | Atlas 800I A2推理服务器使用 `inprocess`。Atlas 800I A3超节点服务器支持两种模式，仓内典配显式设置为 `standalone`。Ascend 950PR&950DT系列产品典配使用 `inprocess`，在 Device UB 环境的独立 vLLM 引擎 Pod 中启用独立 DRAM 池时须显式设置为 `standalone`。 |
    | target_job_id| 字符串 | 目标服务的 `motor_deploy_config.job_id` | 选填 | — | 复用其他推理服务的 kv_store。未配置、与自身 `job_id` 相同、或目标 kv_store 不可用时，在本 namespace 新建 kv_store。详见 [KV 池化 README — 多套服务共享 kv_store](README.md#step3) |

    >[!NOTE] 说明
    >DRAM、协议和 SSD 参数写在两份模板里，位于 `examples/deployer/startup/roles/kv_store_backends/memcache/`。部署时 `common.sh` 把它们同步到 `$CONFIG_PATH/`，引擎容器内对应 `/usr/local/Ascend/Motor/conf/`。
    >- `mmc-local-inprocess.conf`：standalone 模式下 P 和 D 的 vLLM worker 都读取这份客户端配置，保持 `dram.size = 0GB`、`storage.enabled = false`、`ubsio.disk.path` 为空。
    >- `mmc-local-standalone.conf`：独立 LocalService 使用这份配置分配 DRAM。Atlas 800I A3超节点服务器启用 SSD 时，也在此文件中配置。A5 Device UB standalone 使用纯 DRAM 池。
    >`deploy.py --update_config` 的白名单不包含 `kv_cache_store_config`。修改 `local_service_mode` 或部署环境中的 `MMC_LOCAL_CONFIG_PATH` 后，需要重新部署引擎 Pod，只刷 ConfigMap 不会改到已经运行的进程。

3. 按机型配置 LocalService 通信协议。

    以下为 MemCache 推荐配置。部署前，在 `examples/deployer/startup/roles/kv_store_backends/memcache/` 目录下，按下表同时修改两份 conf 文件中的 `ock.mmc.local_service.protocol`：

    | 机型 | 组网场景            | conf 文件 | 协议值 |
    | --- |-----------------| --- | --- |
    | Atlas 800I A2推理服务器 | RoCE            | `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` | `device_rdma` |
    | Atlas 800I A3超节点服务器 | HCCS            | `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` | `device_sdma` |
    | Ascend 950PR&950DT系列产品（A5） | Device UB       | `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` | `device_urma` |
    | Ascend 950PR&950DT系列产品（A5） | 1825 网卡 / Host RoCE | `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` | `device_rdma` |
    | Ascend 950PR&950DT系列产品（A5） | UB_RTP          | `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` | `device_ub_rtp` |
    | Ascend 950PR&950DT系列产品（A5） | UBoE            | `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` | `device_uboe` |

    例如，Atlas 800I A2推理服务器的配置为：

    ```text
    ock.mmc.local_service.protocol = device_rdma
    ```

    在 A5 上选择 `local_service_mode = standalone` 后，`common.sh` 将两份模板复制到容器中，并将运行文件的协议和部署模式统一写为以下值。模板里这两个字段即使缺失或重复，生成的每份文件也各保留一条。worker 读取 `local_config_path` 指向的文件，独立 LocalService 读取同目录的 `mmc-local-standalone.conf`。

    ```ini
    ock.mmc.local_service.protocol = device_urma
    ock.mmc.local_service.deployment_mode = standalone
    ```

    手工部署并绕过 `common.sh` 时，NodeManager 直接校验两份 conf。两份协议须一致。使用 `host_shm:device_urma` 时，两份均须填写 `deployment_mode=standalone`。历史 `device_urma` 配置可省略该字段。

    worker 的 `dram.size` 必须为零，provider 必须为正值。标准部署使用随仓模板时 provider 默认是 `2GB`。可移除 `## A5 standalone provider DRAM default` 标记以固定容量配置。两份文件须指向同一组 MetaService 和 ConfigStore 地址。

    A2 RoCE 使用 `device_rdma`，A3 HCCS 使用 `device_sdma`。A5 使用 `inprocess` 时按实际组网填写，Device UB 使用 `device_urma`。

4. （可选）配置 LocalService 部署模式。

    根据硬件和隔离需求，选择 `inprocess` 或 `standalone` 模式：

    - `inprocess`：vLLM 进程内分配 DRAM，部署简单，资源占用少。
    - `standalone`：NodeManager 拉起并监控独立的 LocalService 进程，缓存池的生命周期与 vLLM 引擎进程分开。

    仓内 Atlas 800I A3超节点服务器典配使用 `standalone`。在该机型上可通过 `user_config.json` 的 `kv_cache_store_config.local_service_mode` 选择部署模式。两种模式的差异和部署示例详见 [MemCache+vLLM+A3独立部署案例](https://gitcode.com/Ascend/memcache/wiki/MemCache+vLLM+A3独立部署案例.md)。

    **A5 Device UB 独立 DRAM 池。** 每个 Kubernetes 引擎 Pod 运行一个 NodeManager。P/D 使用 vLLM 和 `AscendStoreConnector`，在 `kv_cache_store_config` 中设置 `mode=combined`、`backend=memcache`、`local_service_mode=standalone`。沿用 Device UB 典配的 `ASCEND_LOCAL_COMM_RES={"version":"1.3"}`。跨超节点 UBoE、UB_RTP 和 1825 RoCE 配置继续使用原有模式。

    以 1P1D、两端各 TP4 为例，同机和跨机使用相同的配置。该拓扑用于共享池读写，保持 `motor_controller_config.fault_tolerance_config.enable_kv_migration` 关闭。

    ```json
    {
      "kv_cache_store_config": {
        "backend": "memcache",
        "mode": "combined",
        "local_service_mode": "standalone"
      }
    }
    ```

    两端的 `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf` 均使用 `ock.mmc.local_service.protocol = device_urma`、`ock.mmc.local_service.deployment_mode = standalone`、池化 HBM 为零、SSD 关闭。两个节点都要能访问同一组 MetaService 和 ConfigStore 数据网络地址。若修改监听端口，要同时核对两份 conf 中的 URL。worker 池化 DRAM 为 `0GB`。standalone 文件中的正 DRAM 容量是每个提供池段的 Pod 的总预算，例如 `2GB`。同机 1P1D 共提供一个 2 GiB 池段，P、D 的 TP rank 均可访问。跨机 1P1D 的两个节点各提供一个 2 GiB 池段。

    要让 D 写入生成阶段的 KV，在 `motor_engine_decode_config.engine_config.kv_transfer_config` 的 `MultiConnector` 中，按下面的配置设置 `AscendStoreConnector` 子项。保留负责 P→D 实时传输的连接器以及现有端口设置。

    ```json
    {
      "kv_connector": "AscendStoreConnector",
      "kv_role": "kv_consumer",
      "kv_connector_extra_config": {
        "backend": "memcache",
        "lookup_rpc_port": "1",
        "use_layerwise": false,
        "consumer_is_to_load": true,
        "consumer_is_to_put": true,
        "save_decode_cache": true
      }
    }
    ```

    A5 standalone 采用乐观冷启动。NodeManager 先向 Controller 注册。收到 `/node-manager/start` 后，两端先校验配置，再启动 vLLM。同机 P、D 把宿主机目录 `/run/mindie-motor/memcache` 读写挂载到容器的同一路径。同节点、同一池新建或重建 LocalService 时，优先选已在节点上登记的 P。多个 P 中只启动一个；没有 P 时由一个 D 提供池段。P 的 NodeManager 在配置就绪后登记，因此 D 先收到引擎启动命令也会让给已登记的 P。若 D 已经提供池段后 P 才加入，则 D 继续服务以保留已有 KV。等 D 的 LocalService 退出或故障重建时，优先由仍在的 P 创建新池段。两个节点各自使用本地目录。自定义部署须确保目录对 NodeManager 可写，所有同节点引擎 Pod 可见同一目录。从旧版本升级时，先停止旧 provider，再用新部署模板重建同节点的引擎 Pod。旧进程没有持有节点锁。接管会创建新的池段。模型加载可以与建池重叠。测试首次写入前，通过 MetaService 的 `/query_segment` 确认预期数量的池段已经注册，并核对每个池段的容量。

    在目标 A5 镜像验收时，用至少两张 NPU 写入可识别的 KV 并记录对象标识、所属 rank、大小和内容摘要。只重启引擎，再次核对提供者 PID、rank 和同一对象的读回摘要。软件回归覆盖配置和进程生命周期，跨 NPU 读写需在现场验证。

5. （可选）开启 KV events 广播。<a id="kv-events-affinity"></a>

    启用缓存感知 prefill 调度：
    Motor 侧配置及验收见 [池化亲和配置](../kvcache_affinity.md#pool-affinity)。

    1. 开启 MetaService 广播。
      解除examples/deployer/startup/roles/kv_store_backends/memcache/memcache_meta_service.py 中「KV events 广播」配置块的注释，并按需填写 kv_events_model_name / kv_events_block_size。`kv_events_model_name` 填模型名（与 P/U 实例 `model_name` / 引擎 `served_model_name` 一致），不要填权重目录路径；`kv_events_block_size` 与 `kv_conductor_config.block_size` 一致，否则事件无法命中索引。
    2. 重启 kv_store。
    3. 配置订阅地址。
      在 kv_conductor_config.pool_endpoint 中配置 MetaService 的 kv_events 广播地址，如 "tcp://mindie-motor-kvs-master:5557"（端口须与脚本中 kv_events_endpoint 一致）。也可写作 "tcp://*:5557"，* 会自动替换为 K8s 注入的 KVS_MASTER_SERVICE 域名。Coordinator 启动注册时会把该地址告知 kv-conductor 并订阅。K8s Service mindie-motor-kvs-master 已默认暴露 kv-events: 5557 端口。
    4. backend_id 自动注入。
      每个引擎节点 LocalService 的 ock.mmc.local_service.backend_id 由 deployer 在部署时自动替换为本节点 Pod IP，无需用户配置。kv-conductor 据此区分 KV 块所属节点。

        >[!NOTE] 说明
        >开启 KV events 时，memcache_hybrid 需为包含 KvEvent 功能的版本（**MemCache Hybrid v1.2.0 及以后版本**，对应 memcache PR #334），否则 MetaConfig 不识别 `kv_events_*` 字段。

6. （可选）启用 SSD 三级缓存。

    块设备准备以 [DRAM + SSD 多级池化 Kubernetes 配置示例](https://gitcode.com/Ascend/memcache/wiki/DRAM%20+%20SSD%20多级池化%20Kubernetes%20配置示例.md) 为准。下面是按该示例，用 `examples/deployer/deploy.py` 启用 MemCache SSD 的步骤。`kv_cache_store_config.backend` 为 `memcache`。Atlas 800I A2推理服务器与 Ascend 950PR&950DT系列产品使用 `inprocess`，以下 Atlas 800I A3超节点服务器的配置示例使用 `standalone`。

    >[!NOTE] 说明
    >- 标准 attention 的 `connectors[0]` 使用 `MooncakeConnectorV1` 或 `MooncakeConnectorV2`，`connectors[1]` 使用 `AscendStoreConnector` 且 `"backend": "memcache"`。混合 attention 的 `connectors[0]` 使用 `MooncakeHybridConnector`。选型见 [P/D传输Connector选型](README.md#table_Connector)。
    >- 协议由用户按机型及组网填写，参见前面的 LocalService 通信协议配置表。
    >- `storage.enabled` 只在 `ubsio.disk.path` 非空且本进程 `dram.size > 0` 时由该进程打开 SSD。Atlas 800I A3超节点服务器 standalone 的 worker 读 inprocess 文件，其中 `dram.size = 0GB`，因此 worker 不打开 SSD。SSD 只由独立 LocalService 按 standalone 文件打开。
    >- `ubsio.disk.path` 填容器内路径，单盘为 `/dev/memcache-ubsio0`，多盘用冒号拼接，例如 `/dev/memcache-ubsio0:/dev/memcache-ubsio1`。不要把宿主机 `/dev/nvme*` 或 `/dev/loop*` 写进 conf。
    >- `examples/deployer` 的 storage 配置是 hostPath 目录挂载，不能传入块设备。块设备用 `volumeMode: Block` 的 `ephemeral.volumeClaimTemplate`，再以 `volumeDevices` 挂到引擎容器。删 Pod 时 PVC 一起删除。PV 能否被下一只 Pod 绑定取决于回收策略，见步骤 2。`deploy_mode` 使用 `multi_deployment`。InferServiceSet 展开 Deployment 时会丢掉 `volumeDevices`。
    >- 节点内存需要大于 `ubsio.mem.size_in_gb × device_count` 再加上 vLLM 占用。只使用没有文件系统的独占盘。已经带文件系统的整盘不要分区、不要格式化。没有空闲物理盘时，按 wiki 在现有文件系统上建 loop 镜像再 `losetup`。`partition_disks.sh` 不在本仓库和 Motor 镜像中，Kubernetes 场景不要用它生成 conf 里的路径。
    >- `ubsio.standalone.force_new_disk` 只在这块盘第一次初始化时设为 `true`。`Start boostio success` 之后改回 `false` 再部署。之后重启 LocalService 会继续用已有盘上的缓存。

    1. 准备块设备，并创建同名 StorageClass。安装 memcache 示例中的 `local-static-provisioner.yaml`。这份清单创建的 StorageClass 名是 `memcache-ubsio-local`：`provisioner` 为 `kubernetes.io/no-provisioner`，`volumeBindingMode` 为 `WaitForFirstConsumer`，`reclaimPolicy` 为 `Delete`。provisioner ConfigMap 里 `storageClassMap` 的键、StorageClass 的 `metadata.name`、下面引擎卷的 `storageClassName` 必须是同一个字符串。集群里已有的 `local-storage` 不能代替这个名字。然后给节点打标签 `memcache.io/ubsio-node`，在 `/mnt/local-pv/memcache-ubsio` 下放置指向独占盘或 loop 的符号链接。provisioner 为扫描目录里名称匹配 `memcache-ubsio*` 的块设备创建 `volumeMode: Block` 的 local PV，容量取该设备的实际字节数，并把这些 PV 归到 `memcache-ubsio-local`。每个需要写 SSD 的引擎角色各用一块盘。没有空闲裸盘时，在已有文件系统上创建 loop 镜像并 `losetup`，再把 loop 设备做成扫描目录里的符号链接。
    2. Prefill 和 Decode 使用随 Pod 删除的块设备卷。`storage` 填写不大于该 PV 实际字节数的申请量。绑定条件是 PV 容量大于等于请求。按盘的标称容量向上取整后，请求会大于真实字节数，PVC 会一直 Pending。`storageClassName` 必须填写步骤 1 实际创建的类名；memcache 示例是 `memcache-ubsio-local`。现场若改了类名，YAML 里这一处要改成同一个名字，否则 ephemeral PVC 会因找不到该类停在 Pending，引擎 Pod 起不来。该类只绑定预先创建好的 Block PV，不会新建磁盘。删 Pod 时 PVC 一起删除，旧 PV 先进入 Released。provisioner 按 `reclaimPolicy: Delete` 删除旧 PV，再重新扫描设备；新建的 PV 在无人申请时为 Available，Pod 可以换到另一台已经准备好盘的节点。同一条 PV 不会从 Released 改回 Available。未安装该 provisioner、手工创建且保持默认 `Retain` 的静态 local PV，删 Pod 后停在 Released 并保留 `claimRef`，新 PVC 会一直 Pending。这种 PV 要在重建 Pod 前清掉 `claimRef` 并重新置为 Available。

        ```yaml
        # 容器内路径，和 ubsio.disk.path 相同
        volumeDevices:
        - name: ubsio0
          devicePath: /dev/memcache-ubsio0
        # owner 是 Pod，随 Pod 删除
        volumes:
        - name: ubsio0
          ephemeral:
            volumeClaimTemplate:
              spec:
                accessModes:
                - ReadWriteOnce
                # 与步骤 1 创建的 StorageClass 同名。memcache 示例是 memcache-ubsio-local
                storageClassName: memcache-ubsio-local
                volumeMode: Block
                resources:
                  requests:
                    # 不大于 PV 的实际字节数。标称容量向上取整会使 PVC 一直 Pending
                    storage: <DISK_SIZE>
        ```

        容器内路径仍然是 `/dev/memcache-ubsio0`。当前 deployer 不会自动生成这段 `volumeDevices`，需要在生成引擎 YAML 时补上，或在部署前改 Deployment。
    3. 按模式编辑 conf。Atlas 800I A2推理服务器、inprocess、单盘改 `mmc-local-inprocess.conf`，协议 `device_rdma`，`dram.size` 大于 0，`device_count` 等于 `endpoints × local_world_size`，且不超过 16。示例里尖括号中的值按现场替换：

        ```text
        ock.mmc.local_service.protocol = device_rdma
        ock.mmc.local_service.dram.size = <大于0的DRAM容量>
        ock.mmc.local_service.storage.enabled = true
        ubsio.disk.path = /dev/memcache-ubsio0
        ubsio.mem.size_in_gb = <UBSIO内存GB>
        ubsio.wcache.evict_water_level = 0
        ubsio.wcache.disk_evict_water_level = 90
        ubsio.standalone.device_count = <endpoints × local_world_size，且为 0～16>
        ```

        Atlas 800I A3超节点服务器 standalone 同时保留两份文件。worker 使用下面这份 `mmc-local-inprocess.conf` 客户端配置：

        ```text
        ock.mmc.local_service.protocol = device_sdma
        ock.mmc.local_service.dram.size = 0GB
        ock.mmc.local_service.storage.enabled = false
        ubsio.disk.path =
        ubsio.standalone.device_count = 1
        ```

        独立 LocalService 使用同目录的 `mmc-local-standalone.conf`。`device_count` 填 1。仓库模板里 `ubsio.wcache.evict_water_level` 为 0，按模板填写即可完成初始化。`force_new_disk` 在首次清盘初始化成功后保持 `false`：

        ```text
        ock.mmc.local_service.protocol = device_sdma
        ock.mmc.local_service.dram.size = 2GB
        ock.mmc.local_service.storage.enabled = true
        ubsio.disk.path = /dev/memcache-ubsio0
        ubsio.mem.size_in_gb = 8
        ubsio.wcache.evict_water_level = 0
        ubsio.wcache.disk_evict_water_level = 90
        ubsio.standalone.device_count = 1
        ubsio.standalone.force_new_disk = false
        ```

        `dram.size = 2GB` 是模板量级。96K 前缀、多个 worker 同时 put 时，2GB DRAM 很容易占到 90% 以上并出现连续空间不足。要减少 put 失败，按并发写入量加大这份 standalone 文件里的 `dram.size`。加大 DRAM 不会绕过“新数据先写入 DRAM”这条路径。

        `common.sh` 会把两份文件从 ConfigMap 同步到 `$CONFIG_PATH`。引擎启动后，worker 读取 `mmc-local-inprocess.conf`，standalone 子进程读取同目录的 `mmc-local-standalone.conf`。模板和字段注释在 `examples/deployer/startup/roles/kv_store_backends/memcache/`。
    4. `user_config.json` 中 `kv_cache_store_config.backend` 设为 `memcache`。Atlas 800I A3超节点服务器的 `local_service_mode` 设为 `standalone`。P/D connector 与 [P/D传输Connector选型](README.md#table_Connector) 保持一致。
    5. 执行 `examples/deployer/deploy.py` 做全量部署。部署前请参见[部署前安全预检](../../../deployment/k8s/README.md#deployment-security-precheck)并确认推理 NodePort 不与集群里已有服务冲突。修改模式、部署环境中的 `MMC_LOCAL_CONFIG_PATH` 或上述两份 conf 后，不要只执行 `--update_config`。prompt 不少于 128 token 才会按 chunk 入池。

### 验证特性

通过以下方式验证 MemCache 后端是否配置成功：

1. **检查配置加载日志**：在 Motor 启动日志中搜索 `"backend"` 相关输出，确认 backend 为 `"memcache"` 且配置项已正确加载。
2. **检查 LocalService 状态**：
   - `inprocess` 模式：vLLM 启动日志中查看 DRAM 池分配信息。
   - `standalone` 模式：在引擎 Pod 内执行 `ps -eo pid,ppid,etime,args`。每个提供池段的 Pod 有一个由 NodeManager 拉起的独立 LocalService，日志中有 `Starting standalone LocalService`。同机 1P1D 的两个 Pod 合计一个独立进程，跨机 1P1D 则每台机器各一个。
3. **验证 KV events 功能**（如已开启）：在 kv-conductor 日志中搜索 `"subscribe kv_events"` 或 `"kv_events"` 关键字，确认广播订阅成功。
4. **验证 SSD 缓存**（如已启用）：
   1. 启动日志中搜索 `storage.enabled` 和 `InitUbsIo`。预期出现 `storage.enabled=true` 与 `InitUbsIo success`，且 `ubsio.disk.path` 没有 IO error。再确认没有 `No free standalone disk slot` 和 `Invalid value for ubsio.standalone.device_count`。Pod `Ready` 只说明容器探针通过，请求到来后 worker 仍可能因为 slot 失败退出。
   2. 在引擎容器内对 `/dev/memcache-ubsio0` 执行 `ls -l`，记下主次设备号 `MAJ:MIN`。计数文件是 `/sys/dev/block/MAJ:MIN/stat`。第 3 列是读扇区，第 7 列是写扇区，每扇区 512 字节。Prefill 与 Decode 各自统计自己的块设备。
   3. 策略为 `WRITE_BACK`。不少于 128 token 的新前缀会写 SSD，同时留在 DRAM。DRAM 尚未淘汰时立刻复读，读写扇区增量都是 0。继续发送互不相同、且不少于 128 token 的前缀，直到超过 `dram.size`，再复读第一条：读扇区增加、写扇区增量为 0，说明回读来自 SSD。关闭本地 prefix cache 时，`Prefix cache hit rate` 为 0，`External prefix cache hit rate` 来自 memcache。`Mooncake transfer failed` 只说明 `connectors[0]` 的 P2P 失败。

**预期输出**：

- 日志中无 `"backend"` 配置加载错误或 `"memcache"` 初始化失败相关错误信息。
- A5 同机 1P1D 冷启动时，先核对已登记的 P 提供池段、D 作为客户端。如果部署从仅有 D 扩容而来，先确认现有池段的持有者。分别验证该 Pod 内写入和另一 Pod 跨 Pod 写入。验证 D 写入时，开启上述连接器开关，并生成完整的新块。分别核对两端的 `ClientBatchPut` 成功记录和对应 key 的读回摘要。
- KV events 开启后，kv-conductor 正常接收并处理事件，无订阅失败或连接断开日志。
- SSD 启用后，新前缀使对应 loop 或 NVMe 的写扇区增加；DRAM 淘汰后复读使读扇区增加，且这次写扇区增量为 0。

## 常见问题

### 启用 KV events 后，kv-conductor 日志中未出现订阅成功信息

**问题描述**

按照步骤开启 KV events 广播后，kv-conductor 日志中未出现 `"subscribe kv_events success"` 或类似关键字。

**原因分析**

`pool_endpoint` 配置的广播地址与 `memcache_meta_service.py` 中的 `kv_events_endpoint` 端口不一致，或 `kv_events_model_name` / `kv_events_block_size` 与 `kv_conductor_config` 中注册的值不匹配。

**解决步骤**

1. 确认 `kv_conductor_config.pool_endpoint` 中的端口与脚本中 `kv_events_endpoint` 一致。
2. 确认 `kv_events_model_name` 填写的是模型名（与 P/U 注册的 `model_name` 一致，不要填 `model_path` 权重目录），`kv_events_block_size` 与 `kv_conductor_config.block_size` 一致。
3. 重启 kv_store 使配置生效。

### 使用 MultiConnector 时，KV events 无法订阅

**问题描述**

`kv_transfer_config.kv_connector` 使用 `MultiConnector` 时，引擎 offload 事件无法到达 kv-conductor，两阶段匹配永远缺少引擎侧。

**原因分析**

vLLM 上游 `MultiConnector` 仍未实现 `get_kv_connector_kv_cache_events()`。旧版 vLLM-Ascend（配套 vLLM 0.20.2～0.26.0）的 `AscendMultiConnector` 也缺少子 connector 事件代理，worker 侧 `AscendStoreConnector` 收集的 KV 事件会被静默丢弃。vLLM-Ascend **0.30.0 及以后**已内置该方法，官方配套镜像不会再出现此问题。

**解决步骤**

1. 确认镜像中的 vLLM-Ascend 版本。**0.30.0 / 0.32.0 无需打补丁**，请改查 MetaService 广播、`pool_endpoint` 和 `kv_events_model_name`。
2. 仅当引擎为 vLLM 0.20.2～0.26.0 时，应用 `examples/deployer/patch/vllm_ascend_multi_connector_kv_events.patch`，再重启服务。

### 把宿主机盘路径写进 ubsio.disk.path 后 SSD 不生效

**问题描述**

conf 中填写了 `/dev/nvme0n1` 或 `/dev/loop0`，容器内 LocalService 找不到设备，或者请求期间块设备写扇区不增加。

**原因分析**

`ubsio.disk.path` 是容器内路径。宿主机设备必须通过 `volumeDevices` 映射为 `/dev/memcache-ubsio0`。另外，本进程 `dram.size = 0GB` 时不会打开 SSD。Atlas 800I A3超节点服务器 standalone 下这是 worker 客户端的预期状态，SSD 是否打开要看 LocalService 加载的 standalone 文件。Atlas 800I A2推理服务器 若仍使用模板中的 `device_sdma`，协议与硬件不匹配。

**解决步骤**

1. 引擎卷使用 `ephemeral.volumeClaimTemplate`，`volumeMode: Block`。`storageClassName` 与步骤 1 创建的 StorageClass 同名，memcache 示例是 `memcache-ubsio-local`。删 Pod 时 PVC 一起删除，旧 PV 先进入 Released；provisioner 按 StorageClass 的 `reclaimPolicy: Delete` 删除旧 PV 并重新发现为 Available。手工 `Retain` 的静态 PV 会停在 Released。`volumeDevices.devicePath` 与 standalone 文件中的 `ubsio.disk.path` 都设为 `/dev/memcache-ubsio0`。
2. Atlas 800I A2推理服务器的 `ock.mmc.local_service.protocol` 设为 `device_rdma`，并由 `dram.size > 0` 的进程打开 SSD。Atlas 800I A3超节点服务器只在 `mmc-local-standalone.conf` 中把 `dram.size` 设为大于 0、`storage.enabled` 设为 `true`。
3. `deploy_mode` 使用 `multi_deployment`，避免 InferServiceSet 丢掉 `volumeDevices`。
4. 块设备准备方式见 [DRAM + SSD 多级池化 Kubernetes 配置示例](https://gitcode.com/Ascend/memcache/wiki/DRAM%20+%20SSD%20多级池化%20Kubernetes%20配置示例.md)。

### 开启 MemCache 池化后，长序列请求把 Decode 实例打挂，报错 shm_crash

**问题描述**

开启 MemCache 池化后，短请求可正常推理；长序列请求会把 Decode 实例打挂，日志出现 `shm_crash`。

**原因分析**

引擎 Pod 的 `/dev/shm` 默认是 `256Gi`（Docker 部署默认 `--shm-size=256g`）。若 MemCache 池化的长序列负载超过该容量，Decode 侧仍会因 shm 不足崩溃。

**解决步骤**

1. 在 `user_config.json` 的 `motor_deploy_config` 中把 `dshm_size` 调到大于 `256Gi`（例如 `"512Gi"`）。
2. 重新部署使 `dshm` emptyDir `sizeLimit`（Docker 部署时为 `--shm-size`）生效。
