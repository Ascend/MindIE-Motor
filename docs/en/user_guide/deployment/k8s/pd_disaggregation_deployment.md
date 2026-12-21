# PD Disaggregation Service Deployment (Based on the vLLM Inference Engine)

This document guides developers through PD disaggregation deployment in a Kubernetes environment based on the vLLM inference engine of MindIE Motor, and provides best-practice guidance for configuration optimization in production environments.

## Preparations

1. Prepare the environment as follows.
   - All servers have completed [environment preparation](../../environment_preparation.md).
   - When using the RBG backend, the cluster must have the `RoleBasedGroup`, `RoleInstanceSet`, `RoleInstance`, `RoleBasedGroupScalingAdapter`, and `CoordinatedPolicy` CRDs and their corresponding controllers pre-installed. When default Gang Scheduling is enabled, Volcano must also be installed. For details about the pre-installation preparations, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md). You can run the following command to confirm that the resources are registered:

     ```bash
     kubectl api-resources | grep -E 'rolebasedgroup|roleinstanceset|roleinstance|coordinatedpolicy'
     ```

2. Prepare the image.

   Obtain the image in either of the following ways, and load the image to all nodes of the K8s cluster:

   - Method 1: Download the official complete MindIE Motor image

      Go to the [Ascend official image repository](https://www.hiascend.com/developer/ascendhub), enter `motor` in the search box, click the "mindie-motor" card, and on the "Image Download" tab, download the corresponding MindIE Motor image based on the device model.
   - Method 2: Install MindIE Motor in an existing image

      The base image already has components such as CANN, vLLM, and vLLM Ascend installed. To additionally install MindIE Motor, see [Installing MindIE Motor Based on the vllm-ascend/sglang Image](../../maintenance/build_motor_image_from_vllm_ascend.md#building-a-mindie-motor-image-yourself).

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

      The path in the image is `/tmp/motor/examples`. Run the following commands to obtain it:

        ```bash
        # Define a variable IMAGE that stores the image name or image ID
        IMAGE="<image name or image ID>"
        # Create a temporary container that is not started, and record the container ID
        cid=$(docker create "$IMAGE")
        # Copy the /tmp/motor/examples directory in the container to /examples on the host
        docker cp "$cid:/tmp/motor/examples" /examples
        # Delete the temporary container $cid created above to release resources and avoid leaving useless containers
        docker rm "$cid"
        ```

   - Method 2: Install MindIE Motor in an existing image

     After cloning the code repository with git clone, the startup script is located in the `/examples` directory.

## Configuration Acquisition

   1. MindIE Motor provides configuration examples for common models (deepseek_v4.1_flash, glm 5.2, glm 5.3, and so on) in the following table. **Users can use them directly after modifying a few configurations.**

      <table>
        <tr><th style="font-size:18px" align="center" colspan="4">Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2</th>
          <th align="center">Atlas 800I A3</th>
          <th align="center">Ascend 950PR&950DT Series Products</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash </td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td></tr>
        <tr><td>GLM-5.3-Flash </td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td></tr>
        <tr><td>GLM-5.2 </td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.2/A5">950</a></td></tr>
        <tr><td>GLM-5.3 </td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td></tr>
        <tr><td>DeepSeek-V4-Flash </td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td></tr>
        <tr><td>GLM-5.1 </td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/glm_5.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v3.1/A5">950</a></td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td></tr>
        <tr><td>Qwen3-235B</td><td align="center"><a href="../../../../../model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="../../../../../model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td></tr>
      </table>

      For models without a typical configuration, refer to the [MindIE Motor Configuration Auto-generation Guide](../../../../../model_configs_en/vllm/models/README_EN.md) to automatically generate the configuration files `user_config.json` and `env.json`.

   2. Save the configuration to the server

      Go to the examples directory, paste the user_config.json and env.json files from the selected model directory into the ./config directory, and then modify and save them:

      ```bash
      cd /examples
      mkdir -p ./config
      # Paste the user_config.json and env.json files from the selected model directory into ./config
      vim ./config/user_config.json
      vim ./config/env.json
      ```

### Deploying in RBG Mode

Merge the following fields into `motor_deploy_config` in `./config/user_config.json`; keep the other P/D engine configurations unchanged:

```json
      "motor_deploy_config": {
        "deploy_mode": "rbg",
        "job_id": "mindie-motor",
        "rbg_config": {
          "name": "vllm",
          "logical_service_name": "vllm",
          "restart_policy_by_role": {
            "prefill": "RecreateRoleInstanceOnPodRestart",
            "decode": "RecreateRoleInstanceOnPodRestart"
          }
        }
      }
```

`rbg_config` field descriptions (for the complete configuration, see [Configuration Parameters](../../configuration/config_reference.md#motor_deploy_config)):

| Field | Meaning |
|------|------|
| `name` | The RoleBasedGroup resource name. When not configured, `logical_service_name` is used; when neither is configured, `vllm` is used ultimately. |
| `logical_service_name` | The logical name of the business Service, defaulting to `vllm`. Both names must be Kubernetes DNS labels of no more than 63 characters. |
| `restart_policy_by_role` | Whether to recreate the entire RoleInstance when a Pod restarts, set by engine Role (here `prefill` and `decode`). Available values are `None` and `RecreateRoleInstanceOnPodRestart`. A Role with DP domain scale-in enabled must use `None`. |
| `gang_scheduling` | Whether to enable group-level Gang Scheduling. It defaults to `true` for the first deployment, and Volcano is required when enabled. In addition, the per-instance hardware scheduling policy of all enabled Roles in the same RBG must be consistent. |
| `scheduler_name` | The Pod scheduler name. It defaults to `volcano` for the first deployment. `default-scheduler` can be used only when Gang Scheduling is disabled and there are no Ascend hardware scheduling annotations. |
| `coordinated_policy` | An optional Role coordination policy for scaling/rolling updates. When omitted for the first deployment, a default CoordinatedPolicy with the same name is generated. HPA auto scaling is configured separately through the top-level `scaling_policy`. |

Only the RBG-specific fields are layered in here. You must keep the `hardware_type`, `p_pod_npu_num`, `d_pod_npu_num`, `single_p_instance_pod_num`, `single_d_instance_pod_num`, and engine parallel parameters from the typical configuration of the selected model and server model; do not uniformly change them to the example values. When `gang_scheduling` and `scheduler_name` are omitted, Volcano Gang Scheduling is enabled by default for the first deployment. When Gang Scheduling is enabled, the per-instance hardware scheduling policy of all enabled Roles in the same RBG must be consistent; for typical configurations that generate different `sp-block` specifications, rendering verification fails.

| Server Model | RBG Configuration Requirements |
|------|-------------|
| Atlas 800I A2 (`800I_A2`) | Keep the 8 cards per Pod and the number of instance Pods from the A2 typical configuration. The default Volcano can be used; if the cluster does not use Gang Scheduling, you can explicitly configure `gang_scheduling: false` and `scheduler_name: default-scheduler`. |
| Atlas 800I A3 (`800I_A3`) | Keep the number of NPUs and instance Pods from the A3 typical configuration. RBG generates the `sp-block` hardware scheduling annotation, so you must use `scheduler_name: volcano`. If Prefill and Decode generate different per-instance `sp-block` specifications (for example, 16 and 32, respectively), the default Gang Scheduling fails rendering verification. You can disable Gang to pass this verification, but you still need to confirm whether hardware scheduling is available based on the PodGroup and scheduling plug-in conditions. |
| Ascend 950PR&950DT products (`Ascend950`) | Keep the number of NPUs, number of instance Pods, and network configuration from the 950 typical configuration. RBG generates the `sp-block` and hardware scheduling annotations, so you must use `scheduler_name: volcano`. If the per-instance hardware scheduling policies generated by the enabled Roles differ, the default Gang Scheduling fails rendering verification. |

Selecting a supernode affinity scheduling policy is not currently supported; to deploy Prefill or Decode on specific nodes, configure the Kubernetes `nodeSelector` through `prefill_node_selector` or `decode_node_selector`, respectively.

RBG mode does not support ScaleP2D or container snapshots. When Gang Scheduling is enabled, all enabled Roles must use the same scheduler and the same per-instance hardware scheduling policy, and Role dependencies cannot be configured. Roles with DP domain scale-in enabled must set `restart_policy_by_role` to `None`. For complete prerequisites and limitations, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md).

## Service Deployment and Verification

The following deployment and verification commands are executed on the **master node of the K8s cluster**; logs, diagnostic files, and caches written by components must be viewed on the node where the corresponding component resides.

1. Run the following commands to start the service.

    ```bash
    # Create a namespace: <namespace> must be the same as job_id in user_config.json; the default is mindie-motor
    kubectl create namespace <namespace>

    # Enter the deployment script directory and start the service
    cd /examples/deployer
    # You can first add --dry-run to only generate and check the resource manifests
    python3 deploy.py --config_dir ../config/ --dry-run
    python3 deploy.py --config_dir ../config/
    ```

    Startup and `--dry-run` preview both perform a security precheck, including RBG deployment.

    If the command indicates that the Inference TLS or API Key security precheck failed, see [Deployment Security Precheck](README.md#deployment-security-precheck) to complete the security configuration. Only append `--skip-check` to the end of the original command if you need to keep the existing configuration in an isolated test environment.

    ```bash
    python3 deploy.py --config_dir ../config/ --skip-check
    ```

    >[!NOTE] Note
    >
    >- If starting the service fails, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making the changes, first refer to [Step 5](#step0001) to uninstall the cluster and then restart the service. For more details about troubleshooting service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).
    >- If the command indicates that the Inference TLS or API Key security precheck failed, see [Deployment Security Precheck](./README.md#deployment-security-precheck) to complete the security configuration. Only append `--skip-check` to the end of the original command if you need to keep the existing configuration in an isolated test environment.

    When the deployment command finishes, `all deploy end.` and `Deploy complete.` appear in the log.

2. Run the following commands to view the service status.

   ```bash
   # View the Pod status: <namespace> is the same as job_id above; the default is mindie-motor
   kubectl get pods -n <namespace> -o wide
   ```

   In RBG mode, also confirm that the RoleBasedGroup, RoleInstance, Service, and coordination policy have been created:

   ```bash
   kubectl get rolebasedgroup,roleinstance,coordinatedpolicy -n <namespace>
   kubectl get pods,svc -n <namespace> -o wide
   kubectl describe rolebasedgroup vllm -n <namespace>
   ```

   If a top-level `scaling_policy` is configured, also check the HPA and ScalingAdapter:

   ```bash
   kubectl get rolebasedgroupscalingadapter,hpa -n <namespace>
   ```

   The names of Pods/Deployments in the output may vary with the template and engine_type. Identify them as follows:

   | Runtime Type | Description |
   | --- | --- |
   | vllm-0-motor-controller-xxxxx | Service management Pod, which monitors the health status of each instance. |
   | vllm-0-motor-coordinator-xxxx | Request scheduling Pod, which serves as the entry point for service requests. |
   | vllm-0-kv-store-0-xxxx | Shared KV Cache Pod for reuse by P/D instances (not involved in inference computation). |
   | vllm-dx-xxxx | D instance Pod, which handles Decode inference. |
   | vllm-px-xxxx | P instance Pod, which handles Prefill inference. |

   A Pod status of `Running` only indicates that the Pod has been successfully scheduled and started; whether the service is ready still needs to be further confirmed based on the logs.

3. View logs.

   **Viewing Container Output**

   ```bash
   # In the examples/deployer directory
   # Edit log_collect/log_config.ini: change name_space to the same name as job_id (the default is mindie-motor)
   vim log_collect/log_config.ini
   # Continuously follow and collect logs
   bash show_log.sh
   ```

   `show_log.sh` collects the standard output and standard error of Pod containers and saves them in `examples/deployer/log_collect/log/` on the deployment side.

   **Viewing Component Logs, Diagnostic Files, and Caches**

   When you deploy with the standard template that uses the existing `plog-path` hostPath log volume, the log files, diagnostic files, and caches written by each component in a compute Pod are by default located in `<host log root>/<model name>/<service_id>/<Pod name>/<container name>/` on the host where the Pod resides. The host log root is by default the same as `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json`, or `/root/ascend/log` when not configured; `multi_deployment` can specify the host log root through `logging_config.host_log_dir`. `service_id` is generated during environment generation as `<job_id>_<Beijing time YYYYMMDDhhmmss>`. For the mount scope, component subdirectories, and control plane directories, see [Log and Diagnostic File Directories](../../maintenance/log_directory.md).

4. Run the following commands to verify the service.

   When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to [HTTPS Verification](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

   ```bash
   # Replace <coordinator_node_ip> with the IP address of the node where the Coordinator resides, which can be found in the "Node IP" field at the end of the deployment log.
   # Replace <served_model_name> with the value of the served_model_name field in user_config.json.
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

   - If `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned: the service is not ready yet, usually because the P/D instances or the Coordinator are not fully ready. Wait and retry, and check the logs of each Pod.
   - If streaming JSON is returned: inference is working normally. For more interfaces, see [Service Interfaces](../../api/service_interfaces.md).

5. <a id="step0001"></a>Run the following commands to terminate the service.

   ```bash
   # Uninstall the service: <namespace> is the same as job_id above; the default is mindie-motor
   bash delete.sh <namespace>
   ```

   RBG manual scaling still uses `deploy.py --update_instance_num`; automatic scaling generates an HPA through the top-level `scaling_policy` and enables the ScalingAdapter for the corresponding Role. For the detailed configuration and deactivation methods, see [Manual Scaling](../../features/scaling_deployment/manual_scaling.md) and [Automatic Elastic Scaling](../../features/scaling_deployment/auto_scaling.md#rbg-automatic-scaling), respectively.

## Feature Configuration

The user_config.json and env.json configuration files obtained in [Configuration Acquisition](#configuration-acquisition) are the basic deployment configuration. To enable or adjust capabilities such as master/standby switchover, abnormal instance restart, service rate limiting, KV Cache affinity scheduling, and KV pooling, you can make minimal configuration changes according to this section.

### Master/Standby Switchover

Multiple Controllers and Coordinators are created and run on different servers. When a server becomes abnormal (down, restart, or maintenance and upgrade), the Controller and Coordinator components deployed on other servers take over the cluster, preventing an abnormally functioning single server from making service requests unschedulable.

**How It Works**

Multiple management plane and service plane Pods are created and distributed across multiple servers. When the master Pod becomes abnormal, a backup Pod set is selected to undertake the current service. Externally, the service cluster shows no abnormality at all.

**Enabling the Feature**

>[!NOTE] Note
>ETCD must be deployed in advance (the server side requires at least 3 replicas to ensure the reliability of the ETCD cluster). For details about this feature, see [Master/Standby Switchover](../../features/fault_tolerance/standby.md).

  ```json
  "motor_controller_config": {
    "standby_config": { "enable_master_standby": true }
  },
  "motor_coordinator_config": {
    "standby_config": { "enable_master_standby": true }
  }
  ```

**Disabling the Feature**

Delete the `standby_config` parameter block, or set the `enable_master_standby` parameter to `false`.

### Abnormal Instance Restart

When a P/D instance becomes abnormal, the inference instance is restarted to prevent the instance from staying in an abnormal state for a long time and affecting the inference capability of the cluster.

**How It Works**

When the main inference process exits unexpectedly or in similar situations, MindIE Motor automatically restarts the corresponding instance. Throughput decreases during the restart and returns to normal after the restart.

**Enabling the Feature**

Enabled by default. No additional operation is required.

**Disabling the Feature**

This feature cannot be disabled.

### Service Rate Limiting

Limit the maximum number of requests that the Coordinator, the inference entry point, processes per unit of time to prevent service overload.

**How It Works**

The Coordinator records the number of requests received within a period of time and stops accepting external requests once the threshold is reached.

**Enabling the Feature**

  ```json
  "motor_coordinator_config": {
    "rate_limit_config": {
      "enable_rate_limit": true,
      "max_requests": 10000,
      "window_size": 60
    }
  }
  ```

The preceding configuration indicates that a maximum of 10000 requests are processed within 60 seconds.

**Disabling the Feature**

Delete the `rate_limit_config` parameter block, or set the `enable_rate_limit` parameter to `false`.

>[!NOTE] Note
>For details about this feature, see [Service Rate Limiting](../../features/fault_tolerance/rate_limiting.md). For field descriptions, see the `rate_limit_config` field in [Full Parameter Description of the user_config.json Configuration File](../../configuration/config_reference.md#motor_coordinator_config).

### Virtual Inference Health Probe

The NodeManager is responsible for the readiness probe, process supervision, and virtual inference health probe of the native engine:

- **Readiness probe**: Polls `/health` on the service port of the native engine, stays in STARTING within the startup_timeout window, and allows scheduling only after the probe succeeds.
- **Process liveness**: Supervises the process group of the native engine and triggers instance recovery when the main process or a worker process exits unexpectedly.
- **vLLM virtual inference**: Sends lightweight inference requests to the DP0 instance and identifies silent faults in combination with the AI Cube utilization. After the failure threshold is reached, the status is degraded, but the process is not terminated directly.
- **SGLang health probe**: Uses the SGLang native generative `GET /health` and does not create a Motor virtual inference monitor.
- **Software fault**: When the engine provides `/fault_tolerance/status`, EngineFtManager can supplement software fault reporting.

**Enabling the Feature**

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

**Disabling the Feature**

Set the `enable_virtual_inference` parameter to `false`. This does not disable the SGLang native generative `GET /health`.

**Log Level Restriction**

vLLM virtual inference can be enabled only when the final engine environment has ASCEND_GLOBAL_LOG_LEVEL=3 (ERROR by default when not configured). For details about this feature, see [Virtual Inference Health Probe](../../features/fault_tolerance/sim_inference.md).

### KV Cache Affinity Scheduling

Schedule requests with the same prefix to the same instance to reuse the existing KV Cache and reduce Prefill time.

**How It Works**

The KV Cache affinity scheduling capability of MindIE Motor relies on the Mooncake Conductor component of the Mooncake community. It allows the scheduler to preferentially schedule requests to the instances that have cached the corresponding KV based on the KV Cache location, thereby reducing the overhead of KV Cache transfer across instances and improving inference throughput and response speed.

**Enabling the Feature**

- The `motor_coordinator_config` field: enables KV Cache affinity scheduling.
- The `motor_engine_prefill_config` field: enables KV event publishing and the prefix cache feature.
- The `kv_conductor_config` field: KV Conductor configuration, at the same level as `motor_engine_prefill_config`.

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

**Disabling the Feature**

Delete the preceding configuration items.

>[!NOTE] Note
>Ensure that the KV Conductor component is installed in the image. For details about this feature, see [KV Cache Affinity Scheduling](../../features/inference_scheduling/kvcache_affinity.md).

### PD Heterogeneous (PR/DT) Scheduling

Ascend 950PR&950DT products are divided into two types: PR and DT. Their memory differs. DT has larger memory bandwidth and better performance, making it more suitable for deploying Decode; Prefill can be deployed on PR. Therefore, in **PR + DT networking**, P instances must be scheduled to PR nodes and D instances to DT nodes.

**How It Works**

Append `huawei.com/npu.chip.name` to the `nodeSelector` of the Prefill/Decode Pods in PD disaggregation so that it matches the existing chip label on the node.

**Feature Constraints**

After this feature is enabled, Prefill can be scheduled only to PR nodes and Decode only to DT nodes, and recovery or scaling of the same role can use only idle nodes of the corresponding type.

| Feature | PR+DT Heterogeneous | Description |
|------|------------|------|
| ScaleP2D (scale in P while keeping D) | Not supported | Stopping P releases PR nodes, but D can still be scheduled only to DT nodes and cannot use these nodes to complete recovery. |
| MindCluster instance rescheduling, container snapshot default rescheduling | Restricted | P can be rescheduled only to idle PR nodes and D only to idle DT nodes. Recovery is impossible when no idle node of the corresponding type is available. |
| Automatic elastic scaling | Restricted | Instances can be scaled in or out only by role on PR/DT nodes; PR resources cannot be transferred to D scale-out by scaling in P. Scaling out P requires idle PR nodes, and scaling out D requires idle DT nodes. |
| Manual scaling | Restricted | Instances can be scaled in or out only by role on PR/DT nodes; PR resources cannot be transferred to D scale-out by scaling in P. Scaling out P requires idle PR nodes, and scaling out D requires idle DT nodes. |
| In-place restart of abnormal instances, engine relaunch | Supported | The instance remains in the original Pod on the original node, and the card type does not change. |
| Controller/Coordinator master/standby switchover | Supported | The management plane does not use the PR/DT `nodeSelector`. |
| Request rescheduling in Coordinator failure scenarios | Supported | Requests are forwarded to other healthy instances, and the node type binding of P/D is not changed. |
| Fault isolation, virtual inference health probe, token-level re-inference | Supported | Does not depend on occupying nodes across PR/DT. |
| KV Cache affinity scheduling, KV pooling, service rate limiting, Tracing | Supported | Unrelated to card type scheduling. |

In PR+DT networking, it is recommended to keep `enable_scale_p2d` set to `false`. Instance rescheduling and elastic scaling work as originally designed only when nodes of the corresponding type have idle capacity.

**Enabling the Feature**

Fill in the corresponding fields in the Prefill/Decode configurations. If a field is not filled in, this `nodeSelector` entry is not added.

  ```json
  "motor_engine_prefill_config": {
    "npu_chip_name": "Ascend950PR"
  },
  "motor_engine_decode_config": {
    "npu_chip_name": "Ascend950DT"
  }
  ```

**Disabling the Feature**

Delete the preceding fields or leave them empty.

>[!NOTE] Note
>This feature takes effect only in Kubernetes PD disaggregation. When `hardware_type` is `Ascend950`, the base `nodeSelector` is `accelerator: huawei-npu`; the chip name label is an additional entry and does not need to be filled in for all-PR or all-DT networking. Docker-based deployment has no scheduler, so deploy according to the output of [Deploying Multi-Container PD Disaggregation Services with Docker](../docker/host/pd_disaggregation_deployment.md#starting-service) (that is, issue the Prefill command on PR and the Decode command on DT).

### KV Pooling Capability

Offload the KV cache to a shared pool through MultiConnector, enabling reuse across instances and reducing memory pressure.

**How It Works**

Allow P/D instances to share KV Cache through the KV cache pool: P instances push the computed KV Cache into the cache pool, and D instances pull and reuse it from the cache pool, thereby improving memory utilization and inference throughput in PD disaggregation scenarios.

**Enabling the Feature**

For details about this feature, see [KV Pooling Capability](../../features/inference_scheduling/kv_cache_store/README.md).

**Disabling the Feature**

Switch to a single connector other than MultiConnector, and delete the kv_cache_pool_config parameter block.
