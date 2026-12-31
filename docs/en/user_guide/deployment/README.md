# Deployment Methods

The following deployment solutions are recommended. Both solutions **can obtain performance benefits based on the excellent scheduling algorithm of Motor**:

1. K8s deployment

    Recommended for users who **already have a K8s environment and have strong requirements for high-level reliability**.

    [PD-Disaggregated Service Deployment Based on the K8s Platform (vLLM)](#k8s-pd-disaggregation)

    [PD-Disaggregated Service Deployment Based on the K8s Platform (SGLang)](#k8s-pd-disaggregation-sglang)

2. Docker-only deployment

    Recommended for users who **do not have a K8s deployment environment**. When active/standby Controller and Coordinator are required, configure ETCD and candidate instances according to [Docker-only Active/Standby Deployment](docker/ha.md), and deploy the replicas separately.

    [PD-Disaggregated Service Deployment Based on Docker (vLLM)](#docker-pd-disaggregation)

In addition to the recommended solutions, Motor also provides deployment solutions such as PD colocation, cloud platform deployment, and Slurm pipelines. For details, see [**Full Deployment Solutions**](#all-deployments).

<a id="k8s-pd-disaggregation"></a>

## PD-Disaggregated Service Deployment Based on the K8s Platform (vLLM)

This document aims to guide developers through PD-disaggregated deployment in a Kubernetes environment based on the MindIE Motor vLLM inference engine, and provides practical guidance on production environment configuration optimization.

### Prerequisites

1. All servers have completed [environment preparation](../environment_preparation.md).

2. Prepare images.

    Obtain images in either of the following ways and load them to all nodes of the K8s cluster:

    - Method 1: Download the official complete MindIE Motor image

        Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the mindie-motor card, and on the Image Download tab, download the corresponding MindIE Motor image according to the device model.

    - Method 2: Install MindIE Motor in an existing image

        The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Building a MindIE Motor Image Yourself](../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md#自行制作mindie-motor镜像).

    After obtaining the image, run the following command to load the image to the server:

    ```bash
    docker load -i xxxx.tar
    ```

    After the image is imported, run the following command to check whether the Docker image exists:

      ```bash
      docker images
      ```

3. Prepare the service startup script.

    Upload the examples directory to the master node of the K8s cluster. The examples directory can be obtained in either of the following two ways:

    - Method 1: Download the official complete MindIE Motor image

        The path inside the image is `/tmp/motor/examples`. You can run the following command to obtain it:

        ```bash
        # Define a variable IMAGE to store the image name or image ID
        IMAGE="<*image name or image ID*>"
        # Create a temporary container that is not started, and record the container ID
        cid=$(docker create "$IMAGE")
        # Copy the /tmp/motor/examples directory in the container to /examples on the host
        docker cp "$cid:/tmp/motor/examples" /examples
        # Delete the temporary container $cid created above to clean up resources and avoid leaving useless containers
        docker rm "$cid"
        ```

    - Method 2: Install MindIE Motor in an existing image

        After cloning the code repository, the startup script is located in the `examples` directory in the repository root directory. (Before `/examples` is used in subsequent steps, copy or link it to `/examples` first.)

### Obtaining Configurations

   1. MindIE Motor provides configuration examples for common models (such as DeepSeek-V4.1-Flash and GLM-5.3) in the following table. **Users can use them directly after modifying a small number of configurations**.

#### Common Models

<table>
  <tr><th style="font-size:18px" align="center" colspan="5">Common Models</th></tr>
  <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2 inference server</th>
          <th align="center">Atlas 800I A3 SuperPoD server</th>
          <th align="center">Ascend 950PR&950DT products</th>
          <th align="center">Adaptation status</th>
        </tr>
  <tr><td>DeepSeek-V4.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>DeepSeek-V4-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.3-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.3</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.2</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.1</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">Completed</td></tr>
  <tr><td colspan="5">The adaptation status is subject to the MindIE Motor configuration links in this table.</td></tr>
</table>

For models without a typical configuration provided, see the [MindIE Motor configuration auto-generation guide](../../../../model_configs/vllm/models/README.md) to automatically generate the configuration files `user_config.json` and `env.json`.

### Saving Configurations to the Server

Go to the examples directory, paste user_config.json and env.json from the selected model directory into the ./config directory, and then modify and save them:

```bash
cd /examples
mkdir -p ./config
# Paste user_config.json and env.json from the selected model directory into the ./config directory
vim ./config/user_config.json
vim ./config/env.json
```

### Service Deployment and Verification

The following operations are all performed on the **master node of the K8s cluster**.

1. Run the following command to start the service.

    ```bash
    # Create a namespace: <namespace> must be consistent with job_id in user_config.json, and the default value is mindie-motor
    kubectl create namespace <namespace>

    # Go to the deployment script directory and start the service
    cd /examples/deployer
    python3 deploy.py --config_dir ../config/
    ```

    >[!NOTE] Note
    >
    >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, first refer to [Step 5](#vllmstep0005) to uninstall the cluster and then restart the service. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](./troubleshooting_guide.md).
    >- If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

    When the deployment command is complete, `all deploy end.` and `Deploy complete.` appear in the log.

2. Run the following command to view the service status.

    ```bash
    # View the Pod status: <namespace> is consistent with job_id above, and the default value is mindie-motor
    kubectl get pods -n <namespace> -o wide
    ```

    This document uses the default vLLM + InferServiceSet multi-instance template (`engine_type=vllm`, template name `vllm`, with `enable_multi_service` disabled). Identify Pods by the role in their names. Log viewing in the next step follows the same mapping. `<hash>` is a random ReplicaSet suffix.

    | Pod Name | Description |
    | --- | --- |
    | `vllm-0-controller-0-<hash>` | Controller, which manages the service and monitors the health status of each instance. |
    | `vllm-0-coordinator-0-<hash>` | Coordinator, request scheduling and inference entry. |
    | `vllm-0-prefill-<*instance index*>-<*Pod index*>` | Prefill. For example, when there is 1 instance with 2 Pods per instance, the names are `vllm-0-prefill-0-0` and `vllm-0-prefill-0-1`. |
    | `vllm-0-decode-<*instance index*>-<*Pod index*>` | Decode. For example, when there is 1 instance with 2 Pods per instance, the names are `vllm-0-decode-0-0` and `vllm-0-decode-0-1`. |

    Instance indexes start from 0, and the counts correspond to `p_instances_num` and `d_instances_num` respectively; Pod indexes start from 0, and the counts correspond to `single_p_instance_pod_num` and `single_d_instance_pod_num` respectively. When `enable_multi_service` is enabled, a `serviceN-` prefix is added to the preceding names. This topology does not have an independent KV Store Pod by default. A Pod in the form of `vllm-0-kv-store-0-<hash>` appears only when a KV pooled backend that requires a separate Store process is configured.

    A Pod status of `Running` only indicates that the Pod has been successfully scheduled and started. Whether the service is ready still needs to be confirmed based on the logs.

3. Run the following command to view logs.

    ```bash
    # In the examples/deployer directory
    # Edit log_collect/log_config.ini: change name_space to the same name as job_id (mindie-motor by default)
    vim log_collect/log_config.ini
    # Continuously track and collect logs
    bash show_log.sh
    ```

4. Run the following command to verify the service.

    When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](k8s/README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

    ```bash
    # Replace the placeholders: <master_node_ip> is the IP address of the master node, and <served_model_name> is the value of the served_model_name field in user_config.json
    curl -X POST http://<master_node_ip>:31015/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<served_model_name>",
        "messages": [{"role": "user", "content": "who are you?"}],
        "max_tokens": 36,
        "stream": true
      }'
    ```

    - If `{"detail":"Service is not available"}` or `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned, the service is not ready yet, mostly because P/D or the Coordinator is not fully ready. Wait and retry, and check the logs of each Pod.
    - If streaming JSON is returned, inference is working normally. For more interfaces, see [Service Interfaces](../../../zh/user_guide/api/service_interfaces.md).

5. <a id="vllmstep0005"></a>Run the following command to terminate the service.

    ```bash
    # Uninstall the service: <namespace> is consistent with job_id above, and the default value is mindie-motor
    bash delete.sh <namespace>
    ```

>[!NOTE] Note
>
>- To learn how to enable common features, see the [PD-disaggregated service deployment common feature usage guide](./k8s/pd_disaggregation_deployment.md#feature-configuration).
>- To view all features supported by Motor, see [Motor Supported Features](../features/supported_features.md).

<a id="docker-pd-disaggregation"></a>

## PD-Disaggregated Service Deployment Based on Docker (vLLM)

This document guides users through deploying the PD-disaggregated service based on Docker components. The user **runs a single command on the host to create a container and deploy the service**, but the container lifecycle must be managed manually by the user.

### Preparing the Image

Obtain the image in either of the following ways:

- Method 1: Download the official complete MindIE Motor image

    Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the mindie-motor card, and on the Image Download tab, download the corresponding MindIE Motor image according to the device model.

- Method 2: Install MindIE Motor in an existing image

    The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Installing MindIE Motor Based on an Existing Image](../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).

After obtaining the image, run the following command to **load the image to each server**:

   ```bash
   docker load -i xxxx.tar
   ```

### Preparing the Service Startup Script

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

     MindIE Motor provides [PD-disaggregated configuration examples](../../../../model_configs/vllm/models/README.md) for common models (such as DeepSeek-V4-Flash, DeepSeek-V4-Pro, and GLM-5.1). Select a configuration example based on the model and server type, and **copy the configuration files to the /home/examples/config directory**.

      <table>
        <tr><th style="font-size:18px" align="center" colspan="5">Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2 inference server</th>
          <th align="center">Atlas 800I A3 SuperPoD server</th>
          <th align="center">Ascend 950PR&950DT products</th>
          <th align="center">Adaptation status</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V4-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.3-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.3</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.2</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.1</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">Completed</td></tr>
        <tr><td colspan="5">The adaptation status is subject to the MindIE Motor configuration links in this table.</td></tr>
      </table>

      For models without a typical configuration provided, see the [MindIE Motor configuration auto-generation guide](../../../../model_configs/vllm/models/README.md) to automatically generate the configuration files `user_config.json` and `env.json`.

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
     > The number of NPU cards required to run a single D instance is also calculated using the preceding formulas, with the parameters in the formulas taking the configuration values of that D instance. When the PCP parallel degree is greater than 1, multiply the calculation result of the preceding formulas by the PCP parallel degree of the instance (`prefill_context_parallel_size`). DCP does not require additional cards. When PCP is disabled, DCP reuses the cards in the TP group, and the TP parallel degree must be an integer multiple of the DCP parallel degree. When PCP and DCP are both enabled, see the related description of the inference engine for the specific configuration constraints. The number of NPU cards requested by each instance must be greater than or equal to the number of cards required by that instance.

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
      | prefill_context_parallel_size | int | ≥1 | Prefill context parallel degree (PCP). |
      | decode_context_parallel_size | int | ≥1 | Decode context parallel degree (DCP). |

   **NOTE**: To enable Render, KV Cache affinity scheduling, or KV pooling, complete the configuration according to the corresponding feature documents and ensure that deployment requirements such as images and ports are met. The deployment script starts the corresponding components based on the configuration.

   - Render: [Render tokenization deployment](../../../zh/user_guide/features/inference_scheduling/render.md)
   - KV affinity: [KV Cache affinity scheduling](../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md)
   - KV pooling: [KV pooling capability](../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md)

4. <a id="step0003"></a>Synchronize the startup script configuration.

    Copy the entire /home/examples directory **to the same path on all servers**.

### Starting the Service

1. Obtain the service startup command.

    On any server, run the following command:

    ```bash
    python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands
    ```

    The output example is as follows (one management container, 2 P instances, and 2 D instances):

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

    >[!NOTE] Note
    >
    >If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, follow the steps in [Terminating the Service and Redeploying](#terminating-the-service-and-redeploying) to stop the processes and redeploy. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](./troubleshooting_guide.md).

2. Run the service startup command.

    **Modify the preceding startup commands** according to the following rules and **run the service startup command on the host of each server**.

    | Parameter | Description |
    | :--- | :--- |
    | --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `src` field is the `--pod-ip` value. |
    | --nic-name | Name of the primary NIC of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `dev` field is the `--nic-name` value. |
    | --coordinator-ip/--controller-ip | IP address of the server where the management plane container is located. |

    [Optional] If you need to **deploy multiple inference containers on one server**, see [Deploying Multiple Inference Containers on the Same Server](./docker/host/pd_disaggregation_deployment.md#deploying-multiple-inference-containers-on-the-same-server) to deploy the service.

### Inference Verification

Send the following inference request **on the server where the management service is deployed** to verify inference:

```bash
# Replace <served_model_name> with the value of the served_model_name field in user_config.json
curl -X POST http://<*IP address of the server where the Coordinator management service is deployed*>:1025/v1/chat/completions \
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
{"detail":"Service is not available"}
```

Or

```output
{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

### Terminating the Service and Redeploying

Docker services run in the background. Exiting a `docker exec` session or pressing `Ctrl+C` does not stop the service. Run `python3 management.py status` in the target container to view the registered components, PIDs, and log paths. `RUNNING` only indicates that the process is alive. Verify whether the service is ready through inference requests. Components do not automatically restart after exiting abnormally.

| Deployment Role | Name Used by `management.py` |
| --- | --- |
| Management plane, or standalone Coordinator and Controller | `coordinator`, `controller` |
| Render, KV Store, KV Conductor | `render`, `kv-store`, `kv-conductor` |
| Standalone CCAE Reporter | `ccae-reporter` |
| Prefill, Decode, and Union engines | Name specified by `--instance-name`, for example, `p0`, `d0`, and `u0` |

Taking the Prefill instance `p0` as an example, run the following commands in the engine container. After exiting log tracking with `Ctrl+C`, you can continue running the start/stop commands.

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py show p0
python3 management.py logs p0 -n 100 -f
python3 management.py stop p0
python3 management.py start p0
```

The operations are the same for management plane components. For example, run `python3 management.py restart coordinator` in the management plane container. If a name is omitted, all registered components in the current container are operated on. `start` and `restart` reuse the startup command, working directory, and environment variables saved during deployment. The environment snapshot is stored in `/usr/local/Ascend/Motor/conf/mgmt/` in the container and may contain sensitive information. Do not share it.

**Before redeploying**, stop the processes within the following scope, and then run the corresponding `docker_deploy.py --start` command.

- For the management plane, other non-engine roles, and single-container deployment, run `python3 management.py stop` in the target container to stop all registered components in that container.
- When redeploying an engine, stop the instance with the same name first. Other instances in the same container can continue running only when both parties have specified non-overlapping devices through `--devices`. In multi-container deployment, immediately restarting an instance with the same name may require waiting for about 5 minutes until the Controller cleans up the old records.

To learn how to enable common features, see the [PD-disaggregated service deployment common feature usage guide](./k8s/pd_disaggregation_deployment.md#feature-configuration). To view all features supported by Motor, see [Motor Supported Features](../features/supported_features.md).

<a id="k8s-pd-disaggregation-sglang"></a>

## PD-Disaggregated Service Deployment (Based on the SGLang Inference Engine)

This document guides developers through PD-disaggregated deployment in a Kubernetes environment based on the MindIE Motor SGLang inference engine.

The complete deployment process is as follows: 1. Obtain the image; 2. Prepare the configuration file; 3. Deploy and verify the service.

The following uses the DeepSeek-V4-Flash model and the Atlas 800I A3 SuperPoD server as an example to demonstrate the entire deployment process.

### Obtaining the Image

- Basic check

    1. The deployment node has completed [environment preparation](../environment_preparation.md).

    2. Ensure that the model weight path is readable and that the number of NPU cards meets the standard configuration requirements.

- Downloading the image

    1. Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub) and open the **mindie-motor** image repository.

    2. Open the **Image Download** tab, search for `sglang` in the search box on the right, and select the image version: `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12`.

    3. Select and download the ARM or x86 image based on the OS architecture.

    4. After the download is complete, confirm that all worker nodes in the Kubernetes cluster can use the image.

### Preparing the Configuration File

Obtain the configuration file for this example from the MindIE Motor repository:

1. Clone the repository and go to the repository root directory:

    ```bash
    git clone https://gitcode.com/Ascend/MindIE-Motor.git
    cd MindIE-Motor
    ```

2. The configuration file is located in `model_configs/sglang/models/deepseek_v4_flash_0731/A3`, that is, the `env.json` and `user_config.json` files in that directory.

3. Modify the following fields in `user_config.json` based on the actual environment:

    **`image_name`**: Enter the image name downloaded in the preceding section.

    **`weight_mount_path`**: Mount directory of the model weights in the container.

    **`model-path`**: Located in the `engine_config` of Prefill and Decode. Enter the model weight path under the mount directory.

    **`served-model-name`**: `deepseek-v4-flash` in this example.

    **`job_id`**: `mindie-motor-sglang` in this example, which will be used as the Kubernetes namespace later.

### Service Deployment and Verification

The following operations are all performed on the master node of the Kubernetes cluster.

1. Obtain the startup script.

    The startup script is already included when the repository is cloned, so you can use it directly. The script is located in `MindIE-Motor/examples/deployer`.

2. Start the service.

    ```bash
    # The namespace must be consistent with job_id in user_config.json
    kubectl create namespace mindie-motor-sglang

    # --config_dir specifies the directory where the configuration files are located
    cd examples/deployer
    python3 deploy.py --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3
    ```

    >[!NOTE] Note
    >
    >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, first refer to [Step 6](#slgstep0006) to uninstall the cluster and then restart the service. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](./troubleshooting_guide.md).
    >- If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

    When the deployment command is complete, `all deploy end.` and `Deploy complete.` appear in the log.

3. View the status.

    ```bash
    kubectl get pods -n mindie-motor-sglang -o wide
    ```

    | Service Pod Name                    | Description                |
    | ---------------------------- | ----------------- |
    | mindie-motor-controller-*  | Service management              |
    | mindie-motor-coordinator-* | Request scheduling and service entry         |
    | mindie-motor-mf-store                  | KV Cache transfer       |
    | sglang-p*                  | Prefill instance        |
    | sglang-d*                  | Decode instance         |
    | mindie-motor-kv-conductor-*             | KV affinity scheduling (not present if disabled) |

4. View logs.

    ```bash
    # In the examples/deployer directory
    # Change name_space to mindie-motor-sglang
    vim log_collect/log_config.ini
    # Collect logs and persist them to disk
    bash show_log.sh
    ```

5. Verify the service.

    When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](k8s/README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

    ```bash
    # <node_ip>: IP address of the node that exposes the Coordinator Infer NodePort
    # <infer_port>: coordinator_infer_node_port in user_config.json
    # <model>: served-model-name in engine_config
    curl -s http://<node_ip>:<infer_port>/v1/models

    curl -X POST http://<node_ip>:<infer_port>/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<model>",
        "messages": [{"role": "user", "content": "who are you?"}],
        "max_tokens": 360,
        "stream": true
      }'
    ```

    If `{"detail":"Service is not available"}` or `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned, the service is not ready yet. Wait until Prefill, Decode, and MF Store are ready and then retry.

    If streaming JSON is returned, inference is working normally. For more interfaces, see [Service Interfaces](../../../zh/user_guide/api/service_interfaces.md).

6. <a id="slgstep0006"></a>Terminate the service.

    ```bash
    # Run in the examples/deployer directory; the namespace is consistent with job_id
    bash delete.sh mindie-motor-sglang
    ```

<a id="all-deployments"></a>

## Full Deployment Solutions

<table cellspacing="0" cellpadding="6" style="border-collapse:collapse;border-spacing:0;">
  <tr><th align="left" width="220">Solution</th><th align="left" width="420">Additional Notes</th><th align="center" width="72">Documentation</th></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">K8s Deployment</strong></th></tr>
  <tr><td align="left" width="220">PD disaggregation (vLLM)</td><td align="left"></td><td align="center" width="72"><a href="#k8s-pd-disaggregation">Link</a></td></tr>
  <tr><td align="left" width="220">PD disaggregation (SGLang)</td><td align="left"></td><td align="center" width="72"><a href="#k8s-pd-disaggregation-sglang">Link</a></td></tr>
  <tr><td align="left" width="220">PD colocation</td><td align="left"></td><td align="center" width="72"><a href="./k8s/pd_aggregation_deployment.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Docker Deployment</strong></th></tr>
  <tr><td align="left" width="220">Single container</td><td align="left">Completes PD disaggregation on one server within one container. Suitable for small models with weights less than 100 GB, without depending on K8s.</td><td align="center" width="72"><a href="./docker/single_container.md">Link</a></td></tr>
  <tr><td align="left" width="220">PD disaggregation</td><td align="left"></td><td align="center" width="72"><a href="#docker-pd-disaggregation">Link</a></td></tr>
  <tr><td align="left" width="220">PD colocation</td><td align="left"></td><td align="center" width="72"><a href="./docker/host/pd_aggregation_deployment.md">Link</a></td></tr>
  <tr><td align="left" width="220">Cloud platform PD disaggregation</td><td align="left">The container has been created by a cloud platform (for example, ModelArts). Enter the container and start the PD-disaggregated service.</td><td align="center" width="72"><a href="./docker/container/pd_disaggregation_deployment.md">Link</a></td></tr>
  <tr><td align="left" width="220">Cloud platform PD colocation</td><td align="left">The container has been created by a cloud platform (for example, ModelArts). Enter the container and start the PD-colocated service.</td><td align="center" width="72"><a href="./docker/container/pd_aggregation_deployment.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Slurm Deployment</strong></th></tr>
  <tr><td align="left" width="220">Slurm</td><td align="left">An existing Slurm cluster submits and schedules the inference service as pipeline jobs.</td><td align="center" width="72"><a href="./slurm/README.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Independent Scheduler Deployment</strong></th></tr>
  <tr><td align="left" width="220">Coordinator standalone deployment</td><td align="left"></td><td align="center" width="72"><a href="./standalone.md">Link</a></td></tr>
  <tr><td align="left" width="220">Enable the Coordinator in the vLLM Ascend image</td><td align="left">Use the pre-installed Coordinator to route inference requests.</td><td align="center" width="72"><a href="./vllm_ascend_coordinator.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Third-Party Engine Integration</strong></th></tr>
  <tr><td align="left" width="220">Controller RAS management</td><td align="left">The engine is started and assembled by the customer. The agent on each node registers with the Controller, and the Controller provides only RAS capabilities.</td><td align="center" width="72"><a href="./third_party_engine_integration.md">Link</a></td></tr>
</table>
