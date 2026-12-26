# 快速入门

一台昇腾服务器、一个 Docker 镜像，即可拉起 Prefill/Decode 分离推理服务，并获得 OpenAI 兼容的 Chat Completions 接口。

本文以 **Atlas 800I A2推理服务器、Qwen3-8B、Prefill/Decode 各 1 实例** 为例。

>[!NOTE] 说明
>完整单容器说明见[基于Docker的单容器服务部署](./deployment/docker/single_container.md)。多机或生产环境请使用[K8s PD分离部署](./deployment/README.md#k8s-pd-disaggregation)或[Docker多容器PD分离](./deployment/docker/host/pd_disaggregation_deployment.md)。PD分离原理见[PD分离说明](./features/inference_scheduling/pd_disaggregation.md)。

## 环境要求

- 一台已安装 [Ascend HDK](https://support.huawei.com/enterprise/zh/ascend-computing/ascend-hdk-pid-252764743?category=installation-upgrade&subcategory=software-deployment-guide)、Docker（≥18.x.x）和 Python（≥ 3.11）的服务器。
- 支持 Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器和Ascend 950PR&950DT系列产品。Prefill 与 Decode 须在同一台机器，不支持 Ascend 950PR系列产品与Ascend 950DT系列产品混合组网。

## 操作步骤

1. 准备镜像。

   任选一种方式：

   - **官方镜像（推荐）**：打开[昇腾官方镜像仓库](https://www.hiascend.com/developer/ascendhub)，搜索 `motor`，进入 `mindie-motor` 卡片，到镜像下载页面，按设备型号下载。
   - **自制镜像**：参考[准备MindIE Motor镜像](./maintenance/build_motor_image_from_vllm_ascend.md)。

   加载并确认：

   ```bash
   docker load -i xxxx.tar
   docker images
   ```

   记下镜像名或镜像 ID，第 4 步填入 `image_name`。

2. 准备模型权重。

   将 Qwen3-8B 权重放到服务器目录（示例：`/mnt/weight/qwen3_8B`）。为权重文件所在目录赋予权限：

   ```bash
   chmod -R 755 /mnt/weight
   ```

3. 准备部署脚本。

   从官方完整镜像拷出脚本到 `/home/examples`。执行前，请将 `IMAGE` 的占位符 *&lt;镜像名或镜像ID&gt;* 替换为实际的镜像名或镜像 ID，并保留双引号。

   ```bash
   IMAGE="<镜像名或镜像ID>"

   cid=$(docker create "$IMAGE")
   docker cp "$cid:/tmp/motor/examples" /home/examples
   docker rm "$cid"
   ```

   若已 clone 代码仓，也可直接使用仓库中的 `examples` 目录，或将其软链接到 `/home/examples`。

4. 填写配置。

   ```bash
   cd /home/examples
   mkdir -p ./config
   ```

   将下面两份文件保存为 `/home/examples/config/user_config.json` 和 `/home/examples/config/env.json`。`user_config.json` 只需改下表字段，其余保持不动。字段说明见[user_config.json配置文件全量参数说明](./configuration/config_reference.md)。同场景模板见代码仓 `model_configs/vllm/single_container/`。

   | 字段 | 填写说明 |
   | :--- | :--- |
   | `image_name` | 必改。第 1 步 `docker images` 中的镜像名或 ID。 |
   | `hardware_type` | <ul><li>Atlas 800I A2推理服务器：`800I_A2`</li><li>Atlas 800I A3超节点服务器：`800I_A3`</li><li>Ascend 950PR&950DT系列产品：`Ascend950`</li></ul> |
   | `weight_mount_path` | 宿主机权重目录，例如 `/mnt/weight/qwen3_8B`。 |
   | `model` | 宿主机权重目录，例如 `/mnt/weight/qwen3_8B`。须与`weight_mount_path`填写同一路径；`motor_engine_prefill_config`和`motor_engine_decode_config`中的`model`必须一致。 |
   | `served_model_name` | 推理请求中的 `model` 名，Prefill、Decode 必须一致。 |

   `deploy_mode` 必须为 `single_container`。管理面与推理进程共用 host 网络，配置中的端口已错开，不要改成互相冲突。

   `user_config.json`：

   ```json
   {
     "version": "v2.0",
     "motor_deploy_config": {
       "p_instances_num": 1,
       "d_instances_num": 1,
       "single_p_instance_pod_num": 1,
       "single_d_instance_pod_num": 1,
       "p_pod_npu_num": 1,
       "d_pod_npu_num": 1,
       "image_name": "xxxxxx",
       "job_id": "mindie-motor",
       "hardware_type": "800I_A2",
       "weight_mount_path": "/mnt/weight/qwen3_8B",
       "deploy_mode": "single_container"
     },
     "motor_controller_config": {
       "api_config": {
         "controller_api_port": 2026,
         "observability_api_port": 2027
       }
     },
     "motor_coordinator_config": {
       "api_config": {
         "coordinator_api_infer_port": 1025,
         "coordinator_api_mgmt_port": 1026,
         "coordinator_obs_port": 1027
       }
     },
     "motor_engine_prefill_config": {
       "engine_type": "vllm",
       "motor_nodemanger_config": {
         "api_config": { "node_manager_port": 3026 }
       },
       "engine_config": {
         "served_model_name": "qwen3-8B",
         "model": "/mnt/weight/qwen3_8B",
         "gpu_memory_utilization": 0.9,
         "data_parallel_size": 1,
         "tensor_parallel_size": 1,
         "pipeline_parallel_size": 1,
         "data_parallel_rpc_port": 9000,
         "enable_expert_parallel": false,
         "enforce-eager": true,
         "max_model_len": 2048,
         "kv_transfer_config": {
           "kv_connector": "MooncakeConnectorV1",
           "kv_buffer_device": "npu",
           "kv_role": "kv_producer",
           "kv_port": "30001",
           "engine_id": "0",
           "kv_connector_extra_config": {}
         }
       }
     },
     "motor_engine_decode_config": {
       "engine_type": "vllm",
       "motor_nodemanger_config": {
         "api_config": { "node_manager_port": 4026 }
       },
       "engine_config": {
         "served_model_name": "qwen3-8B",
         "model": "/mnt/weight/qwen3_8B",
         "gpu_memory_utilization": 0.9,
         "data_parallel_size": 1,
         "tensor_parallel_size": 1,
         "pipeline_parallel_size": 1,
         "data_parallel_rpc_port": 9000,
         "enable_expert_parallel": false,
         "max_model_len": 2048,
         "kv_transfer_config": {
           "kv_connector": "MooncakeConnectorV1",
           "kv_buffer_device": "npu",
           "kv_role": "kv_consumer",
           "kv_port": "30001",
           "engine_id": "0",
           "kv_connector_extra_config": {}
         }
       }
     }
   }
   ```

   `env.json`（可直接复制，无需修改）：

   ```json
   {
     "version": "2.0.0",
     "motor_common_env": {
       "CANN_INSTALL_PATH": "/usr/local/Ascend",
       "MOTOR_LOG_ROOT_PATH": "/root/ascend/log"
     },
     "motor_controller_env": {},
     "motor_coordinator_env": {},
     "motor_engine_prefill_env": {
       "HCCL_BUFFSIZE": 200,
       "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
       "HCCL_OP_EXPANSION_MODE": "AIV",
       "OMP_PROC_BIND": "false",
       "OMP_NUM_THREADS": 100,
       "ASCEND_BUFFER_POOL": "0:0"
     },
     "motor_engine_decode_env": {
       "HCCL_BUFFSIZE": 200,
       "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
       "HCCL_OP_EXPANSION_MODE": "AIV",
       "OMP_PROC_BIND": "false",
       "OMP_NUM_THREADS": 100,
       "ASCEND_BUFFER_POOL": "0:0"
     },
     "motor_kv_cache_store_env": {},
     "motor_kv_conductor_env": {}
   }
   ```

   换更大模型时，使用[常用模型典配](https://gitcode.com/Ascend/MindIE-Motor/blob/master/README.md#常用模型)，将对应目录的配置复制到 `./config`，再补上 `deploy_mode: "single_container"` 及上文已错开的端口即可。

5. 启动服务。

   先确认本机业务网 IP 和网卡名（不要使用 `127.0.0.1`）：

   ```bash
   ip -4 route get 8.8.8.8
   ```

   输出中 `src` 后为 `--pod-ip`，`dev` 后为 `--nic-name`。例如 `src x.x.x.x`、`dev eth0`。

   在宿主机执行：

   ```bash
   cd /home/examples/deployer
   python3 docker_deploy.py --config_dir /home/examples/config \
     --container-name motor-single --devices 0,1 \
     --pod-ip <本机IP地址> --nic-name <本机主网卡名称>
   ```

   脚本创建容器并在后台启动各组件。终端显示启动日志路径、各组件的 PID、进程状态和日志路径。`--devices` 须覆盖 Prefill 与 Decode 使用的卡；本示例各用 1 张卡，因此填写 `0,1`。不填则挂载该机型模板中的全部卡。

   | 参数 | 说明 |
   | :--- | :--- |
   | `--config_dir` | `user_config.json` 和 `env.json` 所在目录。 |
   | `--container-name` | 容器名，可自定义。 |
   | `--devices` | 本容器挂载的 NPU 卡号，如 `0,1`。 |
   | `--pod-ip` | 本机业务网 IPv4，不能是回环地址。 |
   | `--nic-name` | 对应 `--pod-ip` 的网卡名。 |

6. 验证推理。

   服务就绪后，使用以下命令发送推理请求。

   以下 HTTP 示例适用于推理 TLS 关闭的隔离测试环境。启用推理 TLS 时，请使用与服务证书匹配的 HTTPS 地址，并在 `curl` 命令中使用 `--cacert` 指定 CA 证书。

   ```bash
   # 将 <coordinator_node_ip> 替换为 Coordinator 所在节点的 IP 地址。
   # 将 <served_model_name> 替换为 user_config.json 中 served_model_name 字段的值。
   # Coordinator 的默认推理端口为 1025。如已修改配置，请将 1025 替换为 coordinator_api_infer_port 的实际值。
   curl -X POST "http://<coordinator_node_ip>:1025/v1/chat/completions" \
     -H "Content-Type: application/json" \
     -d '{
       "model": "<served_model_name>",
       "messages": [{"role": "user", "content": "who are you?"}],
       "max_tokens": 36,
       "stream": true
     }'
   ```

   若返回以下内容，则表示服务尚未就绪，可稍后重试。

   ```output
   {"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
   ```

## 停止、再次部署与日志

关闭终端或按 **Ctrl+C** 不会停止后台组件。若已退出容器，请在宿主机执行 `docker exec -it motor-single bash` 重新进入容器。

在容器内查看组件状态和日志，或按原配置单独重启一个实例。以下以第一个 Prefill 实例 `p0` 为例。

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py logs p0 -f
```

按 **Ctrl+C** 结束日志跟踪。`logs` 显示组件控制台输出，原生引擎日志目录见 `status`。`RUNNING` 仅表示进程存活，服务是否就绪请用上面的推理请求验证。详见[日志与诊断文件目录](./maintenance/log_directory.md)。

- 沿用原配置时，执行 `python3 management.py restart p0` 重启单个实例，省略实例名则重启全部组件。
- 修改模型服务名、最大序列长度、推理端口或 P/D 环境变量时，先执行 `python3 management.py stop` 停止全部组件，容器仍保持运行。更新配置后，在容器内执行以下命令重新部署。仍有组件或残留引擎运行时，部署脚本会拒绝重新分配端口。

```bash
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start \
  --container-name motor-single --pod-ip <本机IP地址> --nic-name <本机主网卡名称>
```

更换镜像、挂载目录或设备时，请在宿主机重新创建容器。详见[组件管理与重复部署](./deployment/docker/single_container.md#组件管理与重复部署)。

## 接下来做什么

- **换模型**：使用[常用模型典配](https://gitcode.com/Ascend/MindIE-Motor/blob/master/README.md#常用模型)，或按[配置自动生成指导](https://gitcode.com/Ascend/MindIE-Motor/blob/master/model_configs/vllm/models/README.md)从 vLLM Ascend 脚本转换。
- **打开能力**：在同一份配置上叠加 [KV Cache亲和性调度](./features/inference_scheduling/kvcache_affinity.md)、[KV池化](./features/inference_scheduling/kv_cache_store/README.md) 等，单容器部署会自动生效。
- **多容器 / 多机**：见[基于Docker的多容器PD分离服务部署](./deployment/docker/host/pd_disaggregation_deployment.md)。
- **生产环境**：见[K8s PD分离部署](./deployment/README.md#k8s-pd-disaggregation)。
