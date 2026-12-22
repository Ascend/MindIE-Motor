# Ascend 950PR&950DT系列产品超节点场景MemCache池化后端服务部署指导

本文按组网分成三章。节点名、IP、网口、卡号、hugepage 和 hixlep 目录都换成现场自己的值。MemCache 后端的特性说明见 [MemCache 后端特性](memcache.md)。

使用 2 MiB 静态大页时，请先确认组网支持的运行模式，再按 [MemCache 后端特性](memcache.md) 中的“A2/A5 的 MemCache 大页配置”手动对齐 `.conf` 和 YAML。以下示例均按单个 8 卡 Pod 计算。

- `inprocess` 模式下，若每卡一个 worker，`mmc-local-inprocess.conf` 中每个 worker 的容量为 `16GB`，则该 Pod 申请 `128Gi`。
- 支持 `standalone` 的 Device UB 场景下，`mmc-local-standalone.conf` 中的 `16GB` 是独立 LocalService 的总容量。运行该服务的 Pod 申请 `16Gi`，**不乘卡数**。worker 的 `mmc-local-inprocess.conf` 保持 `0GB`。

## 跨超节点场景（基于1825网卡进行参数面数据传输）

Ascend 950PR&950DT系列产品在跨超节点场景下，用 1825 网卡做参数面数据传输时，在自己的部署脚本里按下面的步骤配置池化服务。节点名、IP、网口、卡号、hugepage 和 hixlep 目录都换成现场自己的值。

这套改法不支持单机多容器。`deploy.py` 和 `delete.sh` 不用改。只用 Docker 时，按 [单容器部署指南](../../../deployment/docker/single_container.md) 做。

### 修改 /etc/hixlep

使用 RoCE 时，在宿主机 `/etc/hixlep` 准备端点配置文件，并在 Prefill、Decode 两侧的 `kv_connector_extra_config` 中设置 `ascend_local_comm_res_path`。两侧 DP 为 4、TP 为 1 时示例如下。把这些字段合并进现有的 `--kv-transfer-config`，并行度按现场部署修改。

```json
{
    "kv_connector_extra_config": {
        "prefill": {
            "dp_size": 4,
            "tp_size": 1
        },
        "decode": {
            "dp_size": 4,
            "tp_size": 1
        },
        "ascend_local_comm_res_path": "/etc/hixlep"
    }
}
```

PD 分离同时通过 MultiConnector 做 KV 池化时，把 `ascend_local_comm_res_path` 写在外层 MultiConnector 的 `kv_connector_extra_config` 中，与 `connectors` 列表同级。不要写进子 connector 的 `kv_connector_extra_config`。worker 从外层 KV 传输配置读取端点文件。Prefill、Decode 的并行度仍写在 Mooncake P/D 子 connector 的配置里。

宿主机上每张实际使用的物理 NPU 各建一个端点文件，文件名为 `/etc/hixlep/ub_endpoint_npu_<物理NPU编号>.json`。后缀是宿主机物理 NPU 编号，不是 DP rank，也不是可见设备中的序号。文件内容示例：

```json
{
    "version": "1.3",
    "net_instance_id": "superpod_0",
    "endpoint_list": [
        {
            "protocol": "roce",
            "comm_id": "<宿主机RoCE IP>",
            "placement": "host"
        }
    ]
}
```

把 `<宿主机RoCE IP>` 换成该节点实际的 RoCE IP。每个容器内，端点文件必须出现在所配置的路径下。

### 修改 boot.sh

容器默认 memlock 只有 64MB。Prefill 打开 `MF_HYBM_RDMA_SWAP_SPACE_SIZE=2048` 时，要 pin 大约 2GB 的 RoCE swap MR。

  1. 进入启动脚本目录并打开 `boot.sh`。

      ```bash
      cd examples/deployer/startup/
      vim boot.sh
      ```

  2. 在 engine 角色（`encode`、`prefill`、`decode`、`union`）执行 `engine.sh` 之前增加 memlock，并保存。

      ```bash
      ulimit -l unlimited
      ```

      改完后在引擎容器里执行 `ulimit -l`，应看到 `unlimited`。

  3. 容器使用 host 网络时，宿主机可能访问不到 `kube-dns` 的 ClusterIP，Decode 会因域名解析失败起不来。先核对集群 DNS 和路由。确认需要规避时，再改 `examples/deployer/startup/boot.sh`。

      只改推理角色这一段，加在 `source "$SCRIPT_DIR/engine.sh"` 前面。`controller`、`coordinator`、`kv_store`、`render` 不用改。

      ```bash
      "encode"|"prefill"|"decode"|"union")
          # 将 <CoreDNS Pod IP> 换成下面命令查到的 IP
          sed -i '1inameserver <CoreDNS Pod IP>' /etc/resolv.conf
          source "$SCRIPT_DIR/engine.sh"
          ;;
      ```

      CoreDNS Pod 的 IP可以通过以下命令查询：

      ```bash
      kubectl get pods -n kube-system -o wide | grep coredns
      ```

### 修改 memcache conf

Host RoCE 场景使用 `device_rdma`。在 `user_config.json` 中显式设置 `kv_cache_store_config.local_service_mode` 为 `inprocess`，以保留手动配置的协议。

  1. 打开两份已经存在的 conf。

      ```bash
      cd examples/deployer/startup/roles/kv_store_backends/memcache/
      vim mmc-local-inprocess.conf
      vim mmc-local-standalone.conf
      ```

  2. 将两份文件中的协议项均改为：

      ```ini
      ock.mmc.local_service.protocol = device_rdma
      ```

  3. 按每个 worker 的 DRAM 预算修改 `mmc-local-inprocess.conf`。例如，每个 worker 使用 16 GB 时，将原有容量项改为：

      ```ini
      ock.mmc.local_service.dram.size = 16GB
      ```

      再按下文步骤 6 手动修改 `infer_service_template.yaml` 中的两处大页配额。如果沿用模板的 `0GB`，请按下文“修改 env.json 和 user_config.json”确认实际容量后再计算配额。

      >[!NOTE] 说明
      > `user_config.json` 里的 `kv_cache_store_config.port` 是池化服务的端口。memcache conf 里的 meta 服务端口要写成同一个数。只改其中一个时，引擎找不到池化服务。

### 修改 infer_service_template.yaml

挂载、host 网络、大页和引擎容器特权都改这份模板。不要改 `lib/generator/engine.py`。

  1. 进入模板目录并打开文件。

      ```bash
      cd examples/deployer/yaml_template/
      vim infer_service_template.yaml
      ```

  2. 搜索 `name: prefill` 和 `name: decode`，在引擎容器的 `securityContext` 中打开特权。否则 TsdOpen 看不见 host RoCE 设备。

      ```yaml
      securityContext:
        privileged: true                 # 新增
        allowPrivilegeEscalation: true   # 新增
      ```

      >[!NOTE] 说明
      > 这套跨节点现场不要设置 `ASCEND_GLOBAL_RESOURCE_CONFIG`。设成 `roce:device` 会滤掉 host 侧 `roce:host` 端点。

  3. 在 Prefill、Decode 的 `volumeMounts` 和 `volumes` 里成对增加下面两项，不要再加其他 RoCE 设备目录。

      ```yaml
      volumeMounts:
        - name: hixlep-roce
          mountPath: /path/to/hixlep          # 现场 hixlep 目录，换成自己的路径
        - name: dev-infiniband
          mountPath: /dev/infiniband
      volumes:
        - name: hixlep-roce
          hostPath:
            path: /path/to/hixlep             # 与 mountPath 一致
            type: DirectoryOrCreate
        - name: dev-infiniband
          hostPath:
            path: /dev/infiniband
            type: Directory
      ```

      Prefill 读的是这个现场 hixlep 目录，不是 `/etc/hixlep`。没有该目录，或者没有整棵 `/home`，Prefill 读不到端点文件。

  4. Encode、Prefill、Decode、Union 再成对增加下面这些挂载。`hccn-tool-bin` 在宿主机上是文件时，`hostPath.type` 留空；是目录再写 `Directory`。

      ```yaml
      volumeMounts:
        - name: host-home
          mountPath: /home
        - name: ascend-firmware
          mountPath: /usr/local/Ascend/firmware
          readOnly: true
        - name: host-sbin
          mountPath: /usr/local/sbin
        - name: npu-slog
          mountPath: /usr/slog
        - name: root-host
          mountPath: /root/host
        - name: hccn-tool-bin
          mountPath: /usr/local/Ascend/driver/tools/hccn_tool
      volumes:
        - name: host-home
          hostPath:
            path: /home
        - name: ascend-firmware
          hostPath:
            path: /usr/local/Ascend/firmware
        - name: host-sbin
          hostPath:
            path: /usr/local/sbin
        - name: npu-slog
          hostPath:
            path: /var/log/npu
        - name: root-host
          hostPath:
            path: /root/host
        - name: hccn-tool-bin
          hostPath:
            path: /usr/local/Ascend/driver/tools/hccn_tool
      ```

      >[!NOTE] 说明
      > `lib/constant.py` 的 `A5_HOST_PATH_VOLUMES_HOST_NIC` 里去掉重复的 `npu-smi-bin`。引擎模板已经用 volume 名 `npu-smi` 挂了同一个路径，两个名字挂到同一 `mountPath` 会被 API 拒绝。

  5. 给 Prefill 和 Decode 的 Pod 打开 host 网络。InferServiceSet 加在角色的 Pod spec 上，只增加这两个字段：

      ```yaml
      spec:
        template:
          roles:
            - name: prefill
              spec:
                template:
                  spec:
                    hostNetwork: true
                    dnsPolicy: ClusterFirstWithHostNet
            - name: decode
              spec:
                template:
                  spec:
                    hostNetwork: true
                    dnsPolicy: ClusterFirstWithHostNet
      ```

      >[!NOTE] 说明
      > 若 `user_config.json` 中配置了 `"deploy_mode": "multi_deployment"`，host 网络改 `engine_template.yaml`，字段放在 `spec.template.spec` 下。不能把普通 Deployment 的层级直接套在 InferServiceSet 顶层。`dnsPolicy` 不会自动修复节点到 DNS 的路由。

  6. 本节使用 `inprocess`，按角色计算大页配额。搜索 `name: prefill` 和 `name: decode`，分别核对该角色是否使用 MemCache DRAM 池。下文示例中两端都使用 MemCache，均需配置大页。如果 Decode 仅使用 Mooncake，且没有其他大页需求，则只为 Prefill 配置。

      例如，每个 worker 使用 `16GB`，每卡运行一个 worker。若 Prefill 每个 Pod 使用 4 卡，Decode 每个 Pod 使用 8 卡，则分别申请 `64Gi` 和 `128Gi`。

      以下是 Prefill 的配置片段。将字段合并到该角色的 `spec.template.spec`，保留原有的容器名称、CPU、内存、NPU 和其他挂载。Decode 使用相同结构，将两处 `64Gi` 同步改为 `128Gi`。

      ```yaml
      containers:
        - resources:
            requests:
              hugepages-2Mi: 64Gi
            limits:
              hugepages-2Mi: 64Gi
          volumeMounts:
            - name: hugepages
              mountPath: /hugepages-2Mi
      volumes:
        - name: hugepages
          emptyDir:
            medium: HugePages-2Mi
      ```

      若模板已有 `/hugepages-2Mi` 挂载，确认对应卷的介质为 `HugePages-2Mi`，沿用已有卷名并更新配额，避免重复挂载同一路径。

### 修改 env.json 和 user_config.json

编辑本次传给 `deploy.py --config_dir` 的配置目录中的两个文件。

  1. 已在 `mmc-local-inprocess.conf` 中填写正数容量时，无需在 `env.json` 中重复设置容量。仅当保留 `0GB` 时，才在 `motor_common_env` 中设置 `MMC_A5_INPROCESS_DRAM_SIZE`，默认值为 `16GB`。无论通过哪种方式将每个 worker 的容量改为 `100GB`，都需手动将上述 4 卡和 8 卡 Pod 的大页配额分别改为 `400Gi` 和 `800Gi`。

  2. 将下面三项合并到 `motor_engine_prefill_env`：

      ```json
      {
        "MF_HYBM_RDMA_USE_HCOMM": "1",
        "MF_HYBM_RDMA_SWAP_SPACE_SIZE": "2048",
        "MF_HYBM_RDMA_FORCE_UNREGISTERED": "1"
      }
      ```

  3. 打开 `user_config.json`，按角色改 KV connector 和 hixlep 路径。

      - Prefill 和 Decode 使用相同的池化 connector：MooncakeHybrid 加 AscendStore memcache。
      - 两边的 hixlep 都指向本节点上的端点目录，示例路径是 `/path/to/hixlep`。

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
