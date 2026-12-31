# PD-Disaggregated Service Deployment (Based on the vLLM Inference Engine)

This document aims to guide developers through PD-disaggregated deployment in a Kubernetes environment based on the MindIE Motor vLLM inference engine, and provides practical guidance on production environment configuration optimization.

When deploying in RBG mode (`deploy_mode: rbg`), see the [RBG Deployment Description](../../../../../examples/deployer/lib/rbg/README.md) for the PD-disaggregated deployment configuration and precautions.

## Prerequisites

1. Prepare the environment according to the following requirements.
   - All servers have completed [environment preparation](../../environment_preparation.md).

2. Prepare images.

   Obtain images in either of the following ways and load them to all nodes of the K8s cluster:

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

## Obtaining Configurations

   1. MindIE Motor provides configuration examples for common models (such as deepseek_v4.1_flash, glm_5.2, and glm_5.3) in the following table. **Users can use them directly after modifying a small number of configurations**.

      <table>
        <tr><th style="font-size:18px" align="center" colspan="4">Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2 inference server</th>
          <th align="center">Atlas 800I A3 SuperPoD server</th>
          <th align="center">Ascend 950PR&950DT products</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash </td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.3-Flash </td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.3_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.2 </td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td></tr>
        <tr><td>GLM-5.3 </td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.3/A5">950</a></td></tr>
        <tr><td>DeepSeek-V4-Flash </td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.1 </td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td></tr>
        <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td></tr>
      </table>

      For models without a typical configuration provided, see the [MindIE Motor configuration auto-generation guide](../../../../../model_configs/vllm/models/README.md) to automatically generate the configuration files `user_config.json` and `env.json`.

   2. Save the configurations to the server.

      Go to the examples directory, paste user_config.json and env.json from the selected model directory into the ./config directory, and then modify and save them:

      ```bash
      cd /examples
      mkdir -p ./config
      # Paste user_config.json and env.json from the selected model directory into the ./config directory
      vim ./config/user_config.json
      vim ./config/env.json
      ```

## Service Deployment and Verification

The following deployment and verification commands are run on the **master node of the K8s cluster**. Logs, diagnosis files, and caches written by components must be viewed on the node where the corresponding component is located.

1. Run the following command to start the service.

    ```bash
    # Create a namespace: <namespace> must be consistent with job_id in user_config.json, and the default value is mindie-motor
    kubectl create namespace <namespace>

    # Go to the deployment script directory and start the service
    cd /examples/deployer
    # You can add --dry-run first to only generate and check the resource manifests
    python3 deploy.py --config_dir ../config/ --dry-run
    python3 deploy.py --config_dir ../config/
    ```

    Both the startup and `--dry-run` preview run the security pre-check.

    If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

    ```bash
    python3 deploy.py --config_dir ../config/ --skip-check
    ```

    >[!NOTE] Note
    >
    >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, first refer to [Step 5](#step0001) to uninstall the cluster and then restart the service. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).
    >- If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](./README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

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

3. View logs.

   **Viewing container output**

   ```bash
   # In the examples/deployer directory
   # Edit log_collect/log_config.ini: change name_space to the same name as job_id (mindie-motor by default)
   vim log_collect/log_config.ini
   # Continuously track and collect logs
   bash show_log.sh
   ```

   `show_log.sh` collects the standard output and standard errors of Pod containers and saves them to `examples/deployer/log_collect/log/` on the deployment side.

   **Viewing component logs, diagnosis files, and caches**

   When deploying using the standard template with the existing `plog-path` hostPath log volume, the log files, diagnosis files, and caches written by the components in the Pod are located by default in `<host log root>/<model name>/<service_id>/<Pod name>/<container name>/` on the host where they are located. The host log root is the same as `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json` by default, and is `/root/ascend/log` if not configured; `multi_deployment` can specify the host log root through `logging_config.host_log_dir`. `service_id` is generated as `<job_id>_<Beijing time YYYYMMDDhhmmss>` in the environment generation phase. For the hostPath scope, component subdirectories, and control-plane directory, see [Log and Diagnosis File Directory](../../../../zh/user_guide/maintenance/log_directory.md).

4. Run the following command to verify the service.

   When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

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
   - If streaming JSON is returned, inference is working normally. For more interfaces, see [Service Interfaces](../../../../zh/user_guide/api/service_interfaces.md).

5. <a id="step0001"></a>Run the following command to terminate the service.

   ```bash
   # Uninstall the service: <namespace> is consistent with job_id above, and the default value is mindie-motor
   bash delete.sh <namespace>
   ```

## Feature Configuration

The user_config.json and env.json obtained in [Obtaining Configurations](#obtaining-configurations) are basic deployment configurations. To enable or adjust capabilities such as active/standby switchover, abnormal instance restart, service rate limiting, KV Cache affinity scheduling, and KV pooling, make minimal configuration modifications according to this section.

### Active/Standby Switchover

Create multiple Controllers and Coordinators and run them on different servers. When a server becomes abnormal (crashes, restarts, or undergoes maintenance and upgrade), the Controller and Coordinator components deployed on other servers take over the cluster, preventing service requests from being unable to be scheduled due to a single server failure.

**Feature principle**

Create multiple management-plane and service-plane Pods distributed across multiple servers. When the primary Pod is abnormal, a set of backup Pods is selected to carry the current service. Externally, the entire service cluster does not show any abnormality.

**Enabling the feature**

>[!NOTE] Note
>ETCD must be deployed in advance (the server requires at least 3 replicas to ensure the reliability of the ETCD cluster). For details about this feature, see [Active/Standby Switchover Feature](../../../../zh/user_guide/features/fault_tolerance/standby.md).

  ```json
  "motor_controller_config": {
    "standby_config": { "enable_master_standby": true }
  },
  "motor_coordinator_config": {
    "standby_config": { "enable_master_standby": true }
  }
  ```

**Disabling the feature**

Delete the standby_config parameter block, or set the enable_master_standby parameter to `false`.

### Abnormal Instance Restart

When a P/D instance becomes abnormal, the inference instance is restarted to prevent the instance from remaining in the abnormal state for a long time and affecting the cluster inference function.

**Feature principle**

When the inference main process exits abnormally, MindIE Motor automatically restarts the corresponding instance. During the restart, the throughput decreases, and it returns to normal after the restart.

**Enabling the feature**

This feature is enabled by default, and no additional operation is required.

**Disabling the feature**

This feature cannot be disabled.

### Service Rate Limiting

Limits the maximum number of requests per unit time on the inference entry Coordinator to prevent service overload.

**Feature principle**

The Coordinator records the number of requests received within a period of time, and stops receiving external requests after the threshold is reached.

**Enabling the feature**

  ```json
  "motor_coordinator_config": {
    "rate_limit_config": {
      "enable_rate_limit": true,
      "max_requests": 10000,
      "window_size": 60
    }
  }
  ```

The preceding configuration indicates that at most 10000 requests are processed within 60 seconds.

**Disabling the feature**

Delete the rate_limit_config parameter block, or set the enable_rate_limit parameter to `false`.

>[!NOTE] Note
>For details about this feature, see [Service Rate Limiting](../../../../zh/user_guide/features/fault_tolerance/rate_limiting.md). For field descriptions, see the rate_limit_config field in [user_config.json Configuration File Complete Parameter Description](../../../../zh/user_guide/configuration/config_reference.md#motor_coordinator_config).

### Virtual Inference Health Probing

NodeManager is responsible for readiness probing, process supervision, and virtual inference health probing of the native engine:

- **Readiness probing**: polls `/health` on the native engine service port, keeps STARTING within the startup_timeout window, and allows scheduling only after success.
- **Process liveness**: supervises the native engine process group, and triggers instance recovery when the main process or worker process exits abnormally.
- **vLLM virtual inference**: uses lightweight inference requests and AI Cube sampling on the current DP Master by default. After `use_native_health_generate` is enabled, each non-headless DP Rank independently probes the native `GET /health_generate` of the engine; the state is degraded after the failure threshold is reached, but the process is not directly terminated.
- **SGLang health probing**: uses the native SGLang generative `GET /health`, without creating a Motor virtual inference monitor.
- **Software faults**: when the engine provides `/fault_tolerance/status`, EngineFtManager can supplement software fault reporting.

**Enabling the feature**

  ```json
  "motor_engine_prefill_config": {
    "health_check_config": {
      "enable_virtual_inference": true,
      "npu_usage_threshold": 10,
      "health_collector_timeout": 5,
      "health_collector_timeout_retry_attempts": 3,
      "startup_timeout": 1800
    }
  }
  ```

**Disabling the feature**

Set the enable_virtual_inference parameter to `false`. The native SGLang generative `GET /health` is not disabled.

**Log level restriction**

The vLLM compatibility-mode virtual inference is allowed only when the final engine environment has ASCEND_GLOBAL_LOG_LEVEL=3 (ERROR by default if not configured). For details about this feature, see [Virtual Inference Health Probing](../../../../zh/user_guide/features/fault_tolerance/sim_inference.md).

### KV Cache Affinity Scheduling

Schedules requests with the same prefix to the same instance to reuse the existing KV Cache and reduce the Prefill time.

**Feature principle**

The KV Cache affinity scheduling capability of MindIE Motor depends on Mooncake Conductor, a component of the Mooncake community. It allows the scheduler to preferentially schedule requests to the instance that has cached the corresponding KV based on the KV Cache location, reducing cross-instance KV Cache transfer overhead and improving inference throughput and response speed.

**Enabling the feature**

- motor_coordinator_config field: enables KV Cache affinity scheduling.
- motor_engine_prefill_config field: enables KV event publishing and the prefix cache feature.
- kv_conductor_config field: KV Conductor configuration, at the same level as motor_engine_prefill_config.

```json
"motor_coordinator_config": {
  "scheduler_config": { "scheduler_type": "kv_cache_affinity" }
},
"motor_engine_prefill_config": {
  "engine_config": {
    "kv-events-config": {
      "publisher": "zmq",
      "enable_kv_cache_events": true,
      "endpoint": "tcp://*:5557",
      "topic": "kv-events",
      "replay_endpoint": "tcp://*:6667"
    },
    "enable-prefix-caching": true
  }
},
"kv_conductor_config": {
  "kvevent_instance": { "mooncake_master": { "type": "Mooncake" } },
  "http_server_port": 13333
}
```

**Disabling the feature**

Delete the preceding configuration items.

>[!NOTE] Note
>Ensure that the KV Conductor component has been installed in the image. For details about this feature, see [KV Cache Affinity Scheduling](../../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md).

### PD Heterogeneous (PR/DT) Scheduling

The Ascend 950PR&950DT products are divided into PR and DT types, whose memories differ. DT has larger memory bandwidth and better performance, and is more suitable for deploying Decode; Prefill can be deployed on PR. Therefore, in a **PR + DT network**, P instances must be scheduled to PR nodes, and D instances must be scheduled to DT nodes.

**Feature principle**

Adds `huawei.com/npu.chip.name` to the `nodeSelector` of the Prefill/Decode Pods in PD disaggregation, matching the existing chip label on the node.

**Feature constraints**

After this feature is enabled, Prefill can be scheduled only to PR nodes and Decode only to DT nodes, and same-role recovery/scaling can use only idle nodes of the corresponding type.

| Feature | PR+DT heterogeneous | Description |
|------|------------|------|
| ScaleP2D (scale down P and retain D) | Not supported | After P is stopped, the released nodes are PR nodes, while D can still be scheduled only to DT and cannot occupy these nodes for recovery. |
| MindCluster instance rescheduling | Limited | P can be rescheduled only to idle PR, and D only to idle DT; recovery is impossible when no idle node of the corresponding type is available. |
| Container snapshot | Not supported | For supported hardware models, see [Container Snapshot](../../../../zh/user_guide/features/scaling_deployment/container_snapshot.md#约束与限制). |
| Automatic elastic scaling | Limited | Resources can be added or reduced only by role on PR/DT respectively, and PR resources cannot be transferred to D for scaling by scaling down P. Scaling up P requires idle PR, and scaling up D requires idle DT. |
| Manual scaling | Limited | Resources can be added or reduced only by role on PR/DT respectively, and PR resources cannot be transferred to D for scaling by scaling down P. Scaling up P requires idle PR, and scaling up D requires idle DT. |
| In-place restart of abnormal instances and engine relaunch | Supported | The instance remains on the original Pod/node, without changing the card type. |
| Controller/Coordinator active/standby switchover | Supported | The management plane does not use the `nodeSelector` of PR/DT. |
| Request rescheduling in Coordinator fault scenarios | Supported | Requests are redirected to other healthy instances, without changing the node type binding of P/D. |
| Fault isolation, virtual inference health probing, token-level re-inference | Supported | Does not occupy nodes across PR/DT. |
| KV Cache affinity scheduling, KV pooling, service rate limiting, Tracing | Supported | Irrelevant to card-type scheduling. |

In a PR+DT network, you are advised to keep `enable_scale_p2d` as `false`. Instance rescheduling and elastic scaling work with the original capabilities only when the corresponding type of node has idle capacity.

**Enabling the feature**

Fill in the corresponding field in the Prefill/Decode configurations. If it is not filled in, this `nodeSelector` entry is not added.

  ```json
  "motor_engine_prefill_config": {
    "npu_chip_name": "Ascend950PR"
  },
  "motor_engine_decode_config": {
    "npu_chip_name": "Ascend950DT"
  }
  ```

**Disabling the feature**

Delete the preceding fields or leave them empty.

>[!NOTE] Note
>Only Kubernetes PD disaggregation takes effect. When `hardware_type` is `Ascend950`, the basic `nodeSelector` is `accelerator: huawei-npu`; the chip name label is an extra entry, which does not need to be filled in for all-PR or all-DT networks. Docker-based deployment has no scheduler. Deploy according to the printed result of [Multi-Container PD-Disaggregated Service Deployment Based on Docker](../docker/host/pd_disaggregation_deployment.md#starting-the-service) (that is, run the Prefill command on PR and the Decode command on DT).

### KV Pooling Capability

Offloads the KV cache to a shared pool through MultiConnector, supports cross-instance reuse, and reduces memory pressure.

**Feature principle**

Allows P/D instances to share the KV Cache through the KV cache pool. A P instance pushes the computed KV Cache into the cache pool, and a D instance pulls and reuses it from the cache pool, improving memory utilization and inference throughput in PD-disaggregated scenarios.

**Enabling the feature**

For details about this feature, see [KV Pooling Capability](../../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md).

When deploying MemCache across supernodes using 1825 NICs on the Ascend 950PR&950DT products, see the [1825 NIC Host RoCE Deployment Guide](../../../../zh/user_guide/features/inference_scheduling/kv_cache_store/memcache_950.md#跨超节点场景基于1825网卡进行参数面数据传输). Before starting the service, confirm the mapping between the physical NPUs and network ports on each node, and then configure the communication endpoints, pooling parameters, and Pod templates.

**Disabling the feature**

Switch to a single non-MultiConnector connector, delete the MultiConnector pooling configuration block in `engine_config.kv_transfer_config`, and delete the top-level `kv_cache_store_config`.

### Customizing Pod Labels, Resources, Scheduling Policies, and Other Content

To customize the Pod labels, resource requests, scheduling policies, and other content in the YAML configuration template, directly modify the `template_spec` field in the `user_config.json` file. For examples, see [Component-Level Template Override (templateSpec)](../../../../zh/user_guide/configuration/config_reference.md#template-spec).
