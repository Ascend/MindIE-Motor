# Docker-based PD Aggregation Service Deployment on a Cloud Platform

This document is **specifically a guide for deploying Motor in cloud platform scenarios (such as ModelArts)**. If you do not need a cloud platform for Container management, see [Deploying Docker Services on Hosts](../host/pd_aggregation_deployment.md). In a cloud platform deployment, service containers are created by the user, and the Motor main process is started inside the container.

## Preparing the Image

1. Obtain the image in either of the following ways:

   - Method 1: Download the official complete MindIE Motor image

     Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image according to the device model.

   - Method 2: Installing MindIE Motor in an existing image

     The base image already has components such as CANN, vLLM, and vLLM Ascend installed. Refer to [Installing MindIE Motor Based on an Existing Image](../../../maintenance/build_motor_image_from_vllm_ascend.md) to additionally install MindIE Motor.

2. After obtaining the image, use the following command to **load the image to every server**:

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

   MindIE Motor provides a [PD aggregation configuration example](../../../../../../model_configs/vllm/pd_hybrid/README.md). The number of instances is specified by `hybrid_instances_num`, the number of containers for a single instance by `single_hybrid_instance_pod_num`, the number of cards per container by `hybrid_pod_npu_num`, the engine configuration in `motor_engine_union_config`, and the environment variables in `motor_engine_union_env`. **Copy the configuration files to the `/home/examples/config` directory**.

   ```json
   {
     "motor_deploy_config": {
       "hybrid_instances_num": 2,
       "single_hybrid_instance_pod_num": 1,
       "hybrid_pod_npu_num": 2
     }
   }
   ```

   >[!NOTE] Note
   >The preceding Motor configuration provides only one feasible model sharding example. **Users can adjust the model partitioning strategy according to actual conditions** by focusing on the parameters in the following table, but the following formula constraints must be satisfied:
   >
   > - **Number of NPU cards requested by a single aggregation instance** = `single_hybrid_instance_pod_num` × `hybrid_pod_npu_num`
   > - **Number of NPU cards required to run a single aggregation instance** = `data_parallel_size` × `tensor_parallel_size` × `pipeline_parallel_size`
   >
   > The number of requested NPU cards must be greater than or equal to the number of NPU cards required for running.

   | Configuration Item | Value Type | Value Range | Configuration Description |
   | --- | --- | --- | --- |
   | hybrid_instances_num | int | ≥ 1 | Number of aggregation instances. |
   | single_hybrid_instance_pod_num | int | ≥ 1 | Number of Pods into which one aggregation instance is split. |
   | hybrid_pod_npu_num | int | ≥ 1, up to 16 cards per Pod | Number of NPU cards used by each aggregation Pod. |
   | data_parallel_size | int | ≥ 1 | Data parallel (DP) size. |
   | tensor_parallel_size | int | ≥ 1 | Tensor parallel (TP) size. |
   | pipeline_parallel_size | int | ≥ 1 | Pipeline parallel (PP) size. |

   - Enabling the pooling feature (optional)

     Refer to the [KV Pooling Capability](../../../features/inference_scheduling/kv_cache_store/README.md) document to modify the user_config.json configuration file, and deploy an additional kv_store container in the container creation section.

   - Enabling the Render feature (optional)

     Add the following configuration to `/home/examples/config/user_config.json`:

     ```json
     {
       ...
       "motor_coordinator_config": {
         "render_config": {
           "enable": true
         }
       },
       ...
     }
     ```

     And deploy an additional Render container in the container creation section.

   - Enabling the KV affinity feature (optional)

     Refer to the [KV Cache Affinity Scheduling](../../../features/inference_scheduling/kvcache_affinity.md) document to modify the user_config.json configuration file, and deploy an additional KV Conductor container in the container creation section.

3. <a id="step0003"></a>Synchronize the startup script configuration.

   Copy the entire `/home/examples` directory **to the same path on all servers**.

## Viewing the Deployment Plan

1. On any server, run the following command.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands --start
   ```

2. The following is an example of the output:

   "1. Create Containers" represents container planning. Create containers on the corresponding servers according to this checklist. For the corresponding operations, see the guidance in the [Creating a Container](#creating-a-container) section.

   "Execute the following startup commands in each container" represents the commands for starting the service in each container. For the corresponding operations, see the guidance in the [Starting Service](#starting-service) section. The following is written assuming that pooling, Render, and KV affinity are all enabled. Containers that are not enabled do not appear.

   ```output
   Deploy inside containers. First create containers on the corresponding servers, then enter each container to run the startup commands.
   This command only prints the plan; it does not create containers or start the service.

   Two servers are expected to be used.

   1. Create containers:

   Server 1:
   - motor-ctrl: Control plane container.
   - motor-kvs: Pooling backend.
   - motor-ctrl-vllm-render: Render tokenizer.
   - motor-kvc: KV Cache index.
   - motor-u0: Aggregation inference container.

   Server 2:
   - motor-u1: Aggregation inference container.

   Execute the following startup commands in each container.

   Server 1:
     Create the control plane container motor-ctrl
     Run the following startup command inside the container
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-ctrl \
       --role coordinator,controller \
       --pod-ip "<local IP>" \
       --nic-name "<local NIC>" \
       --kv-store-ip "<local IP>" \
       --kv-conductor-ip "<IP of the server where KV Conductor is located>" \
       --render-ip "<IP of the server where Render is located>"

   Server 1:
     Create the kv_store container motor-kvs
     Run the following startup command inside the container
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-kvs \
       --role kv_store \
       --pod-ip "<local IP>" \
       --nic-name "<local NIC>" \
       --coordinator-ip "<local IP>" \
       --controller-ip "<local IP>" \
       --kv-conductor-ip "<IP of the server where KV Conductor is located>"

   Server 1:
     Create the Render container motor-ctrl-vllm-render
     Run the following startup command inside the container
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-ctrl-vllm-render \
       --role render

   Server 1:
     Create the KV Conductor container motor-kvc
     Run the following startup command inside the container
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-kvc \
       --role kv_conductor \
       --pod-ip "<local IP>" \
       --nic-name "<local NIC>" \
       --coordinator-ip "<server 1 IP>" \
       --controller-ip "<server 1 IP>"

   Server 1:
     Create the aggregation u0 container motor-u0
     Run the following startup command inside the container
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-u0 \
       --role union \
       --instance-name u0 \
       --pod-ip "<local IP>" \
       --nic-name "<local NIC>" \
       --coordinator-ip "<server 1 IP>" \
       --controller-ip "<server 1 IP>" \
       --kv-store-ip "<server 1 IP>" \
       --kv-conductor-ip "<IP of the server where KV Conductor is located>"

   Server 2:
     Create the aggregation u1 container motor-u1
     Run the following startup command inside the container
     python3 /home/examples/deployer/docker_deploy.py \
       --config_dir /home/examples/config \
       --start \
       --container-name motor-u1 \
       --role union \
       --instance-name u1 \
       --pod-ip "<local IP>" \
       --nic-name "<local NIC>" \
       --coordinator-ip "<server 1 IP>" \
       --controller-ip "<server 1 IP>" \
       --kv-store-ip "<server 1 IP>" \
       --kv-conductor-ip "<IP of the server where KV Conductor is located>"
   ```

   Do not specify `--instance-name` for `motor-kvc`. After KV affinity is enabled, the control plane, kv_store, and aggregation commands must all specify `--kv-conductor-ip`, with the address being the server where `motor-kvc` is actually created. After Render is enabled, the control plane must specify `--render-ip`. The `--start` and exit of the control plane do not start or stop these two containers.

## Creating a Container

   Create the following containers on the corresponding servers according to the container creation plan. The container names are consistent with those in the output. The templates in `examples/deployer/lib/constant.py` can be used for reference:

   | Container Type | Reference Template | Configuration Description |
   | --- | --- | --- |
   | Control plane | [ENTER_DOCKER_RUN_CTRL](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L611-L622) | Container name `motor-ctrl`. Only one needs to be created. The server where it is located is determined by the output. |
   | Aggregation | Atlas 800I A2: [ENTER_DOCKER_RUN_A2](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L448-L480)<br>Atlas 800I A3: [ENTER_DOCKER_RUN_A3](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L482-L522)<br>Ascend 950 (8 cards): [ENTER_DOCKER_RUN_A5](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L524-L561)<br>Ascend 950 (16 cards): [ENTER_DOCKER_RUN_A5_POD16](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L563-L609) | When one instance occupies only one container, the container names are `motor-u0` and `motor-u1`. When one instance is split into multiple containers, the container names are `motor-u0-0` and `motor-u0-1`. Only one container is created on each server. |
   | kv_store (optional) | [ENTER_DOCKER_RUN_KVS](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L624-L638) | Create when the output lists `motor-kvs`. Only one needs to be created. The server where it is located is determined by the output. |
   | Render (optional) | [ENTER_DOCKER_RUN_CTRL](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L611-L622) | Create when the output lists `motor-ctrl-vllm-render`. Only one needs to be created. The server where it is located is determined by the output. |
   | KV Conductor (optional) | [ENTER_DOCKER_RUN_CTRL](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L611-L622) | Create when the output lists `motor-kvc`. Only one needs to be created. The server where it is located is determined by the output. |

   When creating a container, you must mount the service startup script folder into the container (for example, `-v /home/examples:/home/examples`). After creation, enter the container:

   ```bash
   docker exec -it <container name> bash
   ```

## Starting Service

According to the deployment plan, enter the corresponding container, run the startup command, and modify the parameters as described in the following table. Run the command only once in each aggregation container.

By default, one server deploys only one aggregation inference container. To **deploy multiple aggregation inference instances on one server (for small models only)**, see [Deploying Multiple Inference Instances in the Same Container](#deploying-multiple-inference-instances-in-the-same-container).

| Option | Description |
| :--- | :--- |
| --start | Starts the service in the current container. |
| --container-name | Name of the current container, which must be consistent with the name used when creating the container. |
| --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get 1.1.1.1` command to view it. The value after the `src` field is the `--pod-ip` value. |
| --nic-name | Name of the primary NIC corresponding to the current server.<br>You can run the `ip -4 route get 1.1.1.1` command to view it. The value after the `dev` field is the `--nic-name` value. |
| --coordinator-ip/--controller-ip | IP address of the server where the control plane is located. The output example shows server 1. Modify it according to the actual deployed machine. |
| --kv-store-ip | IP address of the server where kv_store is located. The output example shows server 1. Modify it according to the actual deployed machine. |
| --kv-conductor-ip | IP address of the server where KV Conductor is located. After KV affinity is enabled, this is required for the control plane, kv_store, and aggregation containers. Modify it according to the machine where `motor-kvc` is actually created. |
| --render-ip | IP address of the server where Render is located. The output example shows server 1. Modify it according to the actual deployed machine. |

>[!NOTE] Note
>If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making changes, run `Ctrl+C` in the terminal to stop the service and then restart it. For more details on locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../../troubleshooting_guide.md).

## Inference Verification

After the service is ready, use the following command to send an inference request.

The following HTTP example applies to an isolated test environment with inference TLS disabled. When inference TLS is enabled, use an HTTPS address matching the domain name or IP covered by the service certificate to access the Coordinator inference port, and use `curl --cacert` to specify the CA certificate that issued the service certificate.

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

After enabling pooling, send another request with a prompt of no fewer than 128 tokens. After the request succeeds, check `Keys` in the kv_store log. A change from 0 to a value greater than 0 indicates that the blocks have been pooled. Example log path:

```text
/home/examples/motor_workspace/motor-kvs/kvs/log/docker-kv_store-<timestamp>.log
```

## Terminating and Redeploying the Service

Running `Ctrl+C` in the terminal terminates the service but does not exit the container. After the service is terminated, the following prompt is displayed to facilitate redeployment.

```output
The service in the container has been terminated. You can run the following command to redeploy the service.
python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --start --container-name motor-u0 --role union --instance-name u0 --pod-ip <local IP address> --nic-name <local primary NIC name>
Running log: examples/motor_workspace/motor-u0/u0/log/docker-union-u0-<timestamp>.log
```

## Tuning Guide

### How to Adjust Container Mounts

The template for creating a container is for reference only. When adjusting mounts, add or remove `-v` in the `docker run` command. When creating a container on a cloud platform, adjust the mount configuration on the platform. The host path must actually exist.

### Deploying Multiple Inference Instances in the Same Container

You can execute multiple `--start` commands in one container, each starting one inference instance. Each command uses a different `--instance-name` and `--devices`, and staggers the ports. Open a separate window for each command. The `--start --devices` of an engine role writes the same string of card numbers to `MOTOR_START_DEVICES` of the current process, so the next `--start` and Ctrl+C reclaim only this instance; the control plane or a `--start` without `--devices` still reclaims all Motor/vLLM processes in the container.

The following example deploys 2 aggregation instances in 1 container, with the container mounting cards `0,1,2,3`. Aggregation `u0` uses `0,1`, and aggregation `u1` uses `2,3`.

1. Create a container.

   Execute once on the host. This container mounts the cards to be used by the two instances. The control plane still creates a separate container, which is executed according to the output of [Viewing the Deployment Plan](#viewing-the-deployment-plan).

   --devices: The cards to be mounted by this container for the two instances.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --create \
     --container-name motor-hybrid \
     --devices 0,1,2,3
   ```

2. Enter the container.

   ```bash
   docker exec -it motor-hybrid bash
   ```

3. Run the aggregation u0 startup command.

   Add the following five parameters additionally.

   - --devices: Card numbers used by this instance. Other instances in the same container must not overlap.
   - --node-manager-port: NodeManager port. Stagger within the same container, for example, 4026 and 4226.
   - --data-parallel-rpc-port: Data parallel RPC port. Stagger within the same container, for example, 9000 and 9200.
   - --base-port: Engine endpoint starting port, which will occupy a subsequent range of ports. Stagger within the same container, for example, 10000 and 12000.
   - --kv-port: KV transfer starting port, which will occupy a subsequent range of ports. Stagger within the same container, for example, 21000 and 23000.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-hybrid \
     --role union \
     --instance-name u0 \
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

4. Run the aggregation u1 startup command.

   Open a new window, enter the container, and run the following command, adding the following five parameters additionally.

   - --devices: Card numbers used by this instance. Other instances in the same container must not overlap.
   - --node-manager-port: NodeManager port. Stagger within the same container, for example, 4026 and 4226.
   - --data-parallel-rpc-port: Data parallel RPC port. Stagger within the same container, for example, 9000 and 9200.
   - --base-port: Engine endpoint starting port, which will occupy a subsequent range of ports. Stagger within the same container, for example, 10000 and 12000.
   - --kv-port: KV transfer starting port, which will occupy a subsequent range of ports. Stagger within the same container, for example, 21000 and 23000.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-hybrid \
     --role union \
     --instance-name u1 \
     --pod-ip "<local IP>" \
     --nic-name "<local NIC>" \
     --coordinator-ip "<server 1 IP>" \
     --controller-ip "<server 1 IP>" \
     --devices 2,3  \
     --node-manager-port 4226  \
     --data-parallel-rpc-port 9200  \
     --base-port 12000  \
     --kv-port 23000
   ```
