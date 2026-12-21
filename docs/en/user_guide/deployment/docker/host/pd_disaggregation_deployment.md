# Docker-based Multi-Container PD Disaggregation Service Deployment

This document guides users in deploying the PD disaggregation service based on Docker components. The user **executes a single command on the host to create a container and deploy the service**, but the container lifecycle must be managed manually by the user.

For Docker deployment of Ascend 950PR&950DT products, `--devices` maps physical NPUs and the communication devices listed in the template. If `--devices` is omitted, all cards in the template for that model are mapped. NodeManager reports ownership by physical cards, and inference processes use logical card numbers inside the container. After adjusting permissions or card allocation, rebuild the test container to verify NPU initialization, link setup using the selected protocol, and P/D KV transfer before switching to production traffic.

When starting inside an Ascend 950PR&950DT series product container with `--start --devices`, the order of the card list determines the card allocation of each engine endpoint. Within each endpoint, cards are started and registered in ascending order of card number to comply with CANN device filtering requirements.

## Preparing the Image

Obtain the image in either of the following ways:

- Method 1: Downloading the official complete MindIE Motor image

  Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image according to the device model.

- Method 2: Installing MindIE Motor in an existing image

  The base image already has components such as CANN, vLLM, and vLLM Ascend installed. Refer to [Installing MindIE Motor Based on an Existing Image](../../../maintenance/build_motor_image_from_vllm_ascend.md) to additionally install MindIE Motor.

After obtaining the image, use the following command to **load the image to each server**:

   ```bash
   docker load -i xxxx.tar
   ```

## Preparing the Service Startup Script

On any server, perform the following operations:

1. Obtain the startup script.

   Run the following commands to copy the `examples` directory from inside the image to the host (using the `/home/examples` path as an example):

   ```bash
   # Enter the image name loaded in the previous step
   IMAGE="<image name or image ID>"
   # Create a temporary container and record the container ID
   cid=$(docker create "$IMAGE")
   # Copy the examples folder to the host
   docker cp "$cid:/tmp/motor/examples" /home/examples
   # Delete the temporary container
   docker rm "$cid"
   ```

2. Prepare the configuration file.

     MindIE Motor provides [PD disaggregation configuration examples](../../../../../../model_configs_en/vllm/models/README_EN.md) for common models (DeepSeek-V4-Flash, DeepSeek-V4-Pro, GLM-5.1, etc.). Select a configuration example based on the model and server type, and **copy the configuration files to the `/home/examples/config` directory**.

      <table>
        <tr><th style="font-size:18px" align="center" colspan="4">Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2</th>
          <th align="center">Atlas 800I A3</th>
          <th align="center">Ascend 950PR&950DT Series Products</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash </td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td></tr>
        <tr><td>GLM-5.3-Flash </td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td></tr>
        <tr><td>GLM-5.2 </td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td></tr>
        <tr><td>GLM-5.3 </td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td></tr>
        <tr><td>DeepSeek-V4-Flash </td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.1 </td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td></tr>
        <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td></tr>
      </table>

      For models without a typical configuration, refer to the [MindIE Motor Configuration Auto-generation Guide](../../../../../../model_configs_en/vllm/models/README_EN.md) to automatically generate the configuration files `user_config.json` and `env.json`.

3. Save the configuration file.

   Enter the examples directory, paste the user_config.json and env.json from the selected model directory into the ./config directory, modify them, and then save:

   ```bash
   cd /home/examples
   mkdir -p ./config
   # Paste the user_config.json and env.json from the selected model directory into the ./config directory
   vim ./config/user_config.json
   vim ./config/env.json
   ```

     >[!NOTE] Note
     >The preceding Motor configuration provides only one feasible model sharding example. **Users can adjust the model partitioning strategy according to actual conditions** by focusing on the parameters in the following table, but the following formula constraints must be satisfied:
     >
     > - **Number of NPU cards requested by a single P instance** = `single_p_instance_pod_num` × `p_pod_npu_num`
     > - **Number of NPU cards required to run a single P instance** = `data_parallel_size` × `tensor_parallel_size` × `pipeline_parallel_size`
     >
     > The number of NPU cards required to run a single D instance is also calculated using the preceding formula, with the parameters in the formula taking the configuration values of that D instance. The number of NPU cards requested by each P instance or D instance must be greater than or equal to the number of NPU cards required to run that instance.

      | Configuration Item | Value Type | Value Range | Configuration Description |
      | --- | --- | --- | --- |
      | p_instances_num | int | ≥1 | Number of Prefill instances. |
      | d_instances_num | int | ≥1 | Number of Decode instances. |
      | single_p_instance_pod_num | int | ≥1 | Number of Pods into which 1 P instance is split. |
      | single_d_instance_pod_num | int | ≥1 | Number of Pods into which 1 D instance is split. |
      | p_pod_npu_num | int | ≥1, up to 16 cards per Pod | Number of NPU cards used by each P Pod. |
      | d_pod_npu_num | int | ≥1, up to 16 cards per Pod | Number of NPU cards used by each D Pod. |
      | data_parallel_size | int | ≥1 | Data parallel (DP) size. |
      | tensor_parallel_size | int | ≥1 | Tensor parallel (TP) size. |
      | pipeline_parallel_size | int | ≥1 | Pipeline parallel (PP) size. |

4. <a id="step0003"></a>Synchronize the startup script configuration.

    Copy the entire `/home/examples` directory **to the same path on all servers**.

## Starting Service

1. Obtain the service startup command.

    Run the following command:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands
    ```

    The output is as follows (one inference container is deployed on one server). The following example has 2 Prefill and 2 Decode instances, with 1 container and 2 cards per instance:

    ```output
    Four servers are expected to be used.

    Server 1: management plane
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-ctrl \
      --role coordinator,controller \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>"

    Server 1: Prefill p0
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p0 \
      --role prefill \
      --instance-name p0 \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>" \
      --coordinator-ip "<server 1 IP>" \
      --controller-ip "<server 1 IP>"

    Server 2: Prefill p1
    ...

    Server 3: Decode d0
    ...

    Server 4: Decode d1
    ...
    ```

    >[!NOTE] Note
    >
    >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making changes, run `Ctrl+C` in the terminal to stop the service and then restart it. For more details on locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../../troubleshooting_guide.md).
    >- If the render and KV affinity scheduling features are enabled in the user_config.json configuration file, two auxiliary containers, render and kv conductor, are automatically created when the management plane container is started to ensure proper service functions.

2. Execute the service startup command.

    **Modify the preceding startup command** according to the following rules and **execute the service startup command on the host of each server**.

    | Parameter | Description |
    | :--- | :--- |
    | --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `src` field is the `--pod-ip` value. |
    | --nic-name | Name of the primary NIC corresponding to the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `dev` field is the `--nic-name` value. |
    | --coordinator-ip/--controller-ip | IP address of server 1. The management plane is deployed on server 1. |
    | --kv-store-ip | IP address of server 1. When pooling is enabled, kv_store is also deployed on server 1, on the same machine as the management plane. |

    [Optional] If you need to **deploy multiple inference containers on one server**, see [Deploying Multiple Inference Containers on the Same Server](#deploying-multiple-inference-containers-on-the-same-server) to deploy the service.

## Enabling KV Pooling (Optional)

You can skip this section if pooling is not enabled.

After enabling pooling, you also need to deploy a separate kv_store container. After running `--show-commands` in [Starting Service](#starting-service), the output adds a kv_store command with the container name `motor-kvs` on server 1, and the management plane, Prefill, and Decode commands add `--kv-store-ip`. For the pooling configuration in user_config.json, see [KV Pooling Capability](../../../features/inference_scheduling/kv_cache_store/README.md).

## Inference Verification

After the service is ready, use the following command to send an inference request.

The following HTTP example applies to an isolated test environment with inference TLS disabled. When inference TLS is enabled, use an HTTPS address matching the service certificate to access the Coordinator inference port, and use `--cacert` in the `curl` command to specify the CA certificate.

```bash
# Replace <coordinator_node_ip> with the IP address of the node where the Coordinator is located, which can be found in the "Node IP" field at the end of the deployment log.
# Replace <served_model_name> with the value of the served_model_name field in user_config.json.
# The default inference port of the Coordinator is 1025. If you entered y after the port conflict prompt during deployment, replace 1025 with the Coordinator inference port shown at the end of the deployment log.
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

## Terminating and Redeploying the Service

Running `Ctrl+C` in the terminal terminates the service but does not exit the container. After the service is terminated, the following prompt is displayed to facilitate redeployment.

```output
The service in the container has been terminated. You can run the following command to redeploy the service.
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start --container-name motor-ctrl --role coordinator,controller --pod-ip <local IP address> --nic-name <local primary NIC name>
Running log: examples/motor_workspace/motor-ctrl/ctrl/log/docker-coordinator-controller-<timestamp>.log
```

## Tuning Guide

### How to Adjust Container Mounts

The deployment script automatically creates containers for the user, and the containers automatically mount the paths of the user's service startup script and weight files. To customize the container creation command, you can manually adjust the docker-run template in the `examples/deployer/lib/constant.py` file.

### Deploying Multiple Inference Containers on the Same Server

Record the echo output of `--show-commands` in [Starting Service](#starting-service), and modify it as follows. The following example deploys 2 Prefill and 2 Decode instances on one 8-card server. Each instance occupies 1 container and 2 cards, with card numbers `0,1`, `2,3`, `4,5`, and `6,7` in sequence.

1. Management plane startup command.

    No modification is required. Execute it according to the echo output.

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-ctrl \
      --role coordinator,controller \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>"
    ```

2. kv_store startup command.

    When pooling is not enabled, this command does not appear in the echo output. After pooling is enabled, no modification is required. Execute it according to the echo output.

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-kvs \
      --role kv_store \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>" \
      --coordinator-ip "<local IP>" \
      --controller-ip "<local IP>"
    ```

    When KV affinity is enabled, you do not need to start `motor-kvc` separately; deploying the management plane starts it at the same time.

3. Prefill inference container startup command.

    Add the following five parameters:

   - --devices: Card numbers used by this container. Must not overlap on the same server.
   - --node-manager-port: NodeManager port. Stagger on the same server, for example, 4026 and 4126.
   - --data-parallel-rpc-port: Data parallel RPC port. Stagger on the same server, for example, 9000 and 9100.
   - --base-port: Engine endpoint starting port, which will occupy a subsequent range of ports. Stagger on the same server, for example, 10000 and 11000.
   - --kv-port: KV transfer starting port, which will occupy a subsequent range of ports. Stagger on the same server, for example, 21000 and 22000.

    `motor-p0`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p0 \
      --role prefill \
      --instance-name p0 \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>" \
      --coordinator-ip "<server 1 IP>" \
      --controller-ip "<server 1 IP>" \
      --devices 0,1  \
      --node-manager-port 4026  \
      --data-parallel-rpc-port 9000  \
      --base-port 10000  \
      --kv-port 21000
    ```

    `motor-p1`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p1 \
      --role prefill \
      --instance-name p1 \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>" \
      --coordinator-ip "<server 1 IP>" \
      --controller-ip "<server 1 IP>" \
      --devices 2,3  \
      --node-manager-port 4126  \
      --data-parallel-rpc-port 9100  \
      --base-port 11000  \
      --kv-port 22000
    ```

4. Decode inference container startup command.

    Add the following five parameters:

   - --devices: Card numbers used by this container. Must not overlap on the same server.
   - --node-manager-port: NodeManager port. Stagger on the same server, for example, 4226 and 4326.
   - --data-parallel-rpc-port: Data parallel RPC port. Stagger on the same server, for example, 9200 and 9300.
   - --base-port: Engine endpoint starting port, which will occupy a subsequent range of ports. Stagger on the same server, for example, 12000 and 13000.
   - --kv-port: KV transfer starting port, which will occupy a subsequent range of ports. Stagger on the same server, for example, 23000 and 24000.

    `motor-d0`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-d0 \
      --role decode \
      --instance-name d0 \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>" \
      --coordinator-ip "<server 1 IP>" \
      --controller-ip "<server 1 IP>" \
      --devices 4,5  \
      --node-manager-port 4226  \
      --data-parallel-rpc-port 9200  \
      --base-port 12000  \
      --kv-port 23000
    ```

    `motor-d1`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-d1 \
      --role decode \
      --instance-name d1 \
      --pod-ip "<local IP>" \
      --nic-name "<local NIC>" \
      --coordinator-ip "<server 1 IP>" \
      --controller-ip "<server 1 IP>" \
      --devices 6,7  \
      --node-manager-port 4326  \
      --data-parallel-rpc-port 9300  \
      --base-port 13000  \
      --kv-port 24000
    ```
