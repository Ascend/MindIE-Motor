# Cloud Platform-Based PD-Colocated Service Deployment

This document **provides guidance on Motor deployment specifically for cloud platform scenarios (for example, the ModelArts platform)**. If containers do not need to be managed by a cloud platform, see [Host-Based Docker Service Deployment Guide](../host/pd_aggregation_deployment.md). In cloud platform deployment, service containers are created by the user, and the Motor main process is started in the containers.

## Preparing the Image

1. Obtain the image in either of the following ways:

   - Method 1: Download the official complete MindIE Motor image

     Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the mindie-motor card, and on the Image Download tab, download the corresponding MindIE Motor image according to the device model.

   - Method 2: Install MindIE Motor in an existing image

     The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Installing MindIE Motor Based on an Existing Image](../../../../../zh/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).

2. After obtaining the image, run the following command to **load the image to each server**:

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

   MindIE Motor provides [PD colocation configuration examples](../../../../../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/README.md). The number of instances is specified by `hybrid_instances_num`, the number of containers of a single instance by `single_hybrid_instance_pod_num`, the number of cards of each container by `hybrid_pod_npu_num`, the engine configuration in `motor_engine_union_config`, and the environment variables in `motor_engine_union_env`. **Copy the configuration files to the /home/examples/config directory**.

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
   >The preceding Motor configuration provides only one feasible model sharding example. **Users can adjust the model partitioning strategy based on actual conditions** by focusing on the parameters in the following table, but the following formula constraints must be met:
   >
   > - **Number of NPU cards requested by a single colocation instance** = `single_hybrid_instance_pod_num` × `hybrid_pod_npu_num`
   > - **Number of NPU cards required to run a single colocation instance** = `data_parallel_size` × `tensor_parallel_size` × `pipeline_parallel_size`
   >
   > When the PCP parallel degree is greater than `1`, calculating the number of NPU cards required to run a single colocation instance also requires multiplying by the PCP parallel degree of the instance (`prefill_context_parallel_size`). DCP does not require additional cards. When PCP is disabled, DCP reuses the cards in the TP group, and the TP parallel degree must be an integer multiple of the DCP parallel degree. When PCP and DCP are both enabled, see the related description of the inference engine for the specific configuration constraints. The number of NPU cards requested by a single colocation instance must be greater than or equal to the number of NPU cards required to run that instance.

   | Configuration Item | Value Type | Value Range | Configuration Description |
   | --- | --- | --- | --- |
   | hybrid_instances_num | int | ≥1 | Number of colocation instances. |
   | single_hybrid_instance_pod_num | int | ≥1 | Number of Pods into which 1 colocation instance is split. |
   | hybrid_pod_npu_num | int | ≥1, up to 16 cards per Pod | Number of NPU cards used by each colocation Pod. |
   | data_parallel_size | int | ≥1 | Data parallel (DP) size. |
   | tensor_parallel_size | int | ≥1 | Tensor parallel (TP) size. |
   | pipeline_parallel_size | int | ≥1 | Pipeline parallel (PP) size. |
   | prefill_context_parallel_size | int | ≥1 | Prefill context parallel degree (PCP) |
   | decode_context_parallel_size | int | ≥1 | Decode context parallel degree (DCP) |

   **NOTE**: To enable Render, KV Cache affinity scheduling, or KV pooling, complete the configuration according to the corresponding feature documents and ensure that deployment requirements such as images and ports are met. The deployment script starts the corresponding components based on the configuration.

   - Render: [Render tokenization deployment](../../../../../zh/user_guide/features/inference_scheduling/render.md)
   - KV affinity: [KV Cache affinity scheduling](../../../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md)
   - KV pooling: [KV pooling capability](../../../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md)

3. <a id="step0003"></a>Synchronize the startup script configuration.

   Copy the entire /home/examples directory **to the same path on all servers**.

## Viewing the Deployment Plan

1. On any server, run the following command.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py --config_dir /home/examples/config --show-commands --start
   ```

2. The output example is as follows:

   "1. Create containers" indicates the container plan. Create containers on the corresponding servers according to this checklist. For the corresponding operations, see the instructions in the [Creating Containers](#creating-containers) section.

   "Run the following startup commands in each container" indicates the commands for starting the service in each container. For the corresponding operations, see the instructions in the [Starting the Service](#starting-the-service) section.

   ```output
   In-container deployment. Create containers on the corresponding servers first, and then enter the containers to run the startup commands.
   This command only prints the plan. It does not create containers or start services.

   Two servers are expected to be used.

   1. Create containers:

   Server 1:
   - motor-ctrl: management plane container (the Coordinator, Controller, Render, KV Conductor, kv_store, and other components are deployed in the same container).
   - motor-u0: colocation inference container.

   Server 2:
   - motor-u1: colocation inference container.

   Run the following startup commands in each container.

   Server 1:
   Create the management plane container motor-ctrl (the Coordinator, Controller, Render, KV Conductor, kv_store, and other components are deployed in the same container)
   Run the following startup commands in the container
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-ctrl \
     --role management \
     --pod-ip "<*local IP of this server*>" \
     --nic-name "<*local NIC of this server*>"

   Server 1:
   Create the colocation u0 container motor-u0
   Run the following startup commands in the container
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-u0 \
     --role union \
     --instance-name u0 \
     --pod-ip "<*local IP of this server*>" \
     --nic-name "<*local NIC of this server*>" \
     --coordinator-ip "<*server 1 IP*>" \
     --controller-ip "<*server 1 IP*>"

   Server 2:
   Create the colocation u1 container motor-u1
   Run the following startup commands in the container
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-u1 \
     --role union \
     --instance-name u1 \
     --pod-ip "<*local IP of this server*>" \
     --nic-name "<*local NIC of this server*>" \
     --coordinator-ip "<*server 1 IP*>" \
     --controller-ip "<*server 1 IP*>"
   ```

## Creating Containers

   According to the deployment plan, create the following containers on the corresponding servers. The container names are the same as those in the command output. The templates in `examples/deployer/lib/constant.py` are for reference:

   | Container Type | Reference Template | Configuration Description |
   | --- | --- | --- |
   | Management plane | [ENTER_DOCKER_RUN_CTRL](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L666-L678) | Container name `motor-ctrl`; only one needs to be created. The Coordinator, Controller, and, when enabled, Render, KV Conductor, and kv_store are all in this container. The server is subject to the command output. |
   | Colocation | Atlas 800I A2: [ENTER_DOCKER_RUN_A2](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L499-L532)<br>Atlas 800I A3: [ENTER_DOCKER_RUN_A3](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L534-L575)<br>Ascend 950 (8 cards): [ENTER_DOCKER_RUN_A5](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L577-L615)<br>Ascend 950 (16 cards): [ENTER_DOCKER_RUN_A5_POD16](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/lib/constant.py#L617-L664) | When 1 instance occupies only 1 container, the container names are `motor-u0` and `motor-u1`. When 1 instance is split into multiple containers, the container names are `motor-u0-0` and `motor-u0-1`. Only 1 container is created on each server. |

   When creating containers, the service startup script folder must be mounted into the container (for example, `-v /home/examples:/home/examples`). After the creation is complete, enter the container:

   ```bash
   docker exec -it <*container name*> bash
   ```

## Starting the Service

According to the deployment plan, enter the corresponding containers to run the startup commands, and modify the parameters according to the following table. Each colocation inference container is executed only once.

By default, only one colocation inference container is deployed on one server. To **deploy multiple colocation inference instances on one server (for small models only)**, see [Deploying Multiple Inference Instances in the Same Container](#deploying-multiple-inference-instances-in-the-same-container).

| Parameter | Description |
| :--- | :--- |
| --start | Starts the service in the current container. |
| --container-name | Current container name, which is the same as that used when creating the container. |
| --pod-ip | IP address of the current server.<br>You can run the `ip -4 route get 1.1.1.1` command to view it. The value after the `src` field is the `--pod-ip` value. |
| --nic-name | Name of the primary NIC of the current server.<br>You can run the `ip -4 route get 1.1.1.1` command to view it. The value after the `dev` field is the `--nic-name` value. |
| --coordinator-ip/--controller-ip | IP address of the server where the management plane container is located. |

If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, restart the service according to the start/stop method of the component. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../../troubleshooting_guide.md).

## Inference Verification

Send the following inference request on the server where the management plane is deployed to verify inference:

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
{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}
```

After KV pooling is enabled, send another request with a prompt of no less than 128 tokens. After the request succeeds, check `Keys` in the kv_store logs. A change from 0 to greater than 0 indicates that the block has entered the pool. When the management plane is started, the KV Store section prints the log directory, and the standard output is in `console.log` in that directory.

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
python3 /home/examples/deployer/management.py logs u0 -f
python3 /home/examples/deployer/management.py stop u0
python3 /home/examples/deployer/management.py start u0
```

Press `Ctrl+C` to exit log tracking. When redeploying an engine, stop the instance with the same name first. Other instances in the same container can continue running only when both parties have specified non-overlapping devices through `--devices`. Multi-container deployment still relies on the Controller's heartbeat timeout to clean up old instances. After an immediate restart, it may take about 5 minutes before re-registration.

## Tuning Guide

### How to Adjust Container Mounting

The container creation template is for reference only. When adjusting mounting, add or remove `-v` in the `docker run` command. When a cloud platform creates containers, adjust the mounting in the platform mounting configuration. The host paths must actually exist.

### Deploying Multiple Inference Instances in the Same Container

Multiple `--start` commands can be executed in one container, each starting one inference instance. Each command uses a different `--instance-name` and `--devices`, with ports staggered. They can be executed in sequence in the same terminal. When stopping or restarting, specify the instance name to avoid operating on all instances.

The following uses deploying 2 colocation instances in one container as an example. The container mounts cards `0,1,2,3`. Colocation `u0` uses `0,1`, and colocation `u1` uses `2,3`.

1. Create the container.

   Run this once on the host. This container mounts the cards used by the two instances. The management plane still creates a separate container, as displayed in [Viewing the Deployment Plan](#viewing-the-deployment-plan).

   --devices: cards used by the two instances mounted in this container.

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

3. Run the colocation u0 startup command.

   Add the following five parameters:

   - --devices: card numbers used by this instance, which cannot overlap with other instances in the same container.
   - --node-manager-port: NodeManager port, staggered in the same container, for example, 4026 and 4226.
   - --data-parallel-rpc-port: data parallel RPC port, staggered in the same container, for example, 9000 and 9200.
   - --base-port: starting port of the engine endpoint, which also occupies a subsequent range of ports. Stagger them in the same container, for example, 10000 and 14000.

   >[!NOTE] Note
   >`--kv-port` (starting port of KV transfer, which also occupies a subsequent range of ports, for example, 21000 and 23000) is an optional parameter. It needs to be added and staggered in the same container only when `kv_transfer_config` is configured in `motor_engine_union_config.engine_config` of `user_config.json`. The default PD colocation configuration does not contain `kv_transfer_config`, and passing this parameter causes the pre-check to exit with an error before startup.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-hybrid \
     --role union \
     --instance-name u0 \
     --pod-ip "<*local IP of this server*>" \
     --nic-name "<*local NIC of this server*>" \
     --coordinator-ip "<*server 1 IP*>" \
     --controller-ip "<*server 1 IP*>" \
     --devices 0,1 \
     --node-manager-port 4026 \
     --data-parallel-rpc-port 9000 \
     --base-port 10000
   ```

4. Run the colocation u1 startup command.

   Run the following command in the same container, adding the following four parameters (if `kv_transfer_config` is configured in `user_config.json`, add `--kv-port` as well and stagger it with `u0`).

   - --devices: card numbers used by this instance, which cannot overlap with other instances in the same container.
   - --node-manager-port: NodeManager port, staggered in the same container, for example, 4026 and 4226.
   - --data-parallel-rpc-port: data parallel RPC port, staggered in the same container, for example, 9000 and 9200.
   - --base-port: starting port of the engine endpoint, which also occupies a subsequent range of ports. Stagger them in the same container, for example, 10000 and 14000.

   ```bash
   python3 /home/examples/deployer/docker_deploy.py \
     --config_dir /home/examples/config \
     --start \
     --container-name motor-hybrid \
     --role union \
     --instance-name u1 \
     --pod-ip "<*local IP of this server*>" \
     --nic-name "<*local NIC of this server*>" \
     --coordinator-ip "<*server 1 IP*>" \
     --controller-ip "<*server 1 IP*>" \
     --devices 2,3 \
     --node-manager-port 4226 \
     --data-parallel-rpc-port 9200 \
     --base-port 14000
   ```
