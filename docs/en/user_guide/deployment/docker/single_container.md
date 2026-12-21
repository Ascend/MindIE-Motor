# Docker-based Single-Container Service Deployment

This document describes the Docker-based single-container service deployment method, covering operations such as image preparation, deployment script preparation, serving parameter configuration, service startup, and inference verification. It applies to users who deploy the MindIE Motor inference service on a single server.

>[!NOTE] Note
>In single-container deployment, Prefill and Decode run in the same container on the same machine, and mixed networking of Ascend 950PR products and Ascend 950DT products is not supported. For mixed networking, use [Docker-based Multi-Container PD Disaggregation Service Deployment](./host/pd_disaggregation_deployment.md#starting-service), place the Prefill command on Ascend 950PR products, and place the Decode command on Ascend 950DT products.

## Deployment Flowchart

![Deployment flowchart](../../../imgs/docker_deploy_flow.png)

**First deployment**

- Before deployment, prepare the deployment script and configuration files.
- Run the "container creation command". The system automatically creates the container and enters it.
- The system automatically runs the deployment script inside the container, and then waits for the service deployment to complete.
- If the user terminates the service by pressing Ctrl+C, the container is not exited; instead, the system returns to a state where redeployment is possible.

**Redeployment**

- On the premise that the container already exists, the user can directly run the deployment command.
- The system waits again for the service deployment to complete, completing a new round of deployment.

## Image Preparation

Obtain the image in the following ways and load it to the deployment server:

- Method 1: Downloading the official complete MindIE Motor image

  Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image according to the device model.
- Method 2: Installing MindIE Motor in an existing image

  The base image already has CANN, vLLM, vLLM Ascend, and other components installed. Refer to [Installing MindIE Motor Based on the vllm-ascend/sglang Image](../../maintenance/build_motor_image_from_vllm_ascend.md#building-a-mindie-motor-image-yourself) to additionally install MindIE Motor.

After obtaining the image, use the following command to load the image to the server:

   ```bash
   docker load -i xxxx.tar
   ```

After the image is imported, use the following command to check whether the Docker image exists:

   ```bash
   docker images
   ```

## Preparing the Service Deployment Script

Obtain the service deployment script `examples` directory:

- Method 1: Downloading the official complete MindIE Motor image

     The path in the image is `/tmp/motor/examples`, and you can run the following commands to obtain it:

     ```bash
     # Define a variable IMAGE to store the image name or image ID
     IMAGE="<image name or image ID>"
     # Create a temporary container that is not started, and record the container ID
     cid=$(docker create "$IMAGE")
     # Copy the /tmp/motor/examples directory in the container to /home/examples
     docker cp "$cid:/tmp/motor/examples" /home/examples
     # Delete the temporary container $cid created above to clean up resources and avoid leaving useless containers
     docker rm "$cid"
     ```

- Method 2: Installing MindIE Motor in an existing image

     After running `git clone` for the code repository, the deployment script is located in `MindIE-Motor/examples`. Move this directory or create a symbolic link to it at `/home/examples`:

     ```bash
     mv MindIE-Motor/examples /home/examples
     # Or create a symbolic link
     ln -s "$(pwd)/MindIE-Motor/examples" /home/examples
     ```

## Configuring Serving Parameters

1. Prepare the configuration file.

    MindIE Motor provides configuration examples in [Common Models](../../../../../README_EN.md#commonly-used-models). Users can use them directly after modifying a small number of configurations.

    For models without a typical configuration provided, refer to the [MindIE Motor Configuration Auto-generation Guide](../../../../../model_configs_en/vllm/models/README_EN.md) to automatically generate the `user_config.json` and `env.json` configuration files.

2. Configure ports and deployment mode.

   In a single container, the management plane and inference processes share the host network, so the deployment mode must be changed and the ports must be staggered; otherwise, conflicts occur. For detailed parameter descriptions, see [Full Parameter Description of the user_config.json Configuration File](../../configuration/config_reference.md):

   ```json
   {
     "motor_deploy_config": {
       "deploy_mode": "single_container",
       ...
     },
     ...
     "motor_controller_config": {
       "api_config": {
         "controller_api_port": 2026,
         "observability_api_port": 2027
       }
     },
     ...
     "motor_engine_prefill_config": {
       "motor_nodemanger_config": {
         "api_config": { "node_manager_port": 3026 }
       },
       ...
     },
     "motor_engine_decode_config": {
       "motor_nodemanger_config": {
         "api_config": { "node_manager_port": 4026 }
       },
       ...
     }
   }
   ```

   **Note**: `deploy_mode` must be `single_container`.

   **Note**: If you need to enable features such as Render, KV affinity, and pooling, directly refer to the corresponding documents to modify the configuration file. These features take effect automatically when deploying a single-container service.

   - Render: [Render Tokenization Deployment](../../features/inference_scheduling/render.md)
   - KV affinity: [KV Cache Affinity Scheduling](../../features/inference_scheduling/kvcache_affinity.md)
   - Pooling: [KV Pooling Capability](../../features/inference_scheduling/kv_cache_store/README.md)

3. Synchronize the deployment script configuration.

   Enter the examples directory, paste the user_config.json and env.json from the selected model directory into the ./config directory, modify them, and then save:

   ```bash
   cd /home/examples
   mkdir -p ./config
   # Paste the user_config.json and env.json from the selected model directory into the ./config directory
   vim ./config/user_config.json
   vim ./config/env.json
   ```

## Starting Service

Run the following command in the `/home/examples/deployer` directory on the deployment server to start the service:

```bash
python3 docker_deploy.py --config_dir /home/examples/config \
  --container-name motor-single --devices 0,1 \
  --pod-ip <local IP address> --nic-name <local primary NIC name>
```

After the preceding command is executed, the window automatically creates the container, enters the container, and starts the service, and users can observe log output on the screen. `--devices` must cover the cards used by Prefill and Decode.

**Table 1** Startup parameter description

| Parameter | Description |
| :--- | :--- |
| --config_dir | Directory where the user_config.json and env.json configuration files are located, that is, `/home/examples/config`. |
| --container-name | Container name, which can be customized. |
| --devices | NPU card IDs mounted to this container, such as `0,1`. If this option is not specified, all cards on the server are mounted by default. |
| --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `src` field is the `--pod-ip` value. |
| --nic-name | Name of the NIC on the current server that corresponds to `--pod-ip`.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `dev` field is the `--nic-name` value. |

>[!NOTE] Note
>If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making changes, run `Ctrl+C` in the terminal to stop the service and then restart it. For more details on locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).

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

Running **Ctrl+C** in the terminal terminates the service but does not exit the container. After the service is terminated, the following prompt is displayed to facilitate redeployment.

```output
The service in the container has been terminated. You can run the following command to redeploy the service.
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start --container-name motor-single --pod-ip <local IP address> --nic-name <local primary NIC name>
Running log: examples/motor_workspace/motor-single/single/log/docker-single-<timestamp>.log
```

Users can directly copy the preceding command to redeploy the service.
