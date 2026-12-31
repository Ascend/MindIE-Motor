# Quick Start

One Ascend server and one Docker image are all you need to start a Prefill/Decode disaggregated inference service and obtain an OpenAI-compatible Chat Completions interface.

This document uses the **Atlas 800I A2 inference server, Qwen3-8B, and 1 Prefill/1 Decode instance** as an example.

>[!NOTE] Note
>For the complete single-container description, see [Single-Container Service Deployment Based on Docker](./deployment/docker/single_container.md). For multi-machine or production environments, use [K8s PD-Disaggregated Deployment](./deployment/README.md#k8s-pd-disaggregation) or [Docker Multi-Container PD Disaggregation](./deployment/docker/host/pd_disaggregation_deployment.md). For the PD disaggregation principle, see [PD Disaggregation Description](../../zh/user_guide/features/inference_scheduling/pd_disaggregation.md).

## Environment Requirements

- One server with [Ascend HDK](https://support.huawei.com/enterprise/zh/ascend-computing/ascend-hdk-pid-252764743?category=installation-upgrade&subcategory=software-deployment-guide), Docker (≥18.x.x), and Python (≥ 3.11) installed.
- The Atlas 800I A2 inference server, Atlas 800I A3 SuperPoD server, and Ascend 950PR&950DT products are supported. Prefill and Decode must be on the same machine. Networking that mixes Ascend 950PR products and Ascend 950DT products is not supported.

## Operation Steps

1. Prepare the image.

   Choose either method:

   - **Official image (recommended)**: open the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), search for `motor`, enter the `mindie-motor` card, go to the image download page, and download by device model.
   - **Self-built image**: see [Preparing a MindIE Motor Image](../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).

   Load and confirm:

   ```bash
   docker load -i xxxx.tar
   docker images
   ```

   Note the image name or image ID, which will be entered in `image_name` in step 4.

2. Prepare the model weights.

   Place the Qwen3-8B weights in a server directory (example: `/mnt/weight/qwen3_8B`). Grant permissions to the directory where the weight files are located:

   ```bash
   chmod -R 755 /mnt/weight
   ```

3. Prepare the deployment script.

   Copy the script out of the official complete image to `/home/examples`. Before execution, replace the *&lt;image name or image ID&gt;* placeholder of `IMAGE` with the actual image name or image ID, keeping the double quotes.

   ```bash
   IMAGE="<*image name or image ID*>"

   cid=$(docker create "$IMAGE")
   docker cp "$cid:/tmp/motor/examples" /home/examples
   docker rm "$cid"
   ```

   If you have cloned the code repository, you can also directly use the `examples` directory in the repository, or create a soft link to `/home/examples`.

4. Fill in the configuration.

   ```bash
   cd /home/examples
   mkdir -p ./config
   ```

   Save the following two files as `/home/examples/config/user_config.json` and `/home/examples/config/env.json`. For `user_config.json`, change only the fields in the following table and keep the others unchanged. For field descriptions, see [user_config.json Configuration File Complete Parameter Description](../../zh/user_guide/configuration/config_reference.md). For same-scenario templates, see `model_configs/vllm/single_container/` in the code repository.

   | Field | Filling Instructions |
   | :--- | :--- |
   | `image_name` | Must be changed. The image name or ID from `docker images` in step 1. |
   | `hardware_type` | <ul><li>Atlas 800I A2 inference server: `800I_A2`</li><li>Atlas 800I A3 SuperPoD server: `800I_A3`</li><li>Ascend 950PR&950DT products: `Ascend950`</li></ul> |
   | `weight_mount_path` | Host weight directory, for example, `/mnt/weight/qwen3_8B`. |
   | `model` | Host weight directory, for example, `/mnt/weight/qwen3_8B`. Must be the same path as `weight_mount_path`; the `model` in `motor_engine_prefill_config` and `motor_engine_decode_config` must be the same. |
   | `served_model_name` | The `model` name in inference requests; Prefill and Decode must be the same. |

   `deploy_mode` must be `single_container`. The management plane and inference processes share the host network. The ports in the configuration have been staggered; do not change them to conflict with each other.

   `user_config.json`:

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

   `env.json` (can be copied directly without modification):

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

   To switch to a larger model, use the [common model typical configurations](https://gitcode.com/Ascend/MindIE-Motor/blob/master/README.md#常用模型), copy the configuration of the corresponding directory to `./config`, and then add `deploy_mode: "single_container"` and the staggered ports described above.

5. Start the service.

   First confirm the service network IP and NIC name of the local machine (do not use `127.0.0.1`):

   ```bash
   ip -4 route get 8.8.8.8
   ```

   In the output, the value after `src` is `--pod-ip`, and the value after `dev` is `--nic-name`. For example, `src x.x.x.x`, `dev eth0`.

   Run the following on the host:

   ```bash
   cd /home/examples/deployer
   python3 docker_deploy.py --config_dir /home/examples/config \
     --container-name motor-single --devices 0,1 \
     --pod-ip <*local IP address of this server*> --nic-name <*local primary NIC name of this server*>
   ```

   The script creates the container and starts the components in the background. The terminal displays the startup log path, the PIDs of the components, process statuses, and log paths. `--devices` must cover the cards used by Prefill and Decode; this example uses 1 card each, so `0,1` is entered. If not filled in, all cards in the template of the device model are mounted.

   | Parameter | Description |
   | :--- | :--- |
   | `--config_dir` | Directory where `user_config.json` and `env.json` are located. |
   | `--container-name` | Container name, which can be customized. |
   | `--devices` | NPU card numbers mounted in this container, for example, `0,1`. |
   | `--pod-ip` | Service network IPv4 of the local machine; cannot be the loopback address. |
   | `--nic-name` | NIC name corresponding to `--pod-ip`. |

6. Verify inference.

   After the service is ready, use the following command to send an inference request.

   The following HTTP example applies to an isolated test environment with inference TLS disabled. When inference TLS is enabled, use an HTTPS address matching the service certificate, and specify the CA certificate with `--cacert` in the `curl` command.

   ```bash
   # Replace <coordinator_node_ip> with the IP address of the node where the Coordinator is located.
   # Replace <served_model_name> with the value of the served_model_name field in user_config.json.
   # The default inference port of the Coordinator is 1025. If the configuration has been modified, replace 1025 with the actual value of coordinator_api_infer_port.
   curl -X POST "http://<coordinator_node_ip>:1025/v1/chat/completions" \
     -H "Content-Type: application/json" \
     -d '{
       "model": "<served_model_name>",
       "messages": [{"role": "user", "content": "who are you?"}],
       "max_tokens": 36,
       "stream": true
     }'
   ```

   If the following content is returned, the service is not ready yet. Retry later.

   ```output
   {"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
   ```

## Stopping, Redeploying, and Logs

Closing the terminal or pressing **Ctrl+C** does not stop the background components. If you have exited the container, run `docker exec -it motor-single bash` on the host to enter the container again.

In the container, view the component statuses and logs, or restart a single instance according to the original configuration. The following uses the first Prefill instance `p0` as an example.

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py logs p0 -f
```

Press **Ctrl+C** to end log tracking. `logs` displays the console output of the component, and the native engine log directory is shown by `status`. `RUNNING` only indicates that the process is alive; use the inference request above to verify whether the service is ready. For details, see [Log and Diagnosis File Directory](../../zh/user_guide/maintenance/log_directory.md).

- To reuse the original configuration, run `python3 management.py restart p0` to restart a single instance; omit the instance name to restart all components.
- When modifying the model service name, maximum sequence length, inference port, or P/D environment variables, first run `python3 management.py stop` to stop all components. The container remains running. After updating the configuration, run the following commands in the container to redeploy. When components or residual engines are still running, the deployment script refuses to reallocate ports.

```bash
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start \
  --container-name motor-single --pod-ip <*local IP address of this server*> --nic-name <*local primary NIC name of this server*>
```

When changing the image, mounting directories, or devices, recreate the container on the host. For details, see [Component Management and Redeployment](./deployment/docker/single_container.md#component-management-and-redeployment).

## What to Do Next

- **Switch models**: use the [common model typical configurations](https://gitcode.com/Ascend/MindIE-Motor/blob/master/README.md#常用模型), or convert from vLLM Ascend scripts according to the [configuration auto-generation guide](https://gitcode.com/Ascend/MindIE-Motor/blob/master/model_configs/vllm/models/README.md).
- **Enable capabilities**: add [KV Cache Affinity Scheduling](../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md), [KV Pooling](../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md), and more to the same configuration; single-container deployment applies them automatically.
- **Multi-container / multi-machine**: see [Multi-Container PD-Disaggregated Service Deployment Based on Docker](./deployment/docker/host/pd_disaggregation_deployment.md).
- **Production environment**: see [K8s PD-Disaggregated Deployment](./deployment/README.md#k8s-pd-disaggregation).
