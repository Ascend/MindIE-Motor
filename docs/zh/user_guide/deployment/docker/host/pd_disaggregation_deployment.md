# 基于Docker的多容器PD分离服务部署

本文档指导用户基于Docker组件部署PD分离服务。用户在**宿主机执行一条指令创建容器并部署服务**，但容器的生命周期需要用户手动管理。

对于Ascend 950PR&950DT系列产品，Docker部署按 `--devices` 映射物理 NPU 和模板列出的公共通信设备。省略 `--devices` 时映射该型号模板中的全部卡。NodeManager 按物理卡上报归属，推理进程使用容器内逻辑卡号。调整权限或卡分配后须重建测试容器，验证 NPU 初始化、所选协议建链和 P/D KV 传输，再切入业务流量。

在Ascend 950PR&950DT系列产品容器内通过 `--start --devices` 启动时，卡号列表的顺序决定各引擎端点的卡分配。每个端点内部按卡号升序启动并登记，以符合 CANN 的设备过滤要求。

## 准备镜像

通过以下方式获取镜像：

- 方式一：下载官方完整的MindIE Motor镜像

  进入[昇腾官方镜像仓库](https://www.hiascend.com/developer/ascendhub)，在搜索框输入`motor`，单击“mindie-motor”卡片，在“镜像下载”页签根据设备型号下载对应的MindIE Motor镜像。

- 方式二：在已有镜像中安装MindIE Motor

  基础镜像已安装CANN、vLLM、vLLM Ascend等组件，请参考[基于已有镜像安装MindIE Motor](../../../maintenance/build_motor_image_from_vllm_ascend.md) 额外安装MindIE Motor。

获取镜像后，请使用以下命令**将镜像加载至每一台服务器**：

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

     MindIE Motor已提供常用模型（DeepSeek-V4-Flash、DeepSeek-V4-Pro、GLM-5.1等）的[PD分离配置示例](../../../../../../model_configs/vllm/models/README.md)，基于模型和服务器类型选择配置示例，并**将配置文件拷贝至/home/examples/config目录**。

      <table>
        <tr><th style="font-size:18px" align="center" colspan="4">常用模型</th></tr>
        <tr>
          <th align="left">模型</th>
          <th align="center">Atlas 800I A2推理服务器</th>
          <th align="center">Atlas 800I A3超节点服务器</th>
          <th align="center">Ascend 950PR&950DT系列产品</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash </td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.3-Flash </td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.3_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.2 </td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td></tr>
        <tr><td>GLM-5.3 </td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.3/A5">950</a></td></tr>
        <tr><td>DeepSeek-V4-Flash </td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.1 </td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td></tr>
        <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td></tr>
      </table>

      对于未提供典型配置的模型，可参考 [MindIE Motor配置自动生成指导](../../../../../../model_configs/vllm/models/README.md)，自动生成配置文件 `user_config.json` 与 `env.json`。

3. 保存配置文件。

   进入examples目录，将所选模型目录下的 user_config.json、env.json 粘贴到./config目录，再修改后保存：

   ```bash
   cd /home/examples
   mkdir -p ./config
   # 将所选模型目录下的 user_config.json、env.json 粘贴到./config目录下
   vim ./config/user_config.json
   vim ./config/env.json
   ```

     >[!NOTE] 说明
     >上述Motor配置仅给出一种可行的模型切分示例，**用户可根据实际情况调整模型划分策略**，关注以下表中参数即可，但必须满足以下公式的限制：
     >
     > - **单个 P 实例申请的 NPU 卡数** = `single_p_instance_pod_num` × `p_pod_npu_num`
     > - **单个 P 实例运行所需的 NPU 卡数** = `data_parallel_size` × `tensor_parallel_size` × `pipeline_parallel_size`
     >
     > 单个 D 实例运行所需的 NPU 卡数也按上述公式计算，参数取该 D 实例的配置值。当 PCP 并行度大于 `1` 时，还需将上述公式的计算结果乘以该实例的 PCP 并行度（`prefill_context_parallel_size`）。DCP 无需额外增加卡数。未开启 PCP 时，DCP 复用 TP 组内的卡，TP 并行度必须是 DCP 并行度的整数倍。PCP 与 DCP 同时开启时，具体配置约束请参考推理引擎的相关说明。每个实例申请的 NPU 卡数必须大于或等于该实例所需的卡数。

      | 配置项 | 取值类型 | 取值范围 | 配置说明 |
      | --- | --- | --- | --- |
      | p_instances_num | int | ≥1 | Prefill实例数量。 |
      | d_instances_num | int | ≥1| Decode实例数量。 |
      | single_p_instance_pod_num | int | ≥1 | 1个P实例拆成几个Pod。|
      | single_d_instance_pod_num | int | ≥1 | 1个D实例拆成几个Pod。 |
      | p_pod_npu_num | int | ≥1，单Pod最大16卡 | 每个P Pod使用的NPU卡数。 |
      | d_pod_npu_num | int | ≥1，单Pod最大16卡 | 每个D Pod使用的NPU卡数。 |
      | data_parallel_size | int | ≥1 | 数据并行（DP）数。 |
      | tensor_parallel_size | int | ≥1 | 张量并行（TP）数。 |
      | pipeline_parallel_size | int | ≥1 | 流水线并行（PP）数。 |
      | prefill_context_parallel_size | int | ≥1 | 预填充上下文并行度（PCP）。 |
      | decode_context_parallel_size | int | ≥1 | 解码上下文并行度（DCP）。 |

   **说明**：如需启用 Render、KV Cache 亲和性调度或 KV 池化，请参照对应功能文档完成配置，确保满足镜像、端口等部署要求。部署脚本会根据配置启动相应组件。

   - render：[Render 分词能力部署](../../../features/inference_scheduling/render.md)
   - kv亲和：[KV Cache 亲和性调度](../../../features/inference_scheduling/kvcache_affinity.md)
   - 池化：[KV池化能力](../../../features/inference_scheduling/kv_cache_store/README.md)

4. <a id="step0003"></a>同步启动脚本配置。

    将整个/home/examples目录，**拷贝至所有服务器的相同路径**下。

## 启动服务

1. 获取服务启动命令。

    执行如下命令：

    ```bash
    python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands
    ```

    回显如下（1个管理容器、2个P实例、2个D实例）：

    ```output
    预计使用 4 台服务器。

    服务器 1：管理面（同一容器部署Coordinator、Controller、Render、KV Conductor、kv_store等组件）
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-ctrl \
      --role management \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>"

    服务器 1：Prefill p0
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p0 \
      --role prefill \
      --instance-name p0 \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>" \
      --coordinator-ip "<服务器1 IP>" \
      --controller-ip "<服务器1 IP>"

    服务器 2：Prefill p1
    ...

    服务器 3：Decode d0
    ...

    服务器 4：Decode d1
    ...
    ```

    启动服务失败时，请自行检查配置文件（user_config.json）和环境变量配置文件（env.json）是否配置正确，修改完成后请按该组件的启停方式重新启动服务，更多服务部署失败定位详情请参考[部署失败定位指南](../../troubleshooting_guide.md)。

2. 执行服务启动命令。

    请参照以下规则**修改上述启动指令**，**在不同服务器的宿主机执行服务启动命令**。

    | 参数 | 说明 |
    | :--- | :--- |
    | --pod-ip | 当前服务器的IP地址。<br>可执行`ip -4 route get <IP>`命令查看，`src`字段后面是`--pod-ip`值。 |
    | --nic-name | 当前服务器对应的主网卡名。<br>可执行`ip -4 route get <IP>`命令查看，`dev`字段后面是`--nic-name`值。 |
    | --coordinator-ip/--controller-ip | 管理面容器所在的服务器 IP。 |

    【可选】如果需要**一台服务器部署多个推理容器**，请参考[同一服务器部署多个推理容器](#同一服务器部署多个推理容器)部署服务。

---

## 推理验证

在**部署管理服务的服务器上**发送如下推理请求，即可进行推理验证：

```bash
curl -X POST http://<coordinator管理服务所在服务器的IP地址>:1025/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<模型名称，必须和user_config.json文件中的配置一致>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

若返回以下内容，表示服务尚未就绪，可稍后重试。

```output
{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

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
python3 /home/examples/deployer/management.py logs p0 -f
python3 /home/examples/deployer/management.py stop p0
python3 /home/examples/deployer/management.py start p0
```

按 `Ctrl+C` 退出日志跟踪。重新部署引擎时，先停止同名实例。同一容器内的其他实例只有在双方都通过 `--devices` 指定了互不重叠的设备时才能继续运行。多容器部署仍依赖 Controller 的心跳超时清理旧实例，立即重启后可能需要等待约 5 分钟才能重新注册。

## 调优指导

### 如何调整容器挂载

部署脚本会为用户自动创建容器，容器将自动挂载用户的服务启动脚本以及权重文件的路径。如需自定义容器的创建指令，可以手动调整 `examples/deployer/lib/constant.py` 文件中的 docker-run 模板。

### 同一服务器部署多个推理容器

记录[启动服务](#启动服务)里 `--show-commands` 的回显，按下面修改。下面以1台8卡服务器部署2个Prefill、2个Decode为例。每个实例1个容器、2张卡，卡号依次为`0,1`、`2,3`、`4,5`、`6,7`。

1. 管理面启动命令。

    无需修改，按回显执行。

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-ctrl \
      --role management \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>"
    ```

2. Prefill 推理容器启动命令。

    额外添加以下五个参数：

   - --devices：本容器使用的卡号，同一台服务器上不能重叠。
   - --node-manager-port：NodeManager端口，同一台服务器上错开，例如：4026、4126。
   - --data-parallel-rpc-port：数据并行RPC端口，同一台服务器上错开，例如：9000、9100。
   - --base-port：引擎端点起始端口，会再占用后续一段端口。同一台服务器上错开，例如：10000、11000。
   - --kv-port：KV传输起始端口，会再占用后续一段端口。同一台服务器上错开，例如：21000、22000。

    `motor-p0`：

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p0 \
      --role prefill \
      --instance-name p0 \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>" \
      --coordinator-ip "<服务器1 IP>" \
      --controller-ip "<服务器1 IP>" \
      --devices 0,1  \
      --node-manager-port 4026  \
      --data-parallel-rpc-port 9000  \
      --base-port 10000  \
      --kv-port 21000
    ```

    `motor-p1`：

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p1 \
      --role prefill \
      --instance-name p1 \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>" \
      --coordinator-ip "<服务器1 IP>" \
      --controller-ip "<服务器1 IP>" \
      --devices 2,3  \
      --node-manager-port 4126  \
      --data-parallel-rpc-port 9100  \
      --base-port 11000  \
      --kv-port 22000
    ```

3. Decode推理容器启动命令。

    额外添加以下五个参数：

   - --devices：本容器使用的卡号，同一台服务器上不能重叠。
   - --node-manager-port：NodeManager端口，同一台服务器上错开，例如：4226、4326。
   - --data-parallel-rpc-port：数据并行RPC端口，同一台服务器上错开，例如：9200、9300。
   - --base-port：引擎端点起始端口，会再占用后续一段端口。同一台服务器上错开，例如：14000、13000。
   - --kv-port：KV传输起始端口，会再占用后续一段端口。同一台服务器上错开，例如：23000、24000。

    `motor-d0`：

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-d0 \
      --role decode \
      --instance-name d0 \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>" \
      --coordinator-ip "<服务器1 IP>" \
      --controller-ip "<服务器1 IP>" \
      --devices 4,5  \
      --node-manager-port 4226  \
      --data-parallel-rpc-port 9200  \
      --base-port 14000  \
      --kv-port 23000
    ```

    `motor-d1`：

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-d1 \
      --role decode \
      --instance-name d1 \
      --pod-ip "<本机IP>" \
      --nic-name "<本机网卡>" \
      --coordinator-ip "<服务器1 IP>" \
      --controller-ip "<服务器1 IP>" \
      --devices 6,7  \
      --node-manager-port 4326  \
      --data-parallel-rpc-port 9300  \
      --base-port 13000  \
      --kv-port 24000
    ```
