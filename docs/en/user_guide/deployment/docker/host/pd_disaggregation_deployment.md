# Multi-Container PD-Disaggregated Service Deployment Based on Docker

This document guides users through deploying the PD-disaggregated service based on Docker components. The user **runs a single command on the host to create a container and deploy the service**, but the container lifecycle must be managed manually by the user.

For the Ascend 950PR&950DT products, Docker deployment maps physical NPUs and the common communication devices listed in the template through `--devices`. When `--devices` is omitted, all cards in the template of the device model are mapped. NodeManager reports ownership by physical card, and the inference process uses the logical card numbers inside the container. After permissions or card allocation is adjusted, the test container must be rebuilt to verify NPU initialization, link establishment of the selected protocol, and P/D KV transfer before service traffic is switched in.

When a container of the Ascend 950PR&950DT products is started through `--start --devices`, the order of the card number list determines the card allocation of each engine endpoint. Within each endpoint, cards are started and registered in ascending order of card numbers to comply with the device filtering requirements of CANN.

## Preparing the Image

Obtain the image in either of the following ways:

- Method 1: Download the official complete MindIE Motor image

  Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the mindie-motor card, and on the Image Download tab, download the corresponding MindIE Motor image according to the device model.

- Method 2: Install MindIE Motor in an existing image

  The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Installing MindIE Motor Based on an Existing Image](../../../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).

After obtaining the image, run the following command to **load the image to each server**:

   ```bash
   docker load -i xxxx.tar
   ```

## Preparing the Service Startup Script

On any server, perform the following operations:

1. Obtain the startup script.

   Run the following commands to copy the `examples` directory from inside the image to the host (using the /home/examples path as an example):

   ```bash
   # Enter the image name loaded in the preceding step
   IMAGE="<*image name or image ID*>"
   # Create a temporary container and record the container ID
   cid=$(docker create "$IMAGE")
   # Copy the examples folder to the host
   docker cp "$cid:/tmp/motor/examples" /home/examples
   # Delete the temporary container
   docker rm "$cid"
   ```

2. Prepare the configuration file.

      MindIE Motor provides [PD-disaggregated configuration examples](../../../../../../model_configs/vllm/models/README.md) for common models (such as DeepSeek-V4-Flash, DeepSeek-V4-Pro, and GLM-5.1). Select a configuration example based on the model and server type, and **copy the configuration files to the /home/examples/config directory**.

      <table>
        <tr><th style="font-size:18px" align="center" colspan="4">Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2 inference server</th>
          <th align="center">Atlas 800I A3 SuperPoD server</th>
          <th align="center">Ascend 950PR&950DT products</th>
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

      For models without a typical configuration provided, see the [MindIE Motor configuration auto-generation guide](../../../../../../model_configs/vllm/models/README.md) to automatically generate the configuration files `user_config.json` and `env.json`.

3. Save the configuration file.

   Go to the examples directory, paste user_config.json and env.json from the selected model directory into the ./config directory, and then modify and save them:

   ```bash
   cd /home/examples
   mkdir -p ./config
   # Paste user_config.json and env.json from the selected model directory into the ./config directory
   vim ./config/user_config.json
   vim ./config/env.json
   ```

     >[!NOTE] Note
     >The preceding Motor configuration provides only one feasible model sharding example. **Users can adjust the model partitioning strategy based on actual conditions** by focusing on the parameters in the following table, but the following formula constraints must be met:
     >
     > - **Number of NPU cards requested by a single P instance** = `single_p_instance_pod_num` × `p_pod_npu_num`
     > - **Number of NPU cards required to run a single P instance** = `data_parallel_size` × `tensor_parallel_size` × `pipeline_parallel_size`
     >
     > The number of NPU cards required to run a single D instance is also calculated using the preceding formulas, with the parameters in the formulas taking the configuration values of that D instance. When the PCP parallel degree is greater than `1`, multiply the calculation result of the preceding formulas by the PCP parallel degree of the instance (`prefill_context_parallel_size`). DCP does not require additional cards. When PCP is disabled, DCP reuses the cards in the TP group, and the TP parallel degree must be an integer multiple of the DCP parallel degree. When PCP and DCP are both enabled, see the related description of the inference engine for the specific configuration constraints. The number of NPU cards requested by each instance must be greater than or equal to the number of cards required by that instance.

      | Configuration Item | Value Type | Value Range | Configuration Description |
      | --- | --- | --- | --- |
      | p_instances_num | int | ≥1 | Number of Prefill instances. |
      | d_instances_num | int | ≥1 | Number of Decode instances. |
      | single_p_instance_pod_num | int | ≥1 | Number of Pods into which 1 P instance is split.|
      | single_d_instance_pod_num | int | ≥1 | Number of Pods into which 1 D instance is split. |
      | p_pod_npu_num | int | ≥1, up to 16 cards per Pod | Number of NPU cards used by each P Pod. |
      | d_pod_npu_num | int | ≥1, up to 16 cards per Pod | Number of NPU cards used by each D Pod. |
      | data_parallel_size | int | ≥1 | Data parallel (DP) size. |
      | tensor_parallel_size | int | ≥1 | Tensor parallel (TP) size. |
      | pipeline_parallel_size | int | ≥1 | Pipeline parallel (PP) size. |
      | prefill_context_parallel_size | int | ≥1 | Prefill context parallel degree (PCP). |
      | decode_context_parallel_size | int | ≥1 | Decode context parallel degree (DCP). |

   **NOTE**: To enable Render, KV Cache affinity scheduling, or KV pooling, complete the configuration according to the corresponding feature documents and ensure that deployment requirements such as images and ports are met. The deployment script starts the corresponding components based on the configuration.

   - Render: [Render tokenization deployment](../../../../../zh/user_guide/features/inference_scheduling/render.md)
   - KV affinity: [KV Cache affinity scheduling](../../../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md)
   - KV pooling: [KV pooling capability](../../../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md)

4. <a id="step0003"></a>Synchronize the startup script configuration.

    Copy the entire /home/examples directory **to the same path on all servers**.

## Starting the Service

1. Obtain the service startup command.

    Run the following command:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands
    ```

    The output is as follows (one management container, 2 P instances, and 2 D instances):

    ```output
    Four servers are expected to be used.

    Server 1: management plane (the Coordinator, Controller, Render, KV Conductor, kv_store, and other components are deployed in the same container)
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-ctrl \
      --role management \
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>"

    Server 1: Prefill p0
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p0 \
      --role prefill \
      --instance-name p0 \
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>" \
      --coordinator-ip "<*server 1 IP*>" \
      --controller-ip "<*server 1 IP*>"

    Server 2: Prefill p1
    ...

    Server 3: Decode d0
    ...

    Server 4: Decode d1
    ...
    ```

    If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, restart the service according to the start/stop method of the component. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../../troubleshooting_guide.md).

2. Run the service startup command.

    **Modify the preceding startup commands** according to the following rules and **run the service startup command on the host of each server**.

    | Parameter | Description |
    | :--- | :--- |
    | --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `src` field is the `--pod-ip` value. |
    | --nic-name | Name of the primary NIC of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `dev` field is the `--nic-name` value. |
    | --coordinator-ip/--controller-ip | IP address of the server where the management plane container is located. |

    [Optional] If you need to **deploy multiple inference containers on one server**, see [Deploying Multiple Inference Containers on the Same Server](#deploying-multiple-inference-containers-on-the-same-server) to deploy the service.

---

## Inference Verification

Send the following inference request **on the server where the management service is deployed** to verify inference:

```bash
curl -X POST http://<*IP address of the server where the Coordinator management service is deployed*>:1025/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<*model name, which must be consistent with the configuration in the user_config.json file*>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

If the following content is returned, the service is not ready yet. Retry later.

```output
{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

## Terminating the Service and Redeploying

After the **management plane container** is started, component PIDs, process statuses, and log paths are displayed. You can run the following commands in any terminal of the same container.

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py show coordinator
python3 management.py logs coordinator -n 100 -f
python3 management.py stop coordinator
python3 management.py start coordinator
python3 management.py restart coordinator
```

The component names available in the management plane container include `coordinator`, `controller`, `render`, `kv-store`, and `kv-conductor`, subject to the `status` output. The independently deployed CCAE Reporter uses the component name `ccae-reporter` in its own container. If a component name is omitted, all registered components are operated on. Pressing `Ctrl+C` only exits log tracking. When a component exits, no notification is sent and no automatic restart is performed, and `status` only checks whether the process is alive.

`start` and `restart` reuse the startup command, working directory, and environment variables saved during deployment. The environment snapshot is stored in `/usr/local/Ascend/Motor/conf/mgmt/` in the container and may contain sensitive information. Do not share it.

Before running the management plane deployment command again, run `python3 management.py stop` in the management plane container to stop all registered components in that container. As long as any component is still running, `docker_deploy.py --start` refuses to redeploy.

The NodeManager and engine in the **engine container** run in the background. After startup, the terminal displays the log path and returns to the command line. Pressing `Ctrl+C` or exiting the `docker exec` session does not stop the service. In the corresponding container, manage instances using the name specified by `--instance-name`, for example:

```bash
python3 /home/examples/deployer/management.py status
python3 /home/examples/deployer/management.py logs p0 -f
python3 /home/examples/deployer/management.py stop p0
python3 /home/examples/deployer/management.py start p0
```

Press `Ctrl+C` to exit log tracking. When redeploying an engine, stop the instance with the same name first. Other instances in the same container can continue running only when both parties have specified non-overlapping devices through `--devices`. Multi-container deployment still relies on the Controller's heartbeat timeout to clean up old instances. After an immediate restart, it may take about 5 minutes before re-registration.

## Tuning Guide

### How to Adjust Container Mounting

The deployment script automatically creates containers for users, and the containers automatically mount the user's service startup script and the weight file path. To customize the container creation command, manually adjust the docker-run template in the `examples/deployer/lib/constant.py` file.

### Deploying Multiple Inference Containers on the Same Server

Record the output of `--show-commands` in [Starting the Service](#starting-the-service) and modify it as follows. The following uses deploying 2 Prefill and 2 Decode containers on one 8-card server as an example. Each instance uses 1 container and 2 cards, and the card numbers are `0,1`, `2,3`, `4,5`, and `6,7` in sequence.

1. Management plane startup command.

    No modification is required. Run it as displayed in the output.

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-ctrl \
      --role management \
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>"
    ```

2. Prefill inference container startup command.

    Add the following five parameters:

   - --devices: card numbers used by this container, which cannot overlap on the same server.
   - --node-manager-port: NodeManager port, staggered on the same server, for example, 4026 and 4126.
   - --data-parallel-rpc-port: data parallel RPC port, staggered on the same server, for example, 9000 and 9100.
   - --base-port: starting port of the engine endpoint, which also occupies a subsequent range of ports. Stagger them on the same server, for example, 10000 and 11000.
   - --kv-port: starting port of KV transfer, which also occupies a subsequent range of ports. Stagger them on the same server, for example, 21000 and 22000.

    `motor-p0`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-p0 \
      --role prefill \
      --instance-name p0 \
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>" \
      --coordinator-ip "<*server 1 IP*>" \
      --controller-ip "<*server 1 IP*>" \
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
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>" \
      --coordinator-ip "<*server 1 IP*>" \
      --controller-ip "<*server 1 IP*>" \
      --devices 2,3  \
      --node-manager-port 4126  \
      --data-parallel-rpc-port 9100  \
      --base-port 11000  \
      --kv-port 22000
    ```

3. Decode inference container startup command.

    Add the following five parameters:

   - --devices: card numbers used by this container, which cannot overlap on the same server.
   - --node-manager-port: NodeManager port, staggered on the same server, for example, 4226 and 4326.
   - --data-parallel-rpc-port: data parallel RPC port, staggered on the same server, for example, 9200 and 9300.
   - --base-port: starting port of the engine endpoint, which also occupies a subsequent range of ports. Stagger them on the same server, for example, 14000 and 13000.
   - --kv-port: starting port of KV transfer, which also occupies a subsequent range of ports. Stagger them on the same server, for example, 23000 and 24000.

    `motor-d0`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-d0 \
      --role decode \
      --instance-name d0 \
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>" \
      --coordinator-ip "<*server 1 IP*>" \
      --controller-ip "<*server 1 IP*>" \
      --devices 4,5  \
      --node-manager-port 4226  \
      --data-parallel-rpc-port 9200  \
      --base-port 14000  \
      --kv-port 23000
    ```

    `motor-d1`:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py \
      --config_dir /home/examples/config \
      --container-name motor-d1 \
      --role decode \
      --instance-name d1 \
      --pod-ip "<*local IP of this server*>" \
      --nic-name "<*local NIC of this server*>" \
      --coordinator-ip "<*server 1 IP*>" \
      --controller-ip "<*server 1 IP*>" \
      --devices 6,7  \
      --node-manager-port 4326  \
      --data-parallel-rpc-port 9300  \
      --base-port 13000  \
      --kv-port 24000
    ```
