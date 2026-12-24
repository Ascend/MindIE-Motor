# Deployment Methods

The following deployment solutions are recommended. Both solutions **can obtain performance benefits based on Motor's excellent scheduling algorithm**:

1. K8s deployment

    Recommended for users who **already have a K8s environment and have strong requirements for high-level reliability**.

    [PD Disaggregation Service Deployment Based on the K8s Platform (vLLM)](#k8s-pd-disaggregation)

    [PD Disaggregation Service Deployment Based on the K8s Platform (SGLang)](#k8s-pd-disaggregation-sglang)

2. Docker Only deployment

    Recommended for users who **do not have a K8s deployment environment**. When active/standby Controller and Coordinator are required, configure ETCD and candidate instances according to [Docker-only Active/Standby Deployment](docker/ha.md), and deploy the replicas separately.

    [PD Disaggregation Service Deployment Based on Docker (vLLM)](#docker-pd-disaggregation)

In addition to the recommended solutions, Motor also provides deployment solutions for PD aggregation, cloud platform deployment, and Slurm pipelines. Refer to [**Full Deployment Solutions**](#all-deployments).

<a id="k8s-pd-disaggregation"></a>

## PD Disaggregation Service Deployment Based on the K8s Platform (vLLM)

This document aims to guide developers in completing PD disaggregation deployment in a Kubernetes environment based on the vLLM inference engine of MindIE Motor, and provides practical guidance for production environment configuration optimization.

### Prerequisites

1. All servers have completed [environment preparation](../environment_preparation.md).

2. Prepare images.

    Obtain images in the following ways and load the images to all nodes of the K8s cluster:

    - Method 1: Download the official complete MindIE Motor image

        Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image according to the device model.

    - Method 2: Install MindIE Motor in an existing image

        The base image already has components such as CANN, vLLM, and vLLM Ascend installed. Refer to [Building a MindIE Motor Image Yourself](../maintenance/build_motor_image_from_vllm_ascend.md#building-a-mindie-motor-image-yourself) to additionally install MindIE Motor.

    After obtaining the image, use the following command to load the image to the server:

    ```bash
    docker load -i xxxx.tar
    ```

    After the image is imported, use the following command to check whether the Docker image exists:

      ```bash
      docker images
      ```

3. Prepare the service startup script.

    Upload the examples directory to the master node of the K8s cluster. The examples directory can be obtained in either of the following two ways:

    - Method 1: Download the official complete MindIE Motor image

        The path inside the image is `/tmp/motor/examples`, and you can run the following command to obtain it:

        ```bash
        # Define a variable IMAGE to store the image name or image ID
        IMAGE="<image name or image ID>"
        # Create a temporary container that is not started, and record the container ID
        cid=$(docker create "$IMAGE")
        # Copy the /tmp/motor/examples directory in the container to /examples on the host
        docker cp "$cid:/tmp/motor/examples" /examples
        # Delete the temporary container $cid created above to clean up resources and avoid leaving useless containers
        docker rm "$cid"
        ```

    - Method 2: Install MindIE Motor in an existing image

        After cloning the code repository with git, the startup script is located in the `/examples` directory.

### Obtaining Configuration

   1. MindIE Motor provides configuration examples for common models (DeepSeek-V4.1-Flash, GLM-5.3, etc.) in the following table. **Users can use them directly after modifying a small number of configurations**.

#### Common Models

<table>
  <tr><th style="font-size:18px" align="center" colspan="5">Common Models</th></tr>
  <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2</th>
          <th align="center">Atlas 800I A3</th>
          <th align="center">Ascend 950PR&950DT Series Products</th>
          <th align="center">Adaptation Status</th>
        </tr>
  <tr><td>DeepSeek-V4.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>DeepSeek-V4-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.3-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.3</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.2</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>GLM-5.1</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>Kimi K3.1 PRO</td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td><td align="center">To be adapted (expected in December)</td></tr>
  <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">Completed</td></tr>
  <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">Completed</td></tr>
  <tr><td colspan="5">The adaptation status is subject to the MindIE Motor configuration links in this table.</td></tr>
</table>

For models without a typical configuration provided, refer to the [MindIE Motor Configuration Auto-generation Guide](../../../../model_configs_en/vllm/models/README_EN.md) to automatically generate the configuration files `user_config.json` and `env.json`.

### Saving Configuration to the Server

Enter the examples directory, paste the user_config.json and env.json from the selected model directory into the ./config directory, modify them, and then save:

```bash
cd /examples
mkdir -p ./config
# Paste the user_config.json and env.json from the selected model directory into the ./config directory
vim ./config/user_config.json
vim ./config/env.json
```

### Service Deployment and Verification

The following operations are all performed on the **master node of the K8s cluster**.

1. Use the following command to start the service.

    ```bash
    # Create a namespace: <namespace> must be consistent with job_id in user_config.json, and the default is mindie-motor
    kubectl create namespace <namespace>

    # Enter the deployment script and start the service
    cd /examples/deployer
    python3 deploy.py --config_dir ../config/
    ```

    >[!NOTE] Note
    >
    >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making changes, first refer to [Step 5](#vllmstep0005) to uninstall the cluster and then restart the service. For more details on locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](./troubleshooting_guide.md).
    >- If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment can you append `--skip-check` to the end of the original command.

    When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the log.

2. Use the following command to view the service status.

    ```bash
    # View the Pod status: <namespace> is consistent with job_id above, and the default is mindie-motor
    kubectl get pods -n <namespace> -o wide
    ```

    The naming of each Pod/Deployment in the output may vary with the template and engine_type, and can be identified as follows:

    | Runtime Type | Description |
    | --- | --- |
    | vllm-0-motor-controller-xxxxx | Service management Pod that monitors the health status of each instance. |
    | vllm-0-motor-coordinator-xxxx | Request scheduling Pod, the entry point for business requests. |
    | vllm-0-kv-store-0-xxxx | Shared KV Cache Pod for reuse by P/D instances (does not participate in inference computation). |
    | vllm-dx-xxxx | D instance Pod, responsible for Decode inference. |
    | vllm-px-xxxx | P instance Pod, responsible for Prefill inference. |

    A Pod status of `Running` only indicates that it has been successfully scheduled and started; whether the service is ready still needs to be further confirmed in combination with the logs.

3. Use the following command to view logs.

    ```bash
    # In the examples/deployer directory
    # Edit log_collect/log_config.ini: change name_space to the same name as job_id (mindie-motor by default)
    vim log_collect/log_config.ini
    # Continuously track and collect logs
    bash show_log.sh
    ```

4. Use the following command to verify the service.

    When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](k8s/README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

    ```bash
    # Replace <coordinator_node_ip> with the IP address of the node where the Coordinator is located, which can be found in the "Node IP" field at the end of the deployment log.
    # Replace <served_model_name> with the value of the served_model_name field in user_config.json.
    # The default NodePort of the inference service is 31015. If you entered y after the port conflict prompt during deployment, replace 31015 with the Coordinator inference port shown at the end of the deployment log.
    curl -X POST "http://<coordinator_node_ip>:31015/v1/chat/completions" \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<served_model_name>",
        "messages": [{"role": "user", "content": "who are you?"}],
        "max_tokens": 36,
        "stream": true
      }'
    ```

    - Returning `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` indicates that the service is not ready yet, mostly because P/D or Coordinator is not fully ready. Wait and retry, and check the logs of each Pod.

    - Returning streaming JSON indicates that inference is working normally. For more interfaces, see [Service Interfaces](../api/service_interfaces.md).

5. <a id="vllmstep0005"></a>Use the following command to terminate the service.

    ```bash
    # Uninstall the service: <namespace> is the same as job_id above, and the default is mindie-motor
    bash delete.sh <namespace>
    ```

>[!NOTE] Note
>
>- To learn how to enable common features, see [PD Disaggregation Service Deployment Common Feature Usage Guide](./k8s/pd_disaggregation_deployment.md#feature-configuration).
>- To view all features supported by Motor, see [Motor Supported Features](../features/supported_features.md).

<a id="docker-pd-disaggregation"></a>

## PD Disaggregation Service Deployment Based on Docker (vLLM)

This document guides users in deploying the PD disaggregation service based on Docker components. The user **executes a single command on the host to create a container and deploy the service**, but the container lifecycle must be managed manually by the user.

### Preparing the Image

Obtain the image in the following ways:

- Method 1: Download the official complete MindIE Motor image

    Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image according to the device model.

- Method 2: Installing MindIE Motor in an existing image

    The base image already has components such as CANN, vLLM, and vLLM Ascend installed. Refer to [Installing MindIE Motor Based on an Existing Image](../maintenance/build_motor_image_from_vllm_ascend.md) to additionally install MindIE Motor.

After obtaining the image, use the following command to **load the image to each server**:

   ```bash
   docker load -i xxxx.tar
   ```

### Preparing the Service Startup Script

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

     MindIE Motor provides [PD disaggregation configuration examples](../../../../model_configs_en/vllm/models/README_EN.md) for common models (DeepSeek-V4-Flash, DeepSeek-V4-Pro, GLM-5.1, etc.). Select a configuration example based on the model and server type, and **copy the configuration files to the `/home/examples/config` directory**.

      <table>
        <tr><th style="font-size:18px" align="center" colspan="5">Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2</th>
          <th align="center">Atlas 800I A3</th>
          <th align="center">Ascend 950PR&950DT Series Products</th>
          <th align="center">Adaptation Status</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V4-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.3-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.3</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.3/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.2</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.1</td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Kimi K3.1 PRO</td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td><td align="center">To be adapted (expected in December)</td></tr>
        <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">Completed</td></tr>
        <tr><td colspan="5">The adaptation status is subject to the MindIE Motor configuration links in this table.</td></tr>
      </table>

      For models without a typical configuration provided, refer to the [MindIE Motor Configuration Auto-generation Guide](../../../../model_configs_en/vllm/models/README_EN.md) to automatically generate the configuration files `user_config.json` and `env.json`.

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

### Starting Service

1. Obtain the service startup command.

    On any server, run the following command:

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
    >If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making changes, first refer to [Terminating and Redeploying the Service](#terminating-and-redeploying-the-service) to uninstall the cluster and then restart the service. For more details on locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](./troubleshooting_guide.md).

2. Execute the service startup command.

    **Modify the preceding startup command** according to the following rules and **execute the service startup command on the host of each server**.

    | Parameter | Description |
    | :--- | :--- |
    | --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `src` field is the `--pod-ip` value. |
    | --nic-name | Name of the primary NIC corresponding to the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `dev` field is the `--nic-name` value. |
    | --coordinator-ip/--controller-ip | IP address of server 1. The management plane is deployed on server 1. |
    | --kv-store-ip | IP address of server 1. When pooling is enabled, kv_store is also deployed on server 1, on the same machine as the management plane. |

    [Optional] If you need to **deploy multiple inference containers on one server**, see [Deploying Multiple Inference Containers on the Same Server](./docker/host/pd_disaggregation_deployment.md#deploying-multiple-inference-containers-on-the-same-server) to deploy the service.

### Inference Verification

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

### Terminating and Redeploying the Service

Running `Ctrl+C` in the terminal terminates the service but does not exit the container. After the service is terminated, the following prompt is displayed to facilitate redeployment.

```output
The service in the container has been terminated. You can run the following command to redeploy the service.
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start --container-name motor-ctrl --role coordinator,controller --pod-ip <local IP address> --nic-name <local primary NIC name>
Running log: examples/motor_workspace/motor-ctrl/ctrl/log/docker-coordinator-controller-<timestamp>.log
```

To learn how to enable common features, see [PD Disaggregation Service Deployment Common Feature Usage Guide](./k8s/pd_disaggregation_deployment.md#feature-configuration). To view all features supported by Motor, see [Motor Supported Features](../features/supported_features.md).

<a id="k8s-pd-disaggregation-sglang"></a>

## PD Disaggregation Service Deployment (Based on the SGLang Inference Engine)

This document guides developers in completing PD disaggregation deployment in a Kubernetes environment based on the SGLang inference engine of MindIE Motor.

The complete deployment process is: 1. Obtain the image; 2. Prepare the configuration file; 3. Deploy and verify the service.

The following uses the DeepSeek-V4-Flash model and the Atlas 800I A3 as an example to demonstrate the entire deployment process.

### Obtaining the Image

- Basic check

    1. The deployment node has completed [environment preparation](../environment_preparation.md).

    2. Ensure that the model weight path is readable and that the number of NPU cards meets the standard configuration requirements.

- Downloading the image

    1. Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub) and open the **mindie-motor** image repository.

    2. Open the **Image Download** tab, search for `sglang` in the search box on the right, and select the image version: `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12`.

    3. Select the ARM or x86 image corresponding to the operating system architecture and download it.

    4. After downloading, confirm that all worker nodes in the Kubernetes cluster can use the image.

### Preparing the Configuration File

Obtain the configuration file for this example from the MindIE Motor repository:

1. Clone the repository and enter its root directory.

    ```bash
    git clone https://gitcode.com/Ascend/MindIE-Motor.git
    cd MindIE-Motor
    ```

2. The configuration file is located at `model_configs/sglang/models/deepseek_v4_flash_0731/A3`, that is, the `env.json` and `user_config.json` files in that directory.

3. Modify the following fields in `user_config.json` according to your actual environment:

    **`image_name`**: Enter the image name downloaded in the previous section.

    **`weight_mount_path`**: The mount directory of the model weights inside the container.

    **`model-path`**: Located in the `engine_config` of Prefill and Decode. Enter the model weight path under the mount directory.

    **`served-model-name`**: In this example, it is `deepseek-v4-flash`.

    **`job_id`**: In this example, it is `mindie-motor-sglang`, which will later be used as the Kubernetes namespace.

### Service Deployment and Verification

The following operations are all performed on the master node of the Kubernetes cluster.

1. Obtain the startup script.

    The startup script is already included when cloning the repository, so it can be used directly. The script is located in `MindIE-Motor/examples/deployer`.

2. Start the service.

    ```bash
    # The namespace must be consistent with job_id in user_config.json
    kubectl create namespace mindie-motor-sglang

    # --config_dir specifies the directory where the configuration file is located
    cd examples/deployer
    python3 deploy.py --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3
    ```

    >[!NOTE] Note
    >
    >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making changes, first refer to [Step 6](#slgstep0006) to uninstall the cluster and then restart the service. For more details on locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](./troubleshooting_guide.md).
    >- If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment can you append `--skip-check` to the end of the original command.

    When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the log.

3. View the status.

    ```bash
    kubectl get pods -n mindie-motor-sglang -o wide
    ```

    | Service Pod Name | Description |
    | ---------------------------- | ----------------- |
    | mindie-motor-controller-* | Service management |
    | mindie-motor-coordinator-* | Request scheduling and service entry |
    | mindie-motor-mf-store | KV Cache transfer |
    | sglang-p* | Prefill instance |
    | sglang-d* | Decode instance |
    | mindie-motor-kv-conductor-* | KV affinity scheduling (not present if disabled) |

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
    # Replace <coordinator_node_ip> with the IP address of the node where the Coordinator is located, which can be found in the "Node IP" field at the end of the deployment log.
    # Replace <served_model_name> with the value of the served-model-name field in engine_config.
    # The default NodePort of the inference service is 31015. If you entered y after the port conflict prompt during deployment, replace 31015 with the Coordinator inference port shown at the end of the deployment log.
    curl -s "http://<coordinator_node_ip>:31015/v1/models"

    curl -X POST "http://<coordinator_node_ip>:31015/v1/chat/completions" \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<served_model_name>",
        "messages": [{"role": "user", "content": "who are you?"}],
        "max_tokens": 36,
        "stream": true
      }'
    ```

    Returning `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` indicates that the service is not ready yet. Wait until Prefill, Decode, and MF Store are ready and then retry.

    Returning streaming JSON indicates that inference is working normally. For more interfaces, see [Service Interfaces](../api/service_interfaces.md).

6. <a id="slgstep0006"></a>Terminate the service.

    ```bash
    # Execute in the examples/deployer directory; the namespace is consistent with job_id
    bash delete.sh mindie-motor-sglang
    ```

<a id="all-deployments"></a>

## Full Deployment Solutions

<table cellspacing="0" cellpadding="6" style="border-collapse:collapse;border-spacing:0;">
  <tr><th align="left" width="220">Solution</th><th align="left" width="420">Additional Notes</th><th align="center" width="72">Documentation</th></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">K8s Deployment</strong></th></tr>
  <tr><td align="left" width="220">PD Disaggregation (vLLM)</td><td align="left"></td><td align="center" width="72"><a href="#k8s-pd-disaggregation">Link</a></td></tr>
  <tr><td align="left" width="220">PD Disaggregation (SGLang)</td><td align="left"></td><td align="center" width="72"><a href="#k8s-pd-disaggregation-sglang">Link</a></td></tr>
  <tr><td align="left" width="220">PD Aggregation</td><td align="left"></td><td align="center" width="72"><a href="./k8s/pd_aggregation_deployment.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Docker Deployment</strong></th></tr>
  <tr><td align="left" width="220">Single container</td><td align="left">Completes PD disaggregation on one server and within one container. Suitable for small models with weights less than 100 GB, without depending on K8s.</td><td align="center" width="72"><a href="./docker/single_container.md">Link</a></td></tr>
  <tr><td align="left" width="220">PD disaggregation</td><td align="left"></td><td align="center" width="72"><a href="#docker-pd-disaggregation">Link</a></td></tr>
  <tr><td align="left" width="220">PD Aggregation</td><td align="left"></td><td align="center" width="72"><a href="./docker/host/pd_aggregation_deployment.md">Link</a></td></tr>
  <tr><td align="left" width="220">Cloud platform PD disaggregation</td><td align="left">The container has been created by a cloud platform (for example, ModelArts). After entering the container, start the PD-disaggregated service.</td><td align="center" width="72"><a href="./docker/container/pd_disaggregation_deployment.md">Link</a></td></tr>
  <tr><td align="left" width="220">Cloud platform PD aggregation</td><td align="left">The container has been created by a cloud platform (for example, ModelArts). After entering the container, start the PD aggregation service.</td><td align="center" width="72"><a href="./docker/container/pd_aggregation_deployment.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Slurm Deployment</strong></th></tr>
  <tr><td align="left" width="220">Slurm</td><td align="left">An existing Slurm cluster submits and schedules the inference service as pipeline jobs.</td><td align="center" width="72"><a href="./slurm/README.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Independent scheduler deployment</strong></th></tr>
  <tr><td align="left" width="220">Coordinator standalone deployment</td><td align="left"></td><td align="center" width="72"><a href="./standalone.md">Link</a></td></tr>
  <tr><td align="left" width="220">Enable Coordinator in the vLLM Ascend image</td><td align="left">Use the pre-installed Coordinator to route inference requests.</td><td align="center" width="72"><a href="./vllm_ascend_coordinator.md">Link</a></td></tr>
  <tr><th align="left" colspan="3"><strong style="font-weight:700">Third-party engine integration</strong></th></tr>
  <tr><td align="left" width="220">Controller RAS management</td><td align="left">The engine is started and assembled by the customer. Agents on each node register with the Controller, and the Controller only provides RAS capabilities.</td><td align="center" width="72"><a href="./third_party_engine_integration.md">Link</a></td></tr>
</table>
