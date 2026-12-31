# Single-Container Service Deployment Based on Docker

This document describes the single-container service deployment method based on Docker, covering image preparation, deployment script preparation, service parameter configuration, service startup, and inference verification. It is intended for users who deploy the MindIE Motor inference service on a single server.

>[!NOTE] Note
>In single-container deployment, Prefill and Decode are in the same container on the same machine. Networking that mixes Ascend 950PR products and Ascend 950DT products is not supported. For such networking, use [Multi-Container PD-Disaggregated Service Deployment Based on Docker](./host/pd_disaggregation_deployment.md#starting-the-service), with the Prefill command run on the Ascend 950PR products and the Decode command on the Ascend 950DT products.

## Deployment Process Diagram

![Deployment process diagram](../../../../zh/imgs/docker_deploy_flow.png)

**First deployment**

- The deployment script and configuration files must be prepared before deployment.
- When the "container creation command" is executed, the system automatically creates the container and enters the container.
- Components run independently in the background. After startup, the terminal displays the PIDs, process statuses, and log paths of all components. Closing the terminal or pressing Ctrl+C in the shell does not stop the background services.
- After a single component exits, the management script does not stop the remaining components or automatically restart the exited component.

**Repeated deployment**

- To reuse the original configuration, you can use `management.py restart` to restart all components, or specify one component or instance.
- After modifying the configuration, stop all components first and then redeploy in the container, so that ports are planned uniformly. For details, see [Component Management and Redeployment](#component-management-and-redeployment).

## Preparing the Image

Obtain the image in either of the following ways and load it to the deployment server:

- Method 1: Download the official complete MindIE Motor image

  Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the mindie-motor card, and on the Image Download tab, download the corresponding MindIE Motor image according to the device model.
- Method 2: Install MindIE Motor in an existing image

  The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Installing MindIE Motor Based on the vllm-ascend/sglang Image](../../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md#自行制作mindie-motor镜像).

After obtaining the image, run the following command to load the image to the server:

   ```bash
   docker load -i xxxx.tar
   ```

After the image is imported, run the following command to check whether the Docker image exists:

   ```bash
   docker images
   ```

## Preparing the Service Deployment Script

Obtain the `examples` directory of the service deployment script:

- Method 1: Download the official complete MindIE Motor image

     The path inside the image is `/tmp/motor/examples`. You can run the following command to obtain it:

     ```bash
     # Define a variable IMAGE to store the image name or image ID
     IMAGE="<*image name or image ID*>"
     # Create a temporary container that is not started, and record the container ID
     cid=$(docker create "$IMAGE")
     # Copy the /tmp/motor/examples directory in the container to /home/examples
     docker cp "$cid:/tmp/motor/examples" /home/examples
     # Delete the temporary container $cid created above to clean up resources and avoid leaving useless containers
     docker rm "$cid"
     ```

- Method 2: Install MindIE Motor in an existing image

     After cloning the code repository, the deployment script is located in `MindIE-Motor/examples`. Move this directory to `/home/examples` or create a soft link to it:

     ```bash
     mv MindIE-Motor/examples /home/examples
     # Or create a soft link
     ln -s "$(pwd)/MindIE-Motor/examples" /home/examples
     ```

## Configuring Service Parameters

1. Prepare the configuration file.

    MindIE Motor provides configuration examples in [Common Models](../../../../../README.md#常用模型), which users can use directly after modifying a small number of configurations.

    For models without a typical configuration provided, see the [MindIE Motor configuration auto-generation guide](../../../../../model_configs/vllm/models/README.md) to automatically generate the user_config.json and env.json configuration files.

2. Configure the ports and deployment mode.

   In a single container, the management plane and inference processes share the host network, so you need to change the deployment mode and stagger the ports. Otherwise, a conflict occurs. For detailed parameter descriptions, see [user_config.json Configuration File Complete Parameter Description](../../../../zh/user_guide/configuration/config_reference.md):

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

   >[!NOTE] Note
   >
   >- deploy_mode must be single_container.
   >- To enable Render, KV Cache affinity scheduling, or KV pooling, complete the configuration according to the corresponding feature documents and ensure that deployment requirements such as images and ports are met. The deployment script starts the corresponding components based on the configuration.
   >    - Render: [Render tokenization deployment](../../../../zh/user_guide/features/inference_scheduling/render.md)
   >    - KV affinity: [KV Cache affinity scheduling](../../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md)
   >    - KV pooling: [KV pooling capability](../../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md)

3. Synchronize the deployment script configuration.

   Go to the examples directory, paste user_config.json and env.json from the selected model directory into the ./config directory, and then modify and save them:

   ```bash
   cd /home/examples
   mkdir -p ./config
   # Paste user_config.json and env.json from the selected model directory into the ./config directory
   vim ./config/user_config.json
   vim ./config/env.json
   ```

## Starting the Service

In the `/home/examples/deployer` directory on the deployment server, run the following command to start the service:

```bash
python3 docker_deploy.py --config_dir /home/examples/config \
  --container-name motor-single --devices 0,1 \
  --pod-ip <*local IP address of this server*> --nic-name <*local primary NIC name of this server*>
```

**Table 1** Startup parameter description

| Parameter | Description |
| :--- | :--- |
| --config_dir | Directory of the user_config.json and env.json configuration files, that is, `/home/examples/config`. |
| --container-name | Container name, which can be customized. |
| --devices | NPU card numbers mounted in this container, for example, `0,1`. If not specified, all cards on the server are mounted by default. |
| --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `src` field is the `--pod-ip` value. |
| --nic-name | Name of the NIC corresponding to `--pod-ip` of the current server.<br>You can run the `ip -4 route get <IP>` command to view it. The value after the `dev` field is the `--nic-name` value. |

>[!NOTE] Note
>If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, stop the started components according to the steps below and redeploy. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).

## Inference Verification

Send the following inference request on the deployment server to verify inference. The Coordinator inference plane listens on the address specified by `--pod-ip` at startup, not the loopback address, so `127.0.0.1` is inaccessible. For `<*local IP address of this server*>`, enter the `--pod-ip` value used when the service is started:

```bash
curl -X POST http://<*local IP address of this server*>:1025/v1/chat/completions \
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

## Component Management and Redeployment

Run `docker exec -it motor-single bash` on the host to enter the container again. The following commands are run in the container.

```bash
cd /home/examples/deployer
python3 management.py status
python3 management.py show p0
python3 management.py logs p0 -f
python3 management.py restart p0
```

Instance numbers start from 0. PD disaggregation uses names such as `p0` and `p1` (Prefill) and `d0` (Decode), and colocation uses names such as `u0` and `u1` (Union). The management plane components available are `coordinator`, `controller`, `kv-store`, `kv-conductor`, and `render`. The names actually listed by `status` prevail.

`restart p0` restarts only the NodeManager of the instance and the engine it manages, reusing the command, environment, and port plan saved during deployment. `logs` displays the console output of the component, and the native engine log directory is shown by `status`. `RUNNING` only indicates that the process is alive. Use [Inference Verification](#inference-verification) to confirm service recovery.

When `stop p0` or `restart p0` is executed, the script first confirms that the old process has exited, and then deregisters the instance with the same name from the Controller by `job_name`. After the deregistration succeeds, the new process can directly register again. This operation applies only to instances managed by a single NodeManager. If the deregistration fails, a warning is displayed in the terminal, the restart still continues, and the old record may wait for the heartbeat timeout (about 5 minutes) to be released. You can run `python3 management.py logs p0 -f` to view the registration and engine startup of the instance.

When `start`, `stop`, or `restart` is executed without a name, all registered components are operated on. After modifying the configuration, run the following commands in the container to redeploy.

```bash
cd /home/examples/deployer
python3 management.py stop
python3 docker_deploy.py --config_dir /home/examples/config --start \
  --container-name motor-single --pod-ip <*local IP address of this server*> --nic-name <*local primary NIC name of this server*>
```

After all components are stopped, the container remains resident. To delete the container, run `docker rm -f motor-single` on the host. Data in the container that is not mounted to the host is also deleted.
