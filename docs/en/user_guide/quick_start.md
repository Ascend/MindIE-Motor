# Quick Start

With one Ascend server and one Docker image, you can start a PD disaggregation inference service and obtain an OpenAI-compatible Chat Completions API.

This document uses **an Atlas 800I A2, Qwen3-8B, and one Prefill instance and one Decode instance** as an example.

>[!NOTE] Note
>For complete single-container instructions, see [Docker-based Single-Container Service Deployment](./deployment/docker/single_container.md). For multi-machine or production environments, use [K8s PD Disaggregation Deployment](./deployment/README.md#k8s-pd-disaggregation) or [Docker-based Multi-Container PD Disaggregation Service Deployment](./deployment/docker/host/pd_disaggregation_deployment.md). For the PD disaggregation principle, see [PD Disaggregation](./features/inference_scheduling/pd_disaggregation.md).

## Environment Requirements

- A server with [Ascend HDK](https://support.huawei.com/enterprise/en/ascend-computing/ascend-hdk-pid-252764743?category=installation-upgrade&subcategory=software-deployment-guide), Docker (18.x.x or later), and Python (3.11 or later) installed.
- Atlas 800I A2s, Atlas 800I A3s, and Ascend 950PR&950DT products are supported. Prefill and Decode must run on the same machine. Ascend 950PR products and Ascend 950DT products cannot be used in a mixed network.

## Procedure

1. Prepare the image.

   Choose either of the following methods:

   - **Official image (recommended)**: Open the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), search for `motor`, open the `mindie-motor` card, go to the image download page, and download the image for your device model.
   - **Custom-built image**: See [Preparing the MindIE Motor Image](./maintenance/build_motor_image_from_vllm_ascend.md).

   Load and verify the image:

   ```bash
   docker load -i xxxx.tar
   docker images
   ```

   Note down the image name or image ID and enter it as `image_name` in step 4.

2. Prepare the model weights.

   Place the Qwen3-8B weights in a server directory (for example, `/mnt/weight/qwen3_8B`). Grant permissions to the directory containing the weight files:

   ```bash
   chmod -R 755 /mnt/weight
   ```

3. Prepare the deployment scripts.

   Copy the scripts from the official complete image to `/home/examples`:

   ```bash
   IMAGE="<image name or image ID>"

   cid=$(docker create "$IMAGE")
   docker cp "$cid:/tmp/motor/examples" /home/examples
   docker rm "$cid"
   ```

   If you have cloned the code repository, you can also use the `examples` directory in the repository directly or create a symbolic link to `/home/examples`.

4. Configure the deployment.

   ```bash
   cd /home/examples
   mkdir -p ./config
   ```

   Save the following two files as `/home/examples/config/user_config.json` and `/home/examples/config/env.json`. In `user_config.json`, change only the fields listed in the following table and leave all other fields unchanged. For field descriptions, see [Full Parameter Description of the user_config.json Configuration File](./configuration/config_reference.md). For a template for the same scenario, see `model_configs/vllm/single_container/` in the code repository.

   | Field | Description |
   | :--- | :--- |
   | `image_name` | Required. The image name or ID shown by `docker images` in step 1. |
   | `hardware_type` | <ul><li>Atlas 800I A2: `800I_A2`</li><li>Atlas 800I A3: `800I_A3`</li><li>Ascend 950PR&950DT products: `Ascend950`</li></ul> |
   | `weight_mount_path` | Host directory containing the weights, for example `/mnt/weight/qwen3_8B`. |
   | `model` | Host directory containing the weights, for example `/mnt/weight/qwen3_8B`. It must be the same path as `weight_mount_path`. The `model` values in `motor_engine_prefill_config` and `motor_engine_decode_config` must be the same. |
   | `served_model_name` | Model name used in inference requests. It must be the same for Prefill and Decode. |

   `deploy_mode` must be `single_container`. The management plane and inference processes share the host network. The ports in the configuration are already offset from each other; do not change them to conflicting values.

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

   To use a larger model, see [Recommended Configurations for Common Models](https://gitcode.com/Ascend/MindIE-Motor/blob/master/README.md#常用模型), copy the configuration in the corresponding directory to `./config`, and then add `deploy_mode: "single_container"` and the offset ports described above.

5. Start the service.

   First, check the service network IP address and NIC name of the host (do not use `127.0.0.1`):

   ```bash
   ip -4 route get 8.8.8.8
   ```

   In the output, the value after `src` is `--pod-ip`, and the value after `dev` is `--nic-name`. For example, `src x.x.x.x` and `dev eth0`.

   Run the following command on the host:

   ```bash
   cd /home/examples/deployer
   python3 docker_deploy.py --config_dir /home/examples/config \
     --container-name motor-single --devices 0,1 \
     --pod-ip <node IP address> --nic-name <node primary NIC name>
   ```

   The script creates the container, enters the container, and starts the service, with logs continuously printed to the terminal. `--devices` must cover the NPUs used by Prefill and Decode. In this example, one NPU is used for each, so enter `0,1`. If this parameter is not specified, all NPUs in the template for the device model are mounted.

   | Parameter | Description |
   | :--- | :--- |
   | `--config_dir` | Directory containing `user_config.json` and `env.json`. |
   | `--container-name` | Container name. You can customize it. |
   | `--devices` | NPU IDs mounted to this container, for example `0,1`. |
   | `--pod-ip` | Host service-network IPv4 address. It cannot be a loopback address. |
   | `--nic-name` | NIC name corresponding to `--pod-ip`. |

6. Verify inference.

   After the service is ready, send an inference request using the following command.

   The following HTTP example applies to an isolated test environment where inference TLS is disabled. When inference TLS is enabled, use an HTTPS address that matches the service certificate and specify the CA certificate with `--cacert` in the `curl` command.

   ```bash
   # Replace <coordinator_node_ip> with the IP address of the node where Coordinator runs. You can find it in the "Node IP" field at the end of the deployment log.
   # Replace <served_model_name> with the value of the served_model_name field in user_config.json.
   # The default inference port of Coordinator is 1025. If you entered y after the port conflict prompt during deployment, replace 1025 with the Coordinator inference port displayed at the end of the deployment log.
   curl -X POST "http://<coordinator_node_ip>:1025/v1/chat/completions" \
     -H "Content-Type: application/json" \
     -d '{
       "model": "<served_model_name>",
       "messages": [{"role": "user", "content": "who are you?"}],
       "max_tokens": 36,
       "stream": true
     }'
   ```

   If the following response is returned, the service is not ready yet. Retry later.

   ```output
   {"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
   ```

## Stop, Redeploy, and Logs

Press **Ctrl+C** in the terminal where the service was started to stop the service. The container does not exit:

```output
The service in the container has been stopped. You can run the following command to deploy the service again.
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start --container-name motor-single --pod-ip <node IP address> --nic-name <node primary NIC name>
Log file: examples/motor_workspace/motor-single/single/log/docker-single-<timestamp>.log
```

You can directly copy the command in the message to start the service again. After changing the model service name, maximum sequence length, inference port, or P/D process environment variables, run `--start` inside the original container for the changes to take effect. To change the image, mount directories, or devices, return to the host and re-create the container.

- The real-time output in the startup window is the main log for this deployment.
- Log path on disk: `/home/examples/motor_workspace/motor-single/single/log/`.
- The component log directory is specified by `MOTOR_LOG_ROOT_PATH` in `env.json`. The default is `/root/ascend/log` (inside the container). For details, see [Log and Diagnostic File Directories](./maintenance/log_directory.md).

## What's Next

- **Change the model**: Use [Recommended Configurations for Common Models](https://gitcode.com/Ascend/MindIE-Motor/blob/master/README.md#常用模型), or convert from a vLLM Ascend script by following [Configuration Generation Guide](https://gitcode.com/Ascend/MindIE-Motor/blob/master/model_configs/vllm/models/README.md).
- **Enable features**: Add [KV Cache Affinity Scheduling](./features/inference_scheduling/kvcache_affinity.md), [KV Cache Store](./features/inference_scheduling/kv_cache_store/README.md), and other features to the same configuration. They take effect automatically in single-container deployment.
- **Multiple containers / multiple machines**: See [Docker-based Multi-Container PD Disaggregation Service Deployment](./deployment/docker/host/pd_disaggregation_deployment.md).
- **Production environment**: See [K8s PD Disaggregation Deployment](./deployment/README.md#k8s-pd-disaggregation).
