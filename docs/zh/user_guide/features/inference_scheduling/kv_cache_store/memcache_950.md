# Ascend 950PR&950DT系列产品超节点场景MemCache池化后端服务部署指导

本文按组网分成三章。节点名、IP、网口、卡号、hugepage 和 hixlep 目录都换成现场自己的值。MemCache 后端的特性说明见 [MemCache 后端特性](memcache.md)。

使用 2 MiB 静态大页时，请先确认组网支持的运行模式，再按 [MemCache 大页配置](memcache.md#a2a5-的-memcache-大页配置)手动对齐 `.conf` 和 YAML。以下示例均按单个 8 卡 Pod 计算。

- `inprocess` 模式下，若每卡一个 worker，`mmc-local-inprocess.conf` 中每个 worker 的容量为 `16GB`，则该 Pod 申请 `128Gi`。
- 支持 `standalone` 的 Device UB 场景下，`mmc-local-standalone.conf` 中的 `16GB` 是独立 LocalService 的总容量。运行该服务的 Pod 申请 `16Gi`，**不乘卡数**。worker 的 `mmc-local-inprocess.conf` 保持 `0GB`。

## 跨超节点场景（基于1825网卡进行参数面数据传输）

在 Ascend 950PR&950DT系列产品的跨超节点场景中，可通过 1825 网卡使用 Host RoCE 传输参数面数据。本节以 Ascend 950DT系列产品为例，介绍如何在 Kubernetes 上使用 InferServiceSet 部署 vLLM 推理服务并启用 MemCache 池化。

请先完成 [PD 分离部署指导](../../../deployment/k8s/pd_disaggregation_deployment.md)中的“前置准备”和“配置获取”，再按本节说明修改 `examples/` 目录下的配置文件、启动脚本和部署模板。完成配置后再启动服务。无需修改 `deploy.py` 或 `delete.sh`。下文中的相对路径均以仓库根目录为起点。

本方案不支持单机多容器部署。使用 Docker 时，请参见[单容器部署指南](../../../deployment/docker/single_container.md)。

**前置条件**

- 确认每个 Prefill 和 Decode 节点的 1825 网口均已配置 RoCE IP。跨网段通信时，确保两端的数据网络双向可达，且两端网口和中间链路的 MTU 均能满足报文大小要求。
- 确认每个节点有足够的 NPU 和 2 MiB 静态大页。以下以每个引擎 Pod 使用 8 张卡、DP=8、TP=1、每卡一个 worker 为例。
- 准备与镜像配套的模型配置。以 [DeepSeek-V4.1-Flash 的 PD 分离典配](../../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5/)为例，将该目录下的 `env.json` 和 `user_config.json` 复制到 `examples/config/`。如果已在“配置获取”中复制这两个文件，请直接编辑已有文件。
- 在 `user_config.json` 的 `motor_deploy_config` 中填写镜像名称 `image_name` 和权重挂载路径 `weight_mount_path`，并确认 `job_id` 的值。部署时使用与 `job_id` 同名的命名空间。在 Prefill 和 Decode 的 `engine_config.model` 中分别填写容器内的模型权重路径。

**确定物理 NPU 与网口的对应关系**

根据各节点的硬件拓扑，确认每张物理 NPU 对应的 1825 网口。执行 `rdma link show` 核对 RDMA 设备与网口的对应关系，再执行 `ip -br -4 addr` 查询各网口的 IPv4 地址。不同节点的映射可能不同，请逐台确认。不要根据网口编号或 DP rank 推算物理卡号。下表以某个节点的前 4 张卡为例。

| 物理 NPU ID | Host RoCE 网口 | RoCE IP |
|---|---|---|
| 0 | ens1f0 | 192.0.2.3 |
| 1 | ens1f1 | 192.0.2.4 |
| 2 | ens0f0 | 192.0.2.1 |
| 3 | ens0f1 | 192.0.2.2 |

以上表中的物理卡 0 为例，它对应的网口是 `ens1f0`，RoCE IP 是 `192.0.2.3`。HIXL 端点文件中的 `comm_id` 和 HCCL 拓扑中该卡的 RoCE 地址均应填写 `192.0.2.3`。如果需要为 MemFabric 手动指定网口，请选择 `ens1f0`。

**配置 HIXL 通信端点**

默认使用宿主机上的端点文件。请在每个节点的 `/etc/hixlep` 目录下，为本次部署使用的每张物理卡创建一个 `ub_endpoint_npu_<物理卡号>.json` 文件。文件名中的卡号为宿主机上的物理 NPU ID。

以下是物理卡 0 的端点文件 `ub_endpoint_npu_0.json`。将 `net_instance_id` 设为实际网络实例 ID，`comm_id` 填写该卡对应网口的 RoCE IP。请勿填写管理地址或 Kubernetes Service IP。

```json
{
    "version": "1.3",
    "net_instance_id": "cluster",
    "endpoint_list": [
        {
            "protocol": "roce",
            "comm_id": "192.0.2.3",
            "placement": "host"
        }
    ]
}
```

打开 `user_config.json`，分别在 `motor_engine_prefill_config` 和 `motor_engine_decode_config` 中找到 `engine_config.kv_transfer_config.kv_connector_extra_config`。将其中的 `ascend_local_comm_res_path` 设为容器内的端点目录 `/etc/hixlep`。如果该字段不存在，请添加。

使用 `MultiConnector` 时，将 `ascend_local_comm_res_path` 与 `connectors` 放在同一层级，保留 `connectors` 列表中各子连接器的原有配置。数据并行和张量并行参数位于 `engine_config` 下，本步骤无需修改。

**配置 HCCL 拓扑**

在 `user_config.json` 中通过 [motor_deploy_config.auto_gen_hccl_root_info](../../../configuration/config_reference.md) 选择拓扑来源。

| 取值 | 适用场景 | 部署行为 |
|---|---|---|
| `true` | CANN 支持自动生成，且生成的地址与本机映射一致 | 使用容器内生成的拓扑，跳过宿主机文件挂载 |
| `false` | 需要指定节点拓扑，或 CANN 不支持自动生成 | 从各宿主机挂载预先准备的 `/etc/hccl_rootinfo.json` |

上述典配已将 `auto_gen_hccl_root_info` 设为 `true`。如果 CANN 支持自动生成拓扑，且生成的 RoCE 地址与各卡的实际地址一致，请跳过以下手动配置步骤。

如果需要手动配置，请将该参数设为 `false`，并在每台宿主机上准备 `/etc/hccl_rootinfo.json`。以 2.0 格式为例，按以下步骤逐卡核对。

1. 在 `rank_list` 中按 `device_id` 找到对应的物理卡。
2. 在该卡的 `level_list` 中找到 RoCE 层，再在 `rank_addr_list` 中找到 `plane_id` 为 `roce` 的地址项。
3. 将该项的 `addr` 设为对应网口的 RoCE IP。例如，物理卡 0 填写 `192.0.2.3`。保留本机拓扑层、EID 和其他网络层的配置。

**修改 boot.sh**

打开 `examples/deployer/startup/boot.sh`，找到引擎角色对应的分支。在加载 `engine.sh` 前执行 `ulimit -l unlimited`，避免因可锁定的内存不足而导致 RoCE 交换区注册失败。保留其他角色的启动逻辑。

```bash
"encode"|"prefill"|"decode"|"union")
    ulimit -l unlimited || exit 1
    source "$SCRIPT_DIR/engine.sh"
    ;;
```

**指定 MemFabric 网口（可选）**

MemFabric 会独立选择网口。如果每张卡使用的网口均正确，请跳过本节。如果 HIXL 和 HCCL 的配置正确，且已确认显存注册失败是由 MemFabric 选错网口引起的，可在启动各 vLLM 进程前分别设置 `MF_HOST_ROCE_IFNAME`。同一 Pod 内各卡使用的网口不同时，不能为整个 Pod 指定同一个网口。

以下示例仅适用于整机 8 卡直通、每个进程使用一张卡，且 `ASCEND_RT_VISIBLE_DEVICES` 的值就是该卡物理 ID 的场景。如果一个进程使用多张卡，或容器内的卡号经过重映射，请先确认进程实际使用的物理卡，不要直接套用此脚本。

1. 在 `examples/deployer/startup/roles/` 下创建 `vllm-roce.sh`。部署器会将该目录下的 Shell 脚本加入 ConfigMap。使用示例前，请修改以下三项。

    - 目标节点。脚本通过 `HOST_IP` 识别节点。将 `198.51.100.10` 替换为目标 Prefill 节点的 IP，取值与该节点上 Pod 的 `status.hostIP` 一致。前文的 `192.0.2.3` 用于配置物理卡 0 的 RoCE 端点。
    - 网口顺序。按物理卡号 0 至 7 的顺序填写 `nics` 数组。例如，卡 0 对应 `ens1f0`，就将 `ens1f0` 填在第一项。
    - vLLM 路径。将 `/opt/venv/bin/vllm` 替换为镜像中原有 vLLM 可执行文件的绝对路径，避免脚本重复调用自身。

    ```bash
    #!/usr/bin/env bash
    set -eu
    if [[ ${1:-} == serve && ${ROLE:-} == prefill && ${HOST_IP:-} == 198.51.100.10 ]]; then
        nics=(ens1f0 ens1f1 ens0f0 ens0f1 ens3f0 ens3f1 ens2f0 ens2f1)
        id=${ASCEND_RT_VISIBLE_DEVICES:-}
        [[ $id =~ ^[0-7]$ ]] || { echo "Expected one physical NPU ID" >&2; exit 1; }
        export MF_HOST_ROCE_IFNAME="${nics[$id]}"
    fi
    exec /opt/venv/bin/vllm "$@"
    ```

2. 在 `examples/deployer/yaml_template/infer_service_template.yaml` 的 Prefill 引擎容器 `volumeMounts` 中追加以下挂载，复用已有的 `motor-config` 卷，保留原有的 `/mnt/configmap` 挂载。确保脚本具有执行权限。

    ```yaml
    - name: motor-config
      mountPath: /opt/motor-roce/bin/vllm
      subPath: vllm-roce.sh
      readOnly: true
    ```

3. 在 `env.json` 的 `motor_engine_prefill_env` 中加入 `"PATH": "/opt/motor-roce/bin:$PATH"`。这样，NodeManager 启动 `vllm serve` 时会先执行上述脚本。脚本只为目标节点上的 Prefill 进程指定网口，其他节点的进程仍使用原有的网口选择方式。如需为 Decode 指定网口，请同步调整脚本中的角色和节点匹配条件，并为 Decode 配置相应的挂载和环境变量。

**修改 MemCache 配置**

在 `user_config.json` 的 `kv_cache_store_config` 中，将 `backend` 设为 `memcache`，将 `local_service_mode` 设为 `inprocess`。在 Ascend 950PR&950DT系列产品上，`standalone` 模式的启动脚本会将协议改为 `device_urma`，因此本节的 Host RoCE 场景使用 `inprocess` 模式。

打开 `examples/deployer/startup/roles/kv_store_backends/memcache/` 目录下的 `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf`，将两份文件中的协议均设为 `device_rdma`。

```ini
ock.mmc.local_service.protocol = device_rdma
```

在 `mmc-local-inprocess.conf` 中设置每个 worker 为共享池提供的 DRAM 容量。以下示例为每个 worker 配置 3 GiB。

```ini
ock.mmc.local_service.dram.size = 3GB
```

- 本例中，每个 Pod 运行 8 个 worker，每个 worker 为共享池提供 3 GiB DRAM。因此，每个 Pod 提供 24 GiB，两个 Prefill Pod 和一个 Decode Pod 共提供 72 GiB。下文的 YAML 示例为每个 Pod 申请 32 GiB 大页，其中 24 GiB 用于共享池，另预留 8 GiB。请按各角色的实际需求调整大页申请量。
- 如果容量保留为 `0GB`，启动脚本会使用环境变量 `MMC_A5_INPROCESS_DRAM_SIZE` 的值。可在 `env.json` 的 `motor_common_env` 中设置该变量。未设置时，每个 worker 默认使用 `16GB`。此时 8 个 worker 的池容量合计为 128 GiB，下文示例中的 `32Gi` 配额不足。
- 若自定义服务端口，保持 `kv_cache_store_config.port` 与 MemCache 配置文件中 `ock.mmc.meta_service_url` 的端口一致。

**修改 infer_service_template.yaml**

打开 `examples/deployer/yaml_template/infer_service_template.yaml`，在 `spec.template.roles` 中分别找到 `prefill` 和 `decode`。将下列字段合并到各角色的 `spec.template.spec` 中。保留已有的容器和资源配置，按卷名和挂载路径补齐缺少的卷和挂载。

如果使用 `multi_deployment`，请修改同一目录下 `engine_template.yaml` 的 `spec.template.spec`。该模板已挂载 `/dev/infiniband`。

```yaml
hostNetwork: true
dnsPolicy: ClusterFirstWithHostNet
containers:
  - name: mindie-server
    securityContext:
      privileged: true
      allowPrivilegeEscalation: true
    resources:
      requests:
        hugepages-2Mi: 32Gi
      limits:
        hugepages-2Mi: 32Gi
    volumeMounts:
      - name: dev-infiniband
        mountPath: /dev/infiniband
      - name: hugepages
        mountPath: /hugepages-2Mi
volumes:
  - name: dev-infiniband
    hostPath:
      path: /dev/infiniband
      type: Directory
  - name: hugepages
    emptyDir:
      medium: HugePages-2Mi
```

- 仅在受信任的节点上为需要访问 Host RoCE 设备的引擎容器开启上述特权。启用主机网络后，确保节点能访问集群 DNS 并解析 KV Store 服务名。解析失败时先检查节点至集群 DNS 的路由。
- 仅为使用大页的角色申请大页资源，`requests` 和 `limits` 必须一致。调度前确认每个目标节点有足够的空闲大页。
- 默认情况下，部署器会将各节点的 `/etc/hixlep` 目录挂载到该节点的引擎容器中。手动配置 HCCL 拓扑时，部署器还会挂载 `/etc/hccl_rootinfo.json`。如果同一角色的副本分布在网口映射不同的节点上，建议在各节点的相同路径分别保存本机配置。

如果 Prefill 固定运行在一个节点上，且需要保留宿主机原有的端点文件，可改用该节点专属的 ConfigMap。

1. 确认 Prefill 只会调度到目标节点。可通过 `motor_deploy_config.prefill_node_selector` 指定唯一匹配该节点的标签。
2. 确认与 `motor_deploy_config.job_id` 同名的命名空间已存在。如果不存在，请先创建。
3. 在该命名空间中创建 `prefill-hixlep`。将各卡的端点文件名作为键，文件内容作为值。挂载后，容器内该目录原有的内容将不可见，因此请提供该节点所需的全部端点文件。
4. 在 Prefill 的 Pod 模板中，按下方示例添加名为 `hixlep` 的卷和对应的挂载。如果模板中已有同名卷，请将其 `hostPath` 替换为 `configMap`，不要同时保留两种来源。部署器会保留模板中已有的同名卷。

```yaml
volumes:
  - name: hixlep
    configMap:
      name: prefill-hixlep
containers:
  - name: mindie-server
    volumeMounts:
      - name: hixlep
        mountPath: /etc/hixlep
        readOnly: true
```

Decode 使用所在节点的端点配置。多个 Prefill 副本共用同一模板时，如果各节点需要不同的端点文件，请使用前述宿主机目录挂载方式。

根据配套驱动和镜像补齐以下挂载。将宿主机目录或文件加入 `volumes`，在对应容器的 `volumeMounts` 中指定目标路径。模板已挂载 `npu-smi`，无需重复添加。

| 宿主机路径 | 容器内路径 | 用途 |
|---|---|---|
| `/usr/local/Ascend/firmware` | 同宿主机 | 固件，只读挂载 |
| `/usr/local/sbin` | 同宿主机 | 主机工具 |
| `/var/log/npu` | `/usr/slog` | NPU 日志 |
| `/root/host` | 同宿主机 | 主机侧运行目录 |
| `/usr/local/Ascend/driver/tools/hccn_tool` | 同宿主机 | 通信工具，按实际类型挂载文件或目录 |

**DPU 故障感知的依赖配置（可选）**

如需在本场景中启用 DPU 故障感知，请在 Prefill 和 Decode 节点上启用插件的故障检测功能，并为两个角色的引擎 Pod 申请 `huawei.com/ub_rdma` 资源。

1. 参照 [K8s RDMA Shared Dev Plugin 安装指南](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/11_k8s_rdma_shared_dev_plugin.md)部署插件，确认各目标节点已上报 `huawei.com/ub_rdma` 资源。
2. 在[插件配置文件](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/06_api/11_k8s_rdma_shared_dev_plugin.md)中设置故障检测周期 `faultDetectPeriod`，单位为秒。例如，设置为 `5` 表示每 5 秒检测一次 UB 网卡。未设置或取值小于 `1` 时，插件不执行故障检测。
3. 在 `infer_service_template.yaml` 中，分别找到 **Prefill 和 Decode** 的 `mindie-server` 容器。在每个容器已有的 `resources.requests` 和 `resources.limits` 下各添加一行 `huawei.com/ub_rdma: 8`，其他资源配置保持不变。

示例中的 `# ...` 表示省略的原有资源配置。`8` 为每个 Pod 的示例申请量，请根据节点可用资源调整，确保同一容器的两处取值一致。

```yaml
resources:
  limits:
    # ...
    huawei.com/ub_rdma: 8
    # ...
  requests:
    # ...
    huawei.com/ub_rdma: 8
    # ...
```

插件将 DPU 故障信息写入名为 `dpuinfo-<节点名>` 的 ConfigMap。Motor 收到有效的 `SeparateDPU` 故障信息后，按 L6 级别触发 RAS 故障处理。详情请参见[故障感知](../../../../design/fault_tolerance/overview.md#故障感知)。

**修改 env.json 和 user_config.json**

1. 将下列参数添加到 `env.json` 的 `motor_engine_prefill_env` 中，并按镜像要求和业务需求调整交换区大小。

    本例使用 Host RoCE，通常无需设置 `ASCEND_GLOBAL_RESOURCE_CONFIG`。如果沿用其他组网的配置，请检查 `motor_common_env` 和各引擎的环境变量配置，确保协议列表允许 `roce:host`。如果列表中还包含 `uboe:device`、`ub_ctp:device` 或 `ub_rtp:device`，部署器会跳过 `/etc/hixlep` 的默认挂载。对于本例的纯 Host RoCE 组网，如需显式限定协议，可只指定 `roce:host`。

    ```json
    {
        "MF_HYBM_RDMA_USE_HCOMM": "1",
        "MF_HYBM_RDMA_SWAP_SPACE_SIZE": "2048",
        "MF_HYBM_RDMA_FORCE_UNREGISTERED": "1"
    }
    ```

2. 在 `user_config.json` 中将 `motor_deploy_config.hardware_type` 设为 `Ascend950`。使用上述典配时，Prefill 和 Decode 均保留 `MultiConnector` 下的 `MooncakeConnectorV2` 和 `AscendStoreConnector`，并将 `AscendStoreConnector` 的 `backend` 设为 `memcache`。两侧均需配置前述端点路径。
3. 在 `motor_deploy_config` 中设置实例数。本例中，每个实例使用一个 8 卡 Pod。将 `p_instances_num` 和 `d_instances_num` 均设为 `1`，对应一个 Prefill 实例和一个 Decode 实例（1P1D）。

    如需扩展到两个 Prefill 实例和一个 Decode 实例（2P1D），请先确认两个 Prefill 节点各自使用正确的端点文件、HCCL 拓扑和网口映射。两个 Prefill 副本共用同一模板。仅将 `p_instances_num` 改为 `2`，部署器不会为第二个节点单独生成这些配置。

**服务部署**

按 [Kubernetes PD 分离服务部署指导](../../../deployment/k8s/pd_disaggregation_deployment.md#服务部署与验证)完成部署前安全配置，并确认与 `job_id` 同名的命名空间已创建。如果已在配置 ConfigMap 时创建该命名空间，请直接复用。

在仓库根目录执行以下命令，预览部署清单。

```bash
cd examples/deployer
python3 deploy.py --config_dir ../config/ --dry-run
```

在 `examples/deployer/output_yamls/` 下找到本次生成的 `infer_service.yaml`，分别检查 Prefill 和 Decode 的节点选择条件、端点目录挂载和大页配额。手动配置 HCCL 拓扑时，还需确认已挂载 `/etc/hccl_rootinfo.json`。启用 DPU 故障感知时，请确认两个角色的引擎容器均已在 `requests` 和 `limits` 中声明 `huawei.com/ub_rdma`，且申请量符合预期。

确认配置无误后，在 `examples/deployer/` 目录下执行以下命令启动服务并查看 Pod 状态。请将 `mindie-motor` 替换为实际的 `job_id`。

```bash
namespace=mindie-motor
python3 deploy.py --config_dir ../config/
kubectl get pods -n "$namespace" -o wide
```

Pod 显示为 `Running` 后，请继续按上述 PD 分离服务部署指导中的“服务部署与验证”检查服务是否就绪，并发送推理请求。

## 跨超节点场景（基于UB_RTP协议进行参数面数据传输）

该场景基于 UB_RTP 协议做参数面数据传输。在 PD 分离部署指导的基础上，额外修改以下内容，即可完成部署。

  1. 修改 `user_config.json`。`motor_deploy_config.hardware_type` 设为 `Ascend950-Pod16`，`kv_cache_store_config.local_service_mode` 显式设为 `inprocess`，以保留 `device_ub_rtp` 协议。

  2. 修改 `env.json`。在 `motor_common_env`、`motor_engine_prefill_env`、`motor_engine_decode_env` 中写入：

      ```json
      {
        "ASCEND_GLOBAL_RESOURCE_CONFIG": "{\"comm_resource_config.protocol_desc\":[\"ub_rtp:device\"]}",
        "ASCEND_LOCAL_COMM_RES": "{\"version\":\"1.3\"}"
      }
      ```

      >[!NOTE] 说明
      > 该场景会自动开启推理引擎所在容器的 root 权限，并额外挂载 `/dev/ummu`、`/dev/uburma` 两条宿主机路径。同时为引擎 Pod 打开 host 网络（`hostNetwork`）。暂不支持单机多容器场景。

  3. 修改 `examples/deployer/startup/roles/kv_store_backends/memcache/` 下的 `mmc-local-inprocess.conf` 和 `mmc-local-standalone.conf`，将两份文件中的协议项均改为：

      ```ini
      ock.mmc.local_service.protocol = device_ub_rtp
      ```

      需使用支持 `device_ub_rtp` 的 MemCache、MemFabric 和 HCOMM 配套版本。`protocol_desc` 不会修改此配置项。

## 跨超节点场景（基于UBoE协议进行参数面数据传输）

在 PD 分离部署指导的基础上，额外修改以下内容，即可完成部署。

  1. 修改 `user_config.json`。`motor_deploy_config.hardware_type` 设为 `Ascend950`。

  2. 修改 `env.json`。在 `motor_common_env`、`motor_engine_prefill_env`、`motor_engine_decode_env` 中写入：

      ```json
      {
        "ASCEND_GLOBAL_RESOURCE_CONFIG": "{\"comm_resource_config.protocol_desc\":[\"uboe:device\"]}",
        "ASCEND_LOCAL_COMM_RES": "{\"version\":\"1.3\"}",
        "MF_DEVICE_URMA_ENABLE_UBOE": "1"
      }
      ```

      >[!NOTE] 说明
      > 该场景会自动开启推理引擎所在容器的 root 权限，并额外挂载 `/dev/ummu`、`/dev/uburma` 两条宿主机路径。
