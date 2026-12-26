# 基于云平台的PD混部服务部署

本文档**专用于云平台场景（例如ModelArts平台）的Motor部署方案指导**，如果无需云平台进行容器管理，请参考[宿主机部署Docker服务指导](../host/pd_aggregation_deployment.md)。在云平台部署中，业务容器由用户自行创建，并在容器中启动Motor主进程。

## 准备镜像

1. 通过以下方式获取镜像：

   - 方式一：下载官方完整的MindIE Motor镜像

     进入[昇腾官方镜像仓库](https://www.hiascend.com/developer/ascendhub)，在搜索框输入`motor`，单击“mindie-motor”卡片，在“镜像下载”页签根据设备型号下载对应的MindIE Motor镜像。

   - 方式二：在已有镜像中安装MindIE Motor

    基础镜像已安装CANN、vLLM、vLLM Ascend等组件，请参考[基于已有镜像安装MindIE Motor](../../../maintenance/build_motor_image_from_vllm_ascend.md)额外安装MindIE Motor。

2. 获取镜像后，请使用以下命令**将镜像加载至每一台服务器**：

   ```bash
   docker load -i xxxx.tar
   ```

## 准备服务启动脚本

在任意一台服务器上，执行以下操作：

1. 获取启动脚本。

   执行以下命令，从镜像内部拷贝`examples`目录至宿主机（以/home/examples路径为例）：

   ```bash
   # 填写上一步加载的镜像名称
   IMAGE="<镜像名或镜像ID>"
   # 创建一个临时容器并记录容器ID
   cid=$(docker create "$IMAGE")
   # 拷贝examples文件夹至宿主机
   docker cp "$cid:/tmp/motor/examples" /home/examples
   # 删除临时容器
   docker rm "$cid"
   ```

2. 准备配置文件。

   MindIE Motor已提供[PD混部配置示例](../../../../../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/README.md)。实例数量用`hybrid_instances_num`，单个实例的容器数用`single_hybrid_instance_pod_num`，每个容器的卡数用`hybrid_pod_npu_num`，引擎配置在`motor_engine_union_config`，环境变量在`motor_engine_union_env`。**将配置文件拷贝至/home/examples/config目录**下。

   ```json
   {
     "motor_deploy_config": {
       "hybrid_instances_num": 2,
       "single_hybrid_instance_pod_num": 1,
       "hybrid_pod_npu_num": 2
     }
   }
   ```

   >[!NOTE] 说明
   >上述Motor配置仅给出一种可行的模型切分示例，**用户可根据实际情况调整模型划分策略**，关注以下表中的参数即可，但必须满足以下公式的限制：
   >
   > - **单个混部实例申请的 NPU 卡数** = `single_hybrid_instance_pod_num` × `hybrid_pod_npu_num`
   > - **单个混部实例运行所需的 NPU 卡数** = `data_parallel_size` × `tensor_parallel_size` × `pipeline_parallel_size`
   >
   > 当 PCP 并行度大于 `1` 时，计算单个混部实例运行所需的 NPU 卡数时，还需额外乘以该实例的 PCP 并行度（`prefill_context_parallel_size`）。DCP 无需额外增加卡数。未开启 PCP 时，DCP 复用 TP 组内的卡，TP 并行度必须是 DCP 并行度的整数倍。PCP 与 DCP 同时开启时，具体配置约束请参考推理引擎的相关说明。单个混部实例申请的 NPU 卡数必须大于或等于该实例运行所需的 NPU 卡数。

   | 配置项 | 取值类型 | 取值范围 | 配置说明 |
   | --- | --- | --- | --- |
   | hybrid_instances_num | int | ≥1 | 混部实例数量。 |
   | single_hybrid_instance_pod_num | int | ≥1 | 1 个混部实例拆成几个 Pod。 |
   | hybrid_pod_npu_num | int | ≥1，单 Pod 最大 16 卡 | 每个混部 Pod 使用的 NPU 卡数。 |
   | data_parallel_size | int | ≥1 | 数据并行（DP）数。 |
   | tensor_parallel_size | int | ≥1 | 张量并行（TP）数。 |
   | pipeline_parallel_size | int | ≥1 | 流水线并行（PP）数。 |
   | prefill_context_parallel_size | int | ≥1 | 预填充上下文并行度（PCP） |
   | decode_context_parallel_size | int | ≥1 | 解码上下文并行度（DCP） |

   **说明**：如需启用 Render、KV Cache 亲和性调度或 KV 池化，请参照对应功能文档完成配置，确保满足镜像、端口等部署要求。部署脚本会根据配置启动相应组件。

   - render：[Render 分词能力部署](../../../features/inference_scheduling/render.md)
   - kv亲和：[KV Cache 亲和性调度](../../../features/inference_scheduling/kvcache_affinity.md)
   - 池化：[KV池化能力](../../../features/inference_scheduling/kv_cache_store/README.md)

3. <a id="step0003"></a>同步启动脚本配置。

   将整个/home/examples目录，**拷贝至所有服务器的相同路径**下。

## 查看部署计划

1. 在任意服务器，执行以下命令。

   ```bash
   python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands --start
   ```

2. 回显示例如下：

   「1、创建容器」代表容器规划，请按照该指引清单在对应服务器创建容器，对应操作请参考[创建容器](#创建容器)小节的指引。

   「在各个容器中执行以下启动命令」代表在各个容器启动服务的命令，对应操作请参考[启动服务](#启动服务)小节的指引。

   ```output
   容器内部署。先在对应服务器创建容器，再进入该容器执行启动命令。
   本命令只打印计划，不创建容器，也不启动服务。

   预计使用 2 台服务器。

   1、创建容器：

   服务器 1：
   - motor-ctrl：管理面容器（同一容器部署Coordinator、Controller、Render、KV Conductor、kv_store等组件）。
   - motor-u0：混部推理容器。

   服务器 2：
   - motor-u1：混部推理容器。

   在各个容器中执行以下启动命令。

   服务器 1：
     创建管理面容器 motor-ctrl（同一容器部署Coordinator、Controller、Render、KV Conductor、kv_store等组件）
     在容器内执行以下启动命令
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-ctrl \
       --role management \
       --pod-ip "<本机IP>" \
       --nic-name "<本机网卡>"

   服务器 1：
     创建混部 u0容器 motor-u0
     在容器内执行以下启动命令
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-u0 \
       --role union \
       --instance-name u0 \
       --pod-ip "<本机IP>" \
       --nic-name "<本机网卡>" \
       --coordinator-ip "<服务器1 IP>" \
       --controller-ip "<服务器1 IP>"

   服务器 2：
     创建混部 u1容器 motor-u1
     在容器内执行以下启动命令
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-u1 \
       --role union \
       --instance-name u1 \
       --pod-ip "<本机IP>" \
       --nic-name "<本机网卡>" \
       --coordinator-ip "<服务器1 IP>" \
       --controller-ip "<服务器1 IP>"
   ```

## 创建容器

   按照部署计划，在对应服务器上创建以下容器。容器名与回显中的名称一致。`examples/deployer/lib/constant.py`中的模板可供参考：

   | 容器类型 | 参考模板 | 配置说明 |
   | --- | --- | --- |
   | 管理面 | [ENTER_DOCKER_RUN_CTRL](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L666-L678) | 容器名`motor-ctrl`，只需创建一个。Coordinator、Controller，以及开启时的 Render、KV Conductor、kv_store 都在这个容器里。所在服务器以回显为准。 |
   | 混部 | Atlas 800I A2：[ENTER_DOCKER_RUN_A2](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L499-L532)<br>Atlas 800I A3：[ENTER_DOCKER_RUN_A3](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L534-L575)<br>Ascend 950（8卡）：[ENTER_DOCKER_RUN_A5](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L577-L615)<br>Ascend 950（16卡）：[ENTER_DOCKER_RUN_A5_POD16](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L617-L664) | 1个实例只占1个容器时，容器名为`motor-u0`、`motor-u1`。1个实例拆成多个容器时，容器名为`motor-u0-0`、`motor-u0-1`。每台服务器仅创建1个容器。 |

   创建容器时，必须把服务启动脚本文件夹挂载进容器（例如：`-v /home/examples:/home/examples`），创建完成后进入容器：

   ```bash
   docker exec -it <容器名> bash
   ```

## 启动服务

按照部署计划，进入对应容器执行启动命令，并按下表修改参数。每个混部推理容器仅执行一次。

默认情况下，一台服务器仅部署一个混部推理容器，如需**一台服务器部署多个混部推理实例（仅用于小模型）**，请参考[同一容器部署多个推理实例](#同一容器部署多个推理实例)。

| 参数 | 说明 |
| :--- | :--- |
| --start | 在当前容器内启动服务。 |
| --container-name | 当前容器名，与创建容器时的名称一致。 |
| --pod-ip | 当前服务器的IP地址。<br>可执行`ip -4 route get 1.1.1.1`命令查看，`src`字段后面是`--pod-ip`值。 |
| --nic-name | 当前服务器对应的主网卡名。<br>可执行`ip -4 route get 1.1.1.1`命令查看，`dev`字段后面是`--nic-name`值。 |
| --coordinator-ip/--controller-ip | 管理面容器所在的服务器 IP。 |

启动服务失败时，请自行检查配置文件（user_config.json）和环境变量配置文件（env.json）是否配置正确，修改完成后请按该组件的启停方式重新启动服务，更多服务部署失败定位详情请参考[部署失败定位指南](../../troubleshooting_guide.md)。

## 推理验证

在部署管理面的服务器上发送如下推理请求，即可进行推理验证：

```bash
# 将 <served_model_name> 替换为 user_config.json 中 served_model_name 字段的值
curl -X POST http://<coordinator管理服务所在服务器的IP地址>:1025/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<served_model_name>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

若返回以下内容，表示服务尚未就绪，可稍后重试。

```output
{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

开启池化后，再用不少于 128 token 的 prompt 发一次请求。请求成功后，在 kv_store 日志中查看`Keys`，由 0 变为大于 0 即表示 block 已入池。管理面启动时，KV Store 一节会打印日志目录，标准输出在该目录下的 `console.log`。

## 终止服务与重复部署

**管理面容器**启动后会显示组件 PID、进程状态和日志路径。可在同一容器的任意终端执行以下命令。

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py show coordinator
python3 management.py logs coordinator -n 100 -f
python3 management.py stop coordinator
python3 management.py start coordinator
python3 management.py restart coordinator
```

管理面容器内可用的组件名包括 `coordinator`、`controller`、`render`、`kv-store` 和 `kv-conductor`，以 `status` 输出为准。独立部署的 CCAE Reporter 在其自身容器内使用组件名 `ccae-reporter`。省略组件名会操作所有已登记组件。按 `Ctrl+C` 只退出日志跟踪。组件退出后不会主动通知或自动重启，`status` 仅检查进程是否存活。

`start` 和 `restart` 复用部署时保存的启动命令、工作目录和环境变量。环境快照位于容器内 `/usr/local/Ascend/Motor/conf/mgmt/`，可能含有敏感信息，请勿分享。

重新执行管理面部署命令前，先在管理面容器内执行 `python3 management.py stop`，停止该容器内全部已登记组件。只要仍有组件在运行，`docker_deploy.py --start` 会拒绝重新部署。

**引擎容器**中的 NodeManager 和引擎在后台运行。启动后终端显示日志路径并返回命令行。按 `Ctrl+C` 或退出 `docker exec` 会话不会停止服务。在对应容器中用 `--instance-name` 指定的名称管理实例，例如：

```bash
python3 /home/examples/deployer/management.py status
python3 /home/examples/deployer/management.py logs u0 -f
python3 /home/examples/deployer/management.py stop u0
python3 /home/examples/deployer/management.py start u0
```

按 `Ctrl+C` 退出日志跟踪。重新部署引擎时，先停止同名实例。同一容器内的其他实例只有在双方都通过 `--devices` 指定了互不重叠的设备时才能继续运行。多容器部署仍依赖 Controller 的心跳超时清理旧实例，立即重启后可能需要等待约 5 分钟才能重新注册。

## 调优指导

### 如何调整容器挂载

创建容器的模板仅供参考。调整挂载时，在`docker run`命令中增删`-v`。云平台创建容器时，在平台的挂载配置中调整。宿主机路径须真实存在。

### 同一容器部署多个推理实例

一个容器里可以执行多条`--start`，每条启动一个推理实例。每条命令使用不同的`--instance-name`和`--devices`，并错开端口。可在同一终端依次执行。停止或重启时指定实例名，避免操作全部实例。

下面以1个容器部署2个混部实例为例，容器挂载的卡为`0,1,2,3`。混部 `u0`使用`0,1`，混部 `u1`使用`2,3`。

1. 创建容器。

   在宿主机执行一次。这个容器挂上两个实例要用的卡。管理面仍单独创建一个容器，按[查看部署计划](#查看部署计划)的回显执行。

   --devices：该容器挂载两个实例需要用的卡。

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --create \
     --container-name motor-hybrid \
     --devices 0,1,2,3
   ```

2. 进入容器。

   ```bash
   docker exec -it motor-hybrid bash
   ```

3. 执行混部 u0 启动命令。

   额外添加以下五个参数：

   - --devices：本实例使用的卡号，同一容器里的其他实例不能重叠。
   - --node-manager-port：NodeManager端口，同一容器里错开，例如：4026、4226。
   - --data-parallel-rpc-port：数据并行RPC端口。同一容器里错开，例如：9000、9200。
   - --base-port：引擎端点起始端口，会再占用后续一段端口。同一容器里错开，例如：10000、14000。

   >[!NOTE] 说明
   >`--kv-port`（KV传输起始端口，会再占用后续一段端口，例如：21000、23000）为可选参数，仅当 `user_config.json` 的 `motor_engine_union_config.engine_config` 中配置了 `kv_transfer_config` 时才需要添加并在同一容器里错开；默认 PD 混部配置不包含 `kv_transfer_config`，传入该参数会导致启动前预检报错退出。

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-hybrid \
     --role union \
     --instance-name u0 \
     --pod-ip "<本机IP>" \
     --nic-name "<本机网卡>" \
     --coordinator-ip "<服务器1 IP>" \
     --controller-ip "<服务器1 IP>" \
     --devices 0,1 \
     --node-manager-port 4026 \
     --data-parallel-rpc-port 9000 \
     --base-port 10000
   ```

4. 执行混部 u1 启动命令。

   在同一容器中执行以下命令，额外添加以下四个参数（若 `user_config.json` 中配置了 `kv_transfer_config`，再额外添加 `--kv-port` 并与 `u0` 错开）。

   - --devices：本实例使用的卡号，同一容器里的其他实例不能重叠。
   - --node-manager-port：NodeManager端口，同一容器里错开，例如：4026、4226。
   - --data-parallel-rpc-port：数据并行RPC端口。同一容器里错开，例如：9000、9200。
   - --base-port：引擎端点起始端口，会再占用后续一段端口。同一容器里错开，例如：10000、14000。

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-hybrid \
     --role union \
     --instance-name u1 \
     --pod-ip "<本机IP>" \
     --nic-name "<本机网卡>" \
     --coordinator-ip "<服务器1 IP>" \
     --controller-ip "<服务器1 IP>" \
     --devices 2,3 \
     --node-manager-port 4226 \
     --data-parallel-rpc-port 9200 \
     --base-port 14000
   ```
