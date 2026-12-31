# PD-Colocated Service Deployment (Based on the vLLM Inference Engine)

This document describes PD-colocated service deployment (based on the vLLM inference engine), which deploys Prefill and Decode instances in the same type of native engine instance and has the Coordinator dispatch requests in single_node scheduling mode. It covers image preparation, user_config.json and env.json configuration, deployment commands, status and log viewing, scaling, and uninstallation, and is intended for users who need to quickly verify or deploy PD-colocated services on a small or medium scale.

When deploying in RBG mode (`deploy_mode: rbg`), see the [RBG Deployment Description](../../../../../examples/deployer/lib/rbg/README.md) for PD-colocated service deployment (based on the vLLM inference engine) and precautions.

## Scenario Introduction

### PD Colocation Introduction

PD colocation deploys Prefill and Decode instances in the same type of native engine instance. During deployment, the prefill and decode roles are no longer started separately; instead, the union role carries the complete inference capability, and the Coordinator dispatches requests to available union instances in single_node scheduling mode.

Compared with [PD-disaggregated service deployment](../README.md#k8s-pd-disaggregation), PD colocation removes P/D role splitting and cross-role KV transfer configuration, and is suitable for quick verification, small- and medium-scale services, and scenarios with a small resource scale or where the P/D instance ratio does not need to be planned separately. If your service requires planning resources for the Prefill and Decode phases separately, independent scaling, or PD-disaggregation-related capabilities, PD-disaggregated service deployment is recommended.

### Deployment Entries and Process

The deployment process revolves around three entries:

- user_config.json configuration file: the overall configuration for deployment and services. For PD colocation, focus on the hybrid_*, motor_engine_union_config fields and the single_node scheduling mode of the Coordinator.
- env.json configuration file: environment variables of components. The native engine environment variables for PD colocation are configured in the motor_engine_union_env field.
- deploy.py deployment script: reads the user_config.json and env.json configuration files, generates K8s YAML files, updates the startup script, creates the ConfigMap, and runs "kubectl apply".

**Deployment mode**:

- (Recommended) CRD mode (infer_service_set): PD colocation uses the CRD mode (infer_service_set) by default, and the union role in the InferServiceSet starts the colocated instances.
- Multi-YAML Deployment mode: explicitly configure "multi_deployment" in the motor_deploy_config.deploy_mode field.

### Constraints

- The Atlas 800I A2 inference server, Atlas 800I A3 SuperPoD server, and Atlas 850 series servers support this feature.
- The model support scope is the same as that of the selected inference engine. For details, see the [Model Support List](https://www.hiascend.com/developer/models).
- hybrid_instances_num indicates the number of union instances, and only this field can be modified during scaling.
- hybrid_pod_npu_num, parallel parameters, and the model path must be consistent with the actual hardware resources and model weight path.
- The CRD mode requires the MindCluster InferServiceSet CRD and the corresponding controller to be installed on the cluster in advance.

### Hardware Environment

The hardware environments supported by PD-colocated deployment are as follows.

**Table 1** Hardware list supported by PD-colocated deployment

| Type | Model | Memory |
|------|------|------|
| Server | Atlas 800I A2 inference server | 32GB/64GB |
| Server | Atlas 800I A3 SuperPoD server | 64GB |
| Server | Atlas 850 series servers | - |

>[!NOTE] Note
>
>- The cluster must have parameter-plane interconnection, that is, the ports corresponding to the NPU cards of the servers are in the same VLAN and can communicate through RoCE.
>- To ensure stable service running, strictly control the permissions of self-built Pods to prevent high-privilege Pods from modifying MindIE internal parameters and causing exceptions.

## Preparing Images

Before deploying a PD-colocated service, prepare a usable inference image on each compute node.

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

>[!NOTE] Note
>
>All K8s nodes participating in the deployment must be able to locally load or pull the image specified by `image_name`. Otherwise, Pods may stay in the ImagePullBackOff or ErrImagePull state because the image is unavailable.

## Deployment Directory Structure

Upload the examples directory in this repository to the master node of the K8s cluster. The examples directory can be obtained in either of the following two ways:

- Obtained from this code repository: upload the examples directory in the repository root directory to the master server.

- Obtained from the container image: if you do not have the complete code repository but have pulled the MindIE Motor inference image, you can use the preset examples directory in the image, whose path is /tmp/motor/examples (the directory structure is the same as that of examples in the repository).

  Run the following commands on the machine where the image has been pulled (replace `IMAGE` with the actual image name or image ID, which can be the same as the value of the motor_deploy_config.image_name field in the user_config.json configuration file):

  ```bash
  # Define a variable IMAGE to store the image name or image ID
  IMAGE="<*image name or image ID*>"
  # Create a temporary container that is not started, and record the container ID
  cid=$(docker create "$IMAGE")
  # Copy the /tmp/motor/examples directory in the container to the current directory on the host
  docker cp "$cid:/tmp/motor/examples" ./examples
  # Delete the temporary container $cid created above to clean up resources and avoid leaving useless containers
  docker rm "$cid"
  ```

  >[!NOTE] Note
  >If you use Podman commands, replace `docker` in the preceding commands with `podman`.

The main file directory structure related to PD-colocated deployment in the examples directory is as follows:

```text
examples/
└── deployer/                  # Deployment tool directory
    ├── deploy.py              # Deployment entry script
    ├── delete.sh              # Uninstallation script
    ├── show_log.sh            # Log viewing script
    ├── yaml_template/         # K8s YAML templates
    ├── startup/               # Startup scripts
    ├── log_collect/           # Log collection
    └── output_yamls/          # Generated YAML output directory
model_configs/
└── vllm/
    └── pd_hybrid/
        └── qwen3_8b/
            └── A3/
                ├── user_config.json   # PD colocation user configuration example
                ├── env.json           # PD colocation environment variable configuration example
                └── README.md          # Example description
```

- For the PD colocation example configuration, see [PD-Colocated Deployment Example](../../../../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/README.md).
- For details about how to use the deployment tool, see [Deployer Deployment Tool](../../../../../examples/deployer/README.md).

## Configuration Files

### Configuring the user_config.json File

For PD colocation, directly refer to the model_configs/vllm/pd_hybrid/qwen3_8b/A3/user_config.json file in the code repository for configuration.

**motor_deploy_config**

The parameters under the motor_deploy_config field are mainly used for deployment- and resource-related configurations. The configuration example is as follows:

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

**Table 2** Parameter description of the motor_deploy_config fields

| Configuration Item | Type | Description |
|--------|------|------|
| deploy_mode | string | Deployment mode. The default value is infer_service_set when not configured.<br>infer_service_set is recommended for PD colocation. |
| hybrid_instances_num | int | Number of union instances. The value range of InferServiceSet / multi_deployment is [1,16]. |
| single_hybrid_instance_pod_num | int | Number of Pods corresponding to a single union instance. Value range: greater than or equal to 1. |
| hybrid_pod_npu_num | int | Number of NPU cards occupied by a single union Pod. |
| image_name | string | Inference image name, which must include MindIE Motor and the inference engine running environment. |
| job_id | string | Deployment task name, which is also used as the K8s namespace, for example, mindie-motor.|
| hardware_type | string | Hardware type. The value can be 800I_A2, 800I_A3, or Ascend950. |
| weight_mount_path | string | Model weight mounting path on the host. The model in the container must be consistent with this mounting path. |

**motor_coordinator_config**

The Coordinator scheduling mode does not need to be configured in PD-colocated scenarios. The Coordinator automatically selects PDHybridRouter based on the running union instances.

**Configuration example (default load balancing)**:

```json
"motor_coordinator_config": {}
```

**Configuration example (KV Cache affinity scheduling, optional)**:

When KV Cache affinity scheduling is enabled, modify the motor_coordinator_config and motor_engine_union_config fields in the model_configs/vllm/pd_hybrid/qwen3_8b/A3/user_config.json configuration file according to the following example, and add the kv_conductor_config field. For details, see [KV Cache Affinity Scheduling](../../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md).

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

**Table 3** Parameter description of KV Cache affinity scheduling

| Configuration Item | Type | Description |
|--------|------|------|
| scheduler_config.scheduler_type | string | Scheduling type. The default value is load_balance.<br>Set it to kv_cache_affinity when KV Cache affinity scheduling is enabled.|
| scheduler_config.kv_affinity.mode | string | KV affinity sub-policy.<ul><li>unified (default value)</li><li>load_gated</li></ul>|
| scheduler_config.kv_affinity.load_weight | float | Load weight in unified mode. The default value is 1.0. |
| scheduler_config.kv_affinity.overlap_credit | float | Discount factor of the cached prefix on the prefill cost. The default value is 1.0. |
| scheduler_config.kv_affinity.prefill_load_scale | float | Prefill cost weight in unified mode. The default value is 1.0. |
| scheduler_config.kv_affinity.load_gate_topn | int | Minimum number of endpoints with the lowest load retained in load_gated mode; when it is 0, the value falls back to 2. |
| scheduler_config.kv_affinity.w_npu / w_cpu / w_disk | float | Weights of cache-hit blocks on mutually exclusive media. The default values are 1.0/1.0/0.0. |
| scheduler_config.kv_affinity.hit_rate_threshold | float | Affinity hit rate threshold. The value range is [0, 1], the default value is 0, indicating disabled.<br>When it is greater than 0, affinity is used only if the maximum prefix hit rate is higher than the threshold; otherwise, load balancing is used. |

**motor_engine_union_config**

The motor_engine_union_config field is used to configure the PD colocation native engine. Its structure is similar to that of the motor_engine_prefill_config/motor_engine_decode_config fields in PD disaggregation, but you do not need to configure two sets of engines for P/D separately, or the producer/consumer roles of the kv_transfer_config field. The configuration example is as follows.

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

**Table 4** Parameter description of the motor_engine_union_config fields

| Configuration Item | Type | Description |
|--------|------|------|
| engine_type | string | Engine type, for example, vllm. |
| engine_config | object | Engine-related configuration, including model information, parallel strategy, and native engine parameters. |
| engine_config.served_model_name | string | Model name provided externally. |
| engine_config.model | string | Model weight path in the container, which must be consistent with the mounted `weight_mount_path`. |
| engine_config.gpu_memory_utilization | float | Upper limit of the NPU memory usage ratio. Value range: [0,1]. |
| engine_config.data_parallel_size | int | Data parallel size. |
| engine_config.tensor_parallel_size | int | Tensor parallel size. |
| engine_config.pipeline_parallel_size | int | Pipeline parallel size. |
| engine_config.prefill_context_parallel_size | int | Prefill context parallel degree (PCP) |
| engine_config.decode_context_parallel_size | int | Decode context parallel degree (DCP) |
| engine_config.enable_expert_parallel | bool | Whether to enable EP. |
| engine_config.data_parallel_rpc_port | int | RPC port on the DP side. |
| engine_config.max_model_len | int | Maximum model context length. |
| engine_config.kv-events-config | object | When KV Cache affinity is enabled, configure KV event publishing (see [KV Cache Affinity Deployment](../../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md)). |
| engine_config.enable-prefix-caching | bool | When KV Cache affinity is enabled, enabling prefix caching is recommended. |
| Other keys | - | Native engine parameters, which are entered directly according to the selected engine documentation. |

>[!NOTE] Note
>When KV Cache affinity scheduling is enabled, the Coordinator automatically merges prefill_kv_event_config from the motor_engine_union_config.engine_config.kv-events-config field, so the motor_engine_prefill_config field does not need to be configured. In addition, the kv_conductor_config field must be configured in the root node of the user_config.json configuration file (containing at least the http_server_port parameter).

### Customizing Pod Labels, Resources, Scheduling Policies, and Other Content

To customize the Pod labels, resource requests, scheduling policies, and other content in the YAML configuration template, directly modify the `template_spec` field in the `user_config.json` file. For examples, see [Component-Level Template Override (templateSpec)](../../../../zh/user_guide/configuration/config_reference.md#template-spec).

### Configuring the env.json File

For PD colocation, directly refer to the model_configs/vllm/pd_hybrid/qwen3_8b/A3/env.json file in the code repository for configuration. The environment variables of the PD colocation native engine are configured in the motor_engine_union_env field. The configuration example is as follows.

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
| motor_common_env | Environment variables shared by all components, such as the CANN installation path and log root directory. |
| motor_engine_union_env | NPU, HCCL, OMP, and other environment variables of the union instance, which can be tuned based on the device model and model. |

Save the file after modification. You do not need to manually modify the startup script. The preceding environment variables are regenerated and injected when deploy.py is executed next time.

## Deploying the Service

### Security and Permissions

- The deployment script is recommended to be run by the K8s cluster administrator, to prevent risks such as arbitrary command execution or container escape caused by tampering with the script or configuration.
- Strictly control the write, update, and delete permissions on MindIE-related ConfigMaps (for example, motor-config).
- When modifying the YAML template, use secure images and secure mounting paths, and avoid soft links, system-dangerous paths, and service-sensitive paths.

### Prerequisites

- Kubernetes, MindCluster, and the NPU driver and firmware have been prepared according to the [environment preparation](../../environment_preparation.md) section.
- A namespace with the same name as `job_id` has been created, as shown in the following example:

  ```bash
  kubectl create namespace mindie-motor
  ```

- The model weights on the host have been placed in the path specified by the weight_mount_path parameter (for example, /mnt/weight/).
- The inference image specified by image_name has been prepared on each compute node.

### Deployment Commands

In the `examples/deployer` directory, you can start the service in either of the following modes. The security pre-check is also run before the startup and `--dry-run` preview.

- Method 1: Specifying the configuration directory (recommended)

  ```bash
  cd examples/deployer
  python3 deploy.py --config_dir ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3
  ```

  >[!NOTE] Note
  >To check only YAML generation, add the `--dry-run` parameter to the command, as shown in the following example:
  >
  >```bash
  > python3 deploy.py --config_dir ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3 --dry-run
  >```
  >
  >During normal deployment, `deploy.py` performs the following steps in sequence:
  >
  >1. Reads the user_config.json and env.json configuration files.
  >2. Generates K8s resources of the Controller, Coordinator, and union instances based on motor_deploy_config.
  >3. Writes environment variables such as motor_engine_union_env into the startup script.
  >4. Creates or updates the motor-config ConfigMap.
  >5. Runs kubectl apply to start the service.

- Method 2: Separately specifying configuration file paths

  ```bash
  cd examples/deployer
  python3 deploy.py \
    --user_config_path ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/user_config.json \
    --env_config_path ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3/env.json
  ```

If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

When the deployment command is complete, `all deploy end.` and `Deploy complete.` appear in the log.

>[!NOTE] Note
>If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, first refer to the [Uninstallation](#uninstallation) section to uninstall the cluster and then restart the service. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).

### Viewing Cluster Status and Logs

- **Viewing the Pod list**:

  ```bash
  kubectl get pods -n <job_id>
  ```

  In the default CRD mode, InferServiceSet starts the Pods corresponding to the Controller, Coordinator, and Union roles. A Pod status of Running only indicates that the Pod has been successfully scheduled and started. Whether the service is ready still needs to be confirmed based on the logs.

- **Viewing container output**

  `show_log.sh` and `kubectl logs` are used to view the standard output and standard errors of Pod containers.

  1. Configure log_collect/log_config.ini and set the name_space attribute to the actual namespace, which is mindie-motor here.

  2. In the examples/deployer directory, run the following command to continuously collect container output.

      ```bash
      cd examples/deployer
      bash show_log.sh
      ```

      Container output collection path: examples/deployer/log_collect/log/\<YYYYMMDD_hhmmss>.

      The collection file of a single Pod is named in the format \<pod_name>\_\<node_name>\_\<retry_count>.log, for example, vllm-0-controller-0-xxxx_node01_0.log.

  3. Run the following command to view the collected content.

      ```bash
      tail -f log_collect/log/<YYYYMMDD_hhmmss>/<pod_name>_<node_name>_<retry_count>.log
      ```

  You can also directly view the container output of a specified Pod:

  ```bash
  kubectl logs <pod_name> -n <job_id>
  ```

- **Viewing component logs, diagnosis files, and caches**

  When deploying using the standard template with the existing `plog-path` hostPath log volume, the log files, diagnosis files, and caches written by the components in the compute Pod are located by default in `<host log root>/<model name>/<service_id>/<Pod name>/<container name>/` on the host where they are located. The host log root is the same as `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json` by default, and is `/root/ascend/log` if not configured; `multi_deployment` can specify the host log root through `logging_config.host_log_dir`. `service_id` is generated as `<job_id>_<Beijing time YYYYMMDDhhmmss>` in the environment generation phase. For the hostPath scope, component subdirectories, and control-plane directory, see [Log and Diagnosis File Directory](../../../../zh/user_guide/maintenance/log_directory.md).

  You can also enter the corresponding container to view files in `<MOTOR_LOG_ROOT_PATH>/<model name>/<service_id>/<Pod name>/<container name>/`:

  ```bash
  kubectl exec -it <pod_name> -n <job_id> -- bash
  ```

## Sending Inference Requests

After the service is ready, you can use the /v1/chat/completions interface to test whether the service is started normally. The inference entry is the port exposed externally by the Coordinator (31015 by default). Replace `<IP>` with the actual access address, and replace `model` with the model name configured by the `served_model_name` parameter under the motor_engine_union_config field in the user_config.json configuration file.

When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

```bash
curl -X POST http://<IP>:31015/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen3-8B",
    "messages": [
      {
        "role": "user",
        "content": "who are you?"
      }
    ],
    "max_tokens": 36,
    "stream": true
  }'
```

If `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned, the service is not ready yet. Retry later and check the Pod logs. If streaming JSON is returned, inference is working normally.

>[!NOTE] Note
>
>The HTTP protocol has security risks. You are advised to enable HTTPS in the production environment.

## Manual Scaling

For PD colocation scaling, only modify the hybrid_instances_num parameter under the motor_deploy_config field in the user_config.json configuration file, and then run the following command in the examples/deployer directory:

```bash
python3 deploy.py --config_dir ../../model_configs/vllm/pd_hybrid/qwen3_8b/A3 --update_instance_num
```

If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

>[!NOTE] Note
>
>- The value range of the hybrid_instances_num parameter must be (0,16].
>- The scaling baseline comes from the cluster ConfigMap motor-config.
>- Only the hybrid_instances_num parameter under the motor_deploy_config field in the user_config.json configuration file can be modified, and other parameters cannot be modified at the same time.
>- In the default CRD mode, the script updates replicas of the union role in infer_service.yaml and then runs apply, and the CRD controller completes the scaling.

For more details about manual scaling, see [Manual Scaling](../../../../zh/user_guide/features/scaling_deployment/manual_scaling.md).

## Uninstallation

In the /examples/deployer directory, run the following command to delete the K8s ConfigMap in the namespace corresponding to the current job_id and the applied YAML files, and clear the environment variable function injected by deploy.py in the startup script.

```bash
bash delete.sh <*namespace*>
```

For example:

```bash
bash delete.sh mindie-motor
```

>[!NOTE] Note
>Replace the namespace based on the actually created name. The uninstallation script must be run in the /examples/deployer directory. Otherwise, the output_yamls path cannot be found and an error is reported.

## Troubleshooting and Precautions

- **Images and weights**: Ensure that image_name can be pulled properly in the cluster, that weight_mount_path exists on the host, and that engine_config.model points to the correct path in the container.
- **Incorrect instance role**: For PD colocation, ensure that the deployment generates union role instances. The Coordinator automatically identifies them, and no additional scheduling mode configuration is required.
- **Impact of the Prefix Cache feature on performance tests**: Prefix Cache is enabled by default. To obtain baseline performance data of the inference service, add "no-enable-prefix-caching": true to engine_config of vLLM.
