# PD Aggregation Service Deployment (Based on the vLLM Inference Engine)

This document describes PD aggregation service deployment (based on the vLLM Inference Engine), which deploys Prefill and Decode instances in the same type of native engine instance and has the Coordinator distribute requests in the `single_node` scheduling mode. It covers image preparation, configuration of `user_config.json` and `env.json`, deployment commands, viewing status and logs, scaling, and uninstallation. It is intended for users who need to quickly verify or deploy a PD aggregation service at a small or medium scale.

## Scenario Introduction

### Introduction to PD Aggregation

PD aggregation deploys Prefill and Decode instances in the same type of native engine instance. During deployment, the two roles, prefill and decode, are no longer started separately; instead, the `union` role carries the complete inference capability. The Coordinator distributes requests to available union instances in the `single_node` scheduling mode.

Compared with [PD Disaggregation Service Deployment](../README.md#k8s-pd-disaggregation), PD aggregation eliminates the P/D role splitting and the KV cross-role transfer configuration, and is suitable for scenarios such as quick verification, small- and medium-scale services, limited resources, or when independent planning of the P/D instance ratio is not yet required. If the service requires separate resource planning for the Prefill and Decode phases, independent scaling, or the use of PD disaggregation-related capabilities, PD disaggregation service deployment is recommended.

### Deployment Entry Points and Process

The deployment process revolves around three entry points:

- The `user_config.json` configuration file: the overall configuration for deployment and services. For PD aggregation, focus on the `hybrid_*` fields, the `motor_engine_union_config` field, and the `single_node` scheduling mode of the Coordinator.
- The `env.json` configuration file: environment variables for each component. For PD aggregation, the native engine environment variables are configured in the `motor_engine_union_env` field.
- The `deploy.py` deployment script: reads the `user_config.json` and `env.json` configuration files, generates K8s YAML files, updates the startup scripts, creates ConfigMaps, and runs "kubectl apply".

**Deployment methods**:

- (Recommended) CRD method (`infer_service_set`): PD aggregation uses the CRD method (`infer_service_set`) by default, and the aggregation instances are started by the `union` role in `InferServiceSet`.
- RBG method (`rbg`): the aggregation instances are started by the `union` role in `RoleBasedGroup`, and HPA can be connected through `RoleBasedGroupScalingAdapter`.
- Multi-YAML deployment method: explicitly set the `motor_deploy_config.deploy_mode` field to `multi_deployment`.

### Restrictions and Constraints

- This feature is supported on Atlas 800I A2s and Atlas 800I A3s.
- The supported model range is the same as that of the selected inference engine. For details, see the [model support list](https://www.hiascend.com/developer/models).
- `hybrid_instances_num` indicates the number of union instances. During scaling, only this field can be modified.
- `hybrid_pod_npu_num`, the parallelism parameters, and the model path must be consistent with the actual hardware resources and the model weight path.
- For the CRD method, the MindCluster InferServiceSet CRD and the corresponding controller must be installed in the cluster in advance.
- For the RBG method, the `RoleBasedGroup`, `RoleInstanceSet`, `RoleInstance`, `RoleBasedGroupScalingAdapter`, and `CoordinatedPolicy` CRDs and their corresponding controllers must be installed in the cluster in advance. For details about the preparations, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md).
- The RBG method does not support ScaleP2D or container snapshots; automatic scaling and manual scaling of the union role cannot be used at the same time. For complete restrictions, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md).

### Hardware Environment

The hardware environments supported by PD aggregation deployment are as follows.

**Table 1** Hardware list supported by PD aggregation deployment

| Type | Model | Memory |
|------|------|------|
| Server | Atlas 800I A2 | 32 GB/64 GB |
| Server | Atlas 800I A3 | 64 GB |

>[!NOTE] Note
>
>- The cluster must have parameter-plane interconnection, that is, the ports corresponding to the server NPU cards are in the same VLAN and can communicate with each other through RoCE.
>- To ensure stable service running, users should strictly control the permissions of self-created Pods to prevent high-privilege Pods from modifying MindIE internal parameters and causing exceptions.

## Preparing the Image

Before deploying the PD aggregation service, prepare a usable inference image on each compute node.

- Method 1: Download the official complete MindIE Motor image

  Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image based on the device model.
- Method 2: Install MindIE Motor in an existing image

  The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Building a MindIE Motor Image Yourself](../../maintenance/build_motor_image_from_vllm_ascend.md#building-a-mindie-motor-image-yourself).

After obtaining the image, use the following command to load the image to the server:

   ```bash
   docker load -i xxxx.tar
   ```

After the image is imported, use the following command to check whether the Docker image exists:

   ```bash
   docker images
   ```

>[!NOTE] Note
>
>All K8s nodes participating in the deployment must be able to load or pull the image specified by `image_name` locally. Otherwise, the Pod may be in the ImagePullBackOff or ErrImagePull state because the image is unavailable.

## Deployment Directory Structure

Upload the examples directory in this repository to the master node of the K8s cluster. The examples directory can be obtained in either of the following two ways:

- Obtain from this code repository: upload the examples directory under the repository root to the master server.

- Obtain from the container image: if the complete code repository is unavailable but the MindIE Motor inference image has been pulled, use the example directory preinstalled in the image. The path is /tmp/motor/examples (the directory structure is consistent with the examples directory in the repository).

  Run the following commands on the machine where the image has been pulled (replace `IMAGE` with the actual image name or image ID, which can be consistent with the value of the motor_deploy_config.image_name field in the user_config.json configuration file):

  ```bash
  # Define a variable IMAGE that stores the image name or image ID
  IMAGE="<image name or image ID>"
  # Create a temporary container that is not started, and record the container ID
  cid=$(docker create "$IMAGE")
  # Copy the /tmp/motor/examples directory in the container to the current directory on the host
  docker cp "$cid:/tmp/motor/examples" ./examples
  # Delete the temporary container $cid created above to release resources and avoid leaving useless containers
  docker rm "$cid"
  ```

  >[!NOTE] Note
  >If Podman commands are used, replace `docker` with `podman` in the preceding commands.

The main file and directory structure related to PD aggregation deployment in the examples directory is as follows:

```text
examples/
├── deployer/                  # Deployment tool directory
│   ├── deploy.py              # Deployment entry script
│   ├── delete.sh              # Uninstallation script
│   ├── show_log.sh            # Log viewing script
│   ├── yaml_template/         # K8s YAML template
│   ├── startup/               # Startup script
│   ├── log_collect/           # Log collection
│   └── output_yamls/          # Generated YAML output directory
└── model_configs/
    └── vllm/
        └── pd_hybrid/
            ├── user_config.json   # PD aggregation user configuration example
            ├── env.json           # PD aggregation environment variable configuration example
            └── README.md          # Example description
```

- For the PD aggregation example configuration, see the [PD Aggregation Deployment Example](../../../../../model_configs/vllm/pd_hybrid/README.md).
- For details about how to use the deployment tool, see the [Deployer Deployment Tool](../../../../../examples/deployer/README.md).

## Configuration Files

### Configuring the user_config.json File

For PD aggregation, you can directly refer to the model_configs/vllm/pd_hybrid/user_config.json file in the code repository for configuration.

**motor_deploy_config**

The parameters under the motor_deploy_config field are mainly used for deployment- and resource-related configuration. The configuration example is as follows:

```json
"motor_deploy_config": {
  "deploy_mode": "infer_service_set",
  "hybrid_instances_num": 1,
  "single_hybrid_instance_pod_num": 1,
  "hybrid_pod_npu_num": 2,
  "image_name": "",
  "job_id": "mindie-motor",
  "hardware_type": "800I_A3",
  "weight_mount_path": "/mnt/weight/"
}
```

**Table 2** Description of motor_deploy_config field parameters

| Configuration Item | Type | Description |
|--------|------|------|
| deploy_mode | string | Deployment mode. If this item is not configured, the default value is infer_service_set.<br>For PD aggregation, the infer_service_set method is recommended. |
| hybrid_instances_num | int | Number of union instances. For InferServiceSet / multi_deployment, the value ranges from 1 to 16; for the initial RBG deployment, 0 is allowed, and after manual scaling it must be at least 1. |
| single_hybrid_instance_pod_num | int | Number of Pods corresponding to a single union instance, greater than or equal to 1. |
| hybrid_pod_npu_num | int | Number of NPU cards occupied by a single union Pod. |
| image_name | string | Name of the inference image, which must contain the MindIE Motor and inference engine runtime environment. |
| job_id | string | Name of the deployment task, which is also used as the K8s namespace, for example, mindie-motor. |
| hardware_type | string | Hardware type. The value is 800I_A2, 800I_A3, or Ascend950. |
| weight_mount_path | string | Mount path of the model weights on the host. The model in the container must be consistent with this mount path. |

#### Deploying in RBG Mode

To use the RBG method, change `deploy_mode` to `rbg` and add `rbg_config`. Keep the other PD aggregation configurations unchanged:

```json
"motor_deploy_config": {
  "deploy_mode": "rbg",
  "job_id": "mindie-motor",
  "rbg_config": {
    "name": "vllm",
    "logical_service_name": "vllm",
    "gang_scheduling": true,
    "scheduler_name": "volcano",
    "restart_policy_by_role": {
      "union": "RecreateRoleInstanceOnPodRestart"
    },
    "coordinated_policy": {
      "policies": [
        {
          "name": "engine-scaling",
          "roles": ["union"],
          "strategy": {
            "scaling": {
              "maxSkew": "100%",
              "progression": "OrderReady"
            }
          }
        }
      ]
    }
  }
}
```

`rbg_config` field descriptions (for the complete configuration, see [Configuration Parameters](../../configuration/config_reference.md#motor_deploy_config)):

| Field | Meaning |
|------|------|
| `name` | The RoleBasedGroup resource name. When not configured, `logical_service_name` is used; when neither is configured, `vllm` is used ultimately. |
| `logical_service_name` | The logical name of the business Service, defaulting to `vllm`. Both names must be Kubernetes DNS labels of no more than 63 characters. |
| `restart_policy_by_role` | Whether to recreate the entire RoleInstance when a Pod restarts, set by engine Role (here `union`). Available values are `None` and `RecreateRoleInstanceOnPodRestart`. A Role with DP domain scale-in enabled must use `None`. |
| `gang_scheduling` | Whether to enable group-level Gang Scheduling. It defaults to `true` for the first deployment, and Volcano is required when enabled. |
| `scheduler_name` | The Pod scheduler name. It defaults to `volcano` for the first deployment. `default-scheduler` can be used only when Gang Scheduling is disabled and there are no Ascend hardware scheduling annotations. |
| `coordinated_policy` | An optional Role coordination policy for scaling/rolling updates. When omitted for the first deployment, a default CoordinatedPolicy with the same name is generated. HPA auto scaling is configured separately through the top-level `scaling_policy`. |

Only the RBG-specific fields are layered in here. You must keep the `hardware_type`, `hybrid_pod_npu_num`, `single_hybrid_instance_pod_num`, and engine parallel parameters from the original configuration; do not uniformly change them to the example values. When `gang_scheduling` and `scheduler_name` are omitted, Volcano Gang Scheduling is enabled by default for the first deployment.

When using an Atlas 800I A3 (`800I_A3`) or an Ascend 950PR&950DT series product (`Ascend950`), RBG generates the `sp-block` hardware scheduling annotation, so you must use `scheduler_name: volcano`. Selecting a supernode affinity scheduling policy is not currently supported, and the `union` role does not provide a custom `nodeSelector` configuration entry either. A2 can use the default Volcano; if the cluster does not use Gang Scheduling, you can explicitly configure `gang_scheduling: false` and `scheduler_name: default-scheduler`.

`rbg_config.name` and `logical_service_name` must be Kubernetes DNS labels of no more than 63 characters, and default to `vllm` when not configured. `hybrid_instances_num` maps to the `replicas` of the union Role, and `single_hybrid_instance_pod_num` indicates the number of Pods contained in each RoleInstance.

**motor_coordinator_config**

In the PD aggregation scenario, the Coordinator scheduling mode does not need to be configured. The Coordinator automatically selects PDHybridRouter based on the running union instances.

**Configuration example (default load balancing)**:

```json
"motor_coordinator_config": {}
```

**Configuration example (KV Cache affinity scheduling, optional)**:

When KV Cache affinity scheduling is enabled, modify the motor_coordinator_config and motor_engine_union_config fields in the model_configs/vllm/pd_hybrid/user_config.json configuration file as shown in the following example, and add the kv_conductor_config field. For details, see [KV Cache Affinity Scheduling](../../features/inference_scheduling/kvcache_affinity.md).

```json
"motor_coordinator_config": {
  "scheduler_config": {
    "scheduler_type": "kv_cache_affinity",
    "kv_affinity": {
      "mode": "unified",
      "load_weight": 1.0
    }
  }
}
```

**Table 3** Description of KV Cache affinity scheduling parameters

| Configuration Item | Type | Description |
|--------|------|------|
| scheduler_config.scheduler_type | string | Scheduling type. The default value is load_balance.<br>When KV Cache affinity scheduling is enabled, set it to kv_cache_affinity. |
| scheduler_config.kv_affinity.mode | string | KV affinity sub-policy.<ul><li>unified (default)</li><li>load_gated</li></ul> |
| scheduler_config.kv_affinity.load_weight | float | Load weight in unified mode. The default value is 1.0. |
| scheduler_config.kv_affinity.overlap_credit | float | Discount coefficient of the cached prefix on the prefill cost. The default value is 1.0. |
| scheduler_config.kv_affinity.prefill_load_scale | float | Prefill cost weight in unified mode. The default value is 1.0. |
| scheduler_config.kv_affinity.load_gate_topn | int | Minimum number of load endpoints retained in load_gated mode. When the value is 0, it falls back to 2. |
| scheduler_config.kv_affinity.w_npu / w_cpu / w_disk | float | Weights of hit blocks in mutually exclusive media. The default value is 1.0/1.0/0.0. |
| scheduler_config.kv_affinity.hit_rate_threshold | float | Affinity hit rate threshold, in the range [0, 1]. The default value 0 indicates that the threshold is disabled.<br>When the value is greater than 0, affinity is used only if the maximum prefix hit rate is higher than the threshold; otherwise, load balancing is used. |

**motor_engine_union_config**

The motor_engine_union_config field is used to configure the PD aggregation native engine. Its structure is similar to that of the motor_engine_prefill_config/motor_engine_decode_config fields in PD disaggregation, but the two engine sets for P and D do not need to be configured separately, and the producer/consumer roles of the kv_transfer_config field do not need to be configured. The configuration example is as follows.

```json
"motor_engine_union_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "enable_expert_parallel": false,
    "data_parallel_rpc_port": 9000,
    "enforce-eager": true,
    "max_model_len": 2048
  }
}
```

**Table 4** Description of motor_engine_union_config field parameters

| Configuration Item | Type | Description |
|--------|------|------|
| engine_type | string | Engine type, for example, vllm. |
| engine_config | object | Engine-related configuration, including model information, parallelism strategy, and engine-native parameters. |
| engine_config.served_model_name | string | Model name exposed to external services. |
| engine_config.model | string | Model weights path in the container, which must be consistent with the path after the `weight_mount_path` is mounted. |
| engine_config.gpu_memory_utilization | float | Upper limit of the NPU memory usage ratio, in the range [0, 1]. |
| engine_config.data_parallel_size | int | Data parallel size. |
| engine_config.tensor_parallel_size | int | Tensor parallel size. |
| engine_config.pipeline_parallel_size | int | Pipeline parallel size. |
| engine_config.enable_expert_parallel | bool | Whether to enable EP. |
| engine_config.data_parallel_rpc_port | int | RPC port on the DP side. |
| engine_config.max_model_len | int | Maximum model context length. |
| engine_config.kv-events-config | object | Configures KV event publishing when KV Cache affinity is enabled (see [KV Cache Affinity Deployment](../../features/inference_scheduling/kvcache_affinity.md)). |
| engine_config.enable-prefix-caching | bool | It is recommended to enable prefix caching when KV Cache affinity is enabled. |
| Other keys | - | Engine-native parameters. Fill them in directly according to the documentation of the selected engine. |

>[!NOTE] Note
>When KV Cache affinity scheduling is enabled, the Coordinator automatically merges prefill_kv_event_config from the motor_engine_union_config.engine_config.kv-events-config field, and the motor_engine_prefill_config field does not need to be configured again. In addition, the kv_conductor_config field (containing at least the http_server_port parameter) must be configured at the root node of the user_config.json configuration file.

### Configuring the env.json File

For PD aggregation, you can directly refer to the model_configs/vllm/pd_hybrid/env.json file in the code repository for configuration. The environment variables of the PD aggregation native engine are configured in the motor_engine_union_env field. The configuration example is as follows.

```json
{
  "version": "2.0.0",
  "motor_common_env": {
    "CANN_INSTALL_PATH": "/usr/local/Ascend",
    "MOTOR_LOG_ROOT_PATH": "/root/ascend/log"
  },
  "motor_engine_union_env": {
    "HCCL_BUFFSIZE": 200,
    "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
    "HCCL_OP_EXPANSION_MODE": "AIV",
    "OMP_PROC_BIND": "false",
    "OMP_NUM_THREADS": 100,
    "ASCEND_BUFFER_POOL": "0:0"
  }
}
```

**Table 5** Description of key parameters in the env.json file

| Configuration Item | Description |
|--------|------|
| motor_common_env | Environment variables shared by all components, such as the CANN installation path and the log root directory. |
| motor_engine_union_env | NPU, HCCL, OMP, and other environment variables of union instances, which can be tuned based on the server model and the model. |

Save the file after modification. You do not need to manually modify the startup script; the next time deploy.py is executed, the preceding environment variables are regenerated and injected.

## Deploying the Service

### Security and Permission Notes

- It is recommended that the deployment script be executed by the K8s cluster administrator to avoid the risk of arbitrary command execution or container escape caused by tampering with the script or configuration.
- The write, update, and delete permissions of MindIE-related ConfigMaps (for example, motor-config) must be strictly controlled.
- When modifying YAML templates, use secure images and secure mount paths, and avoid soft links, dangerous system paths, and service-sensitive paths.

### Prerequisites

- Kubernetes, MindCluster, the NPU driver, and firmware have been set up as described in [Environment Preparation](../../environment_preparation.md).
- When using the RBG backend, the `RoleBasedGroup`, `RoleInstanceSet`, `RoleInstance`, `RoleBasedGroupScalingAdapter`, and `CoordinatedPolicy` CRDs and their corresponding controllers have been installed; when default Gang Scheduling is enabled, Volcano must also be installed. For details about the preparations, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md). You can run the following command to confirm that the resources are registered:

  ```bash
  kubectl api-resources | grep -E 'rolebasedgroup|roleinstanceset|roleinstance|coordinatedpolicy'
  ```

- A namespace with the same name as `job_id` has been created, for example:

  ```bash
  kubectl create namespace mindie-motor
  ```

- The model weights on the host have been placed in the path specified by the weight_mount_path parameter (for example, /mnt/weight/).
- The inference image specified by image_name has been prepared on each compute node.

### Deployment Commands

In the `examples/deployer` directory, you can start the service in either of the following ways. All deployment backends (including RBG) perform a security precheck before startup and `--dry-run` preview.

- Method 1: Specify the configuration directory (recommended)

  ```bash
  cd examples/deployer
  python3 deploy.py --config_dir ../../model_configs/vllm/pd_hybrid
  ```

  >[!NOTE] Note
  >If you only need to check the YAML generation, add the `--dry-run` parameter to the command, as shown in the following example:
  >
  >```bash
  > python3 deploy.py --config_dir ../../model_configs/vllm/pd_hybrid --dry-run
  >```
  >
  >During a normal deployment, `deploy.py` performs the following steps in sequence:
  >
  >1. Read the user_config.json and env.json configuration files.
  >2. Generate the K8s resources for the Controller, Coordinator, and union instances based on motor_deploy_config; when `deploy_mode=rbg`, generate the RoleBasedGroup, business Service, CoordinatedPolicy, and supporting resources.
  >3. Write environment variables such as motor_engine_union_env into the startup script.
  >4. Create or update the motor-config ConfigMap.
  >5. Run kubectl apply to start the service.

- Method 2: Specify the configuration file paths separately

  ```bash
  cd examples/deployer
  python3 deploy.py \
    --user_config_path ../../model_configs/vllm/pd_hybrid/user_config.json \
    --env_config_path ../../model_configs/vllm/pd_hybrid/env.json
  ```

If the command indicates that the Inference TLS or API Key security precheck failed, see [Deployment Security Precheck](README.md#deployment-security-precheck) to complete the security configuration. Only append `--skip-check` to the end of the original command if you need to keep the existing configuration in an isolated test environment.

When the deployment command finishes, `all deploy end.` and `Deploy complete.` appear in the log.

>[!NOTE] Note
>If starting the service fails, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making the changes, first refer to the [Uninstallation](#uninstallation) section to uninstall the cluster and then restart the service. For more details about troubleshooting service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).

### Viewing Cluster Status and Logs

- **Viewing the Pod list**:

  ```bash
  kubectl get pods -n <job_id>
  ```

  In the default CRD mode, InferServiceSet starts the Pods corresponding to the controller, coordinator, and union roles. A Pod status of Running only indicates that the Pod has been successfully scheduled and started; whether the service is ready still needs to be further confirmed based on the logs.

  In RBG mode, also check the RoleBasedGroup, RoleInstance, Service, and coordination policy:

  ```bash
  kubectl get rolebasedgroup,roleinstance,coordinatedpolicy -n <job_id>
  kubectl get pods,svc -n <job_id> -o wide
  kubectl describe rolebasedgroup vllm -n <job_id>
  ```

  If a top-level `scaling_policy` is configured, also check the HPA and ScalingAdapter:

  ```bash
  kubectl get rolebasedgroupscalingadapter,hpa -n <job_id>
  ```

- **Viewing container output**

  `show_log.sh` and `kubectl logs` view the standard output and standard error of Pod containers.

  1. Configure log_collect/log_config.ini and set the name_space attribute to the actual namespace, which is mindie-motor here.

  2. In the examples/deployer directory, run the following commands to continuously collect container output.

      ```bash
      cd examples/deployer
      bash show_log.sh
      ```

      Container output collection path: examples/deployer/log_collect/log/\<YYYYMMDD_hhmmss>.

      A single Pod's collection file is named in the format \<pod_name>\_\<node_name>\_\<retry_count>.log, for example, vllm-0-controller-0-xxxx_node01_0.log.

  3. Use the following command to view the collected content.

      ```bash
      tail -f log_collect/log/<YYYYMMDD_hhmmss>/<pod_name>_<node_name>_<retry_count>.log
      ```

  You can also directly view the container output of a specified Pod:

  ```bash
  kubectl logs <pod_name> -n <job_id>
  ```

- **Viewing component logs, diagnostic files, and caches**

  When you deploy with the standard template that uses the existing `plog-path` hostPath log volume, the log files, diagnostic files, and caches written by each component in a compute Pod are by default located in `<host log root>/<model name>/<service_id>/<Pod name>/<container name>/` on the host where the Pod resides. The host log root is by default the same as `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json`, or `/root/ascend/log` when not configured; `multi_deployment` can specify the host log root through `logging_config.host_log_dir`. `service_id` is generated during environment generation as `<job_id>_<Beijing time YYYYMMDDhhmmss>`. For the mount scope, component subdirectories, and control plane directories, see [Log and Diagnostic File Directories](../../maintenance/log_directory.md).

  You can also enter the corresponding container and view the files under `<MOTOR_LOG_ROOT_PATH>/<model name>/<service_id>/<Pod name>/<container name>/`:

  ```bash
  kubectl exec -it <pod_name> -n <job_id> -- bash
  ```

## Sending Inference Requests

After the service is ready, use the following command to send an inference request.

When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to [HTTPS Verification](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

```bash
# Replace <coordinator_node_ip> with the IP address of the node where the Coordinator resides, which can be found in the "Node IP" field at the end of the deployment log.
# Replace <served_model_name> with the value of the served_model_name field under motor_engine_union_config in user_config.json.
# The default NodePort of the inference service is 31015. If you entered y after the port conflict prompt during deployment, replace 31015 with the Coordinator inference port displayed at the end of the deployment log.
curl -X POST "http://<coordinator_node_ip>:31015/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<served_model_name>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

If `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned, the service is not ready yet. You can retry later and check the Pod logs. If streaming JSON is returned, inference is working normally.

>[!NOTE] Note
>
>The HTTP protocol poses security risks. In production environments, you are advised to enable HTTPS.

## Manual Scaling

To scale PD aggregation, modify only the hybrid_instances_num parameter under the motor_deploy_config field in the user_config.json configuration file, and then run the following command in the examples/deployer directory:

```bash
python3 deploy.py --config_dir ../../model_configs/vllm/pd_hybrid --update_instance_num
```

If the command indicates that the Inference TLS or API Key security precheck failed, see [Deployment Security Precheck](README.md#deployment-security-precheck) to complete the security configuration. Only append `--skip-check` to the end of the original command if you need to keep the existing configuration in an isolated test environment.

>[!NOTE] Note
>
>- The value of the hybrid_instances_num parameter must be in the range (0, 16].
>- The scaling baseline comes from the cluster ConfigMap motor-config.
>- Only the hybrid_instances_num parameter under the motor_deploy_config field in the user_config.json configuration file can be modified. Modifying other parameters at the same time is not allowed.
>- In the default CRD mode, the script updates the replicas of the union role in infer_service.yaml and then runs apply, and the CRD controller completes the scaling.
>- In RBG mode, the script updates the `replicas` of the union role in the online RoleBasedGroup. For the detailed mechanism, verification method, and fault handling, see [Manual Scaling](../../features/scaling_deployment/manual_scaling.md).

For more details about manual scaling, see [Manual Scaling](../../features/scaling_deployment/manual_scaling.md).

For automatic scaling in RBG mode, configure the HPA policy of the union role in the top-level `scaling_policy` of `user_config.json`. The union role has no default metric, so you must explicitly configure `metric`. For the complete configuration and deactivation method, see [Automatic Elastic Scaling](../../features/scaling_deployment/auto_scaling.md#rbg-automatic-scaling). After deployment, use the following commands to check the resources and external metrics:

```bash
kubectl get rolebasedgroupscalingadapter,hpa -n <job_id>
kubectl describe hpa -n <job_id>
kubectl get --raw '/apis/external.metrics.k8s.io/v1beta1'
```

## Uninstallation

In the /examples/deployer directory, run the following command to delete the K8s ConfigMap in the namespace corresponding to the current job_id and the YAML files that have been applied, and to clean up the environment variable functions injected by deploy.py in the startup script.

```bash
bash delete.sh <namespace>
```

For example:

```bash
bash delete.sh mindie-motor
```

>[!NOTE] Note
>Replace the namespace with the name that is actually created. The uninstallation script must be run in the /examples/deployer directory; otherwise, the output_yamls path cannot be found correctly and an error is reported.

## Troubleshooting and Precautions

- **Image and weights**: Ensure that image_name can be pulled normally within the cluster, that weight_mount_path exists on the host, and that engine_config.model points to the correct path in the container.
- **Incorrect instance role**: For PD aggregation, ensure that the deployment produces a union role instance. The Coordinator automatically identifies it, and no additional scheduling mode configuration is required.
- **Impact of the Prefix Cache feature on performance testing**: Prefix Cache is enabled by default. If you want to obtain baseline performance data of the inference service, add "no-enable-prefix-caching": true to the engine_config of vLLM.
