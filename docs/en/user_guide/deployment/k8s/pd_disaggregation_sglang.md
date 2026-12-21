# PD Disaggregation Service Deployment (Based on the SGLang Inference Engine)

This document guides developers through PD disaggregation deployment in a Kubernetes environment based on the SGLang inference engine of MindIE Motor.

Complete deployment process: 1. Obtain the image; 2. Prepare configuration files; 3. Deploy and verify the service.

The following uses the DeepSeek-V4-Flash model and an Atlas 800I A3 as an example to demonstrate the entire deployment process.

## Obtaining the Image

- Basic Check

  1. The deployment node has completed [environment preparation](../../environment_preparation.md).

  2. Ensure that the model weight path is readable and that the number of NPU cards meets the standard configuration requirements.

  3. When using the RBG backend, the cluster must have the `RoleBasedGroup`, `RoleInstanceSet`, `RoleInstance`, `RoleBasedGroupScalingAdapter`, and `CoordinatedPolicy` CRDs and their corresponding controllers pre-installed. When default Gang Scheduling is enabled, Volcano must also be installed. For details about the pre-installation preparations, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md). You can run the following command to confirm that the resources are registered:

  ```bash
  kubectl api-resources | grep -E 'rolebasedgroup|roleinstanceset|roleinstance|coordinatedpolicy'
  ```

- Downloading the Image

  1. Go to the [Ascend Image Repository](https://www.hiascend.com/developer/ascendhub) and open the **mindie-motor** image repository.

  2. Open the **Image Download** tab, search for `sglang` in the search box on the right, and select the image version: `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12`.

  3. Select the ARM or x86 image according to the operating system architecture and download it.

  4. After downloading, confirm that all worker nodes in the Kubernetes cluster can use this image.

## Preparing Configuration Files

Obtain the configuration files for this example from the MindIE Motor repository:

1. Clone the repository and enter the repository root directory:

   ```bash
   git clone https://gitcode.com/Ascend/MindIE-Motor.git
   cd MindIE-Motor
   ```

2. The configuration files are located in `model_configs/sglang/models/deepseek_v4_flash_0731/A3`, namely `env.json` and `user_config.json` in that directory.

3. Modify the following fields in `user_config.json` according to your actual environment:

   **`image_name`**: Enter the image name downloaded in the previous section.

   **`weight_mount_path`**: The mount directory of the model weights inside the container.

   **`model-path`**: Located in the `engine_config` of Prefill and Decode, enter the model weight path under the mount directory.

   **`served-model-name`**: In this example, it is `deepseek-v4-flash`.

   **`job_id`**: In this example, it is `mindie-motor-sglang`, which will be used as the Kubernetes namespace later.

### Deploying in RBG Mode

Merge the following fields into `motor_deploy_config` in `user_config.json`; keep the other SGLang Prefill, Decode, and MF Store configurations unchanged:

```json
   "motor_deploy_config": {
     "deploy_mode": "rbg",
     "job_id": "mindie-motor-sglang",
     "rbg_config": {
       "name": "sglang",
       "logical_service_name": "sglang",
       "restart_policy_by_role": {
         "prefill": "RecreateRoleInstanceOnPodRestart",
         "decode": "RecreateRoleInstanceOnPodRestart"
       }
     }
   }
```

`rbg_config` field descriptions (for the complete configuration, see [Configuration Parameters](../../configuration/config_reference.md#motor_deploy_config)):

| Field | Description |
|------|-------------|
| `name` | The RoleBasedGroup resource name. When not configured, `logical_service_name` is used; when neither is configured, `vllm` is used ultimately. |
| `logical_service_name` | The logical name of the business Service, defaulting to `vllm`. Both names must be Kubernetes DNS labels of no more than 63 characters; in this example, both are explicitly set to `sglang`. |
| `restart_policy_by_role` | Whether to recreate the entire RoleInstance when a Pod restarts, set by engine Role (here `prefill` and `decode`). Available values are `None` and `RecreateRoleInstanceOnPodRestart`. A Role with DP domain scale-in enabled must use `None`. |
| `gang_scheduling` | Whether to enable group-level Gang Scheduling. It defaults to `true` for the first deployment, and Volcano is required when enabled. |
| `scheduler_name` | The Pod scheduler name. It defaults to `volcano` for the first deployment. The current A3 example has hardware scheduling annotations, so `volcano` must be used. |
| `coordinated_policy` | An optional Role coordination policy for scaling/rolling updates. When omitted for the first deployment, a default CoordinatedPolicy with the same name is generated. HPA auto scaling is configured separately through the top-level `scaling_policy`. |

Only the RBG-specific fields are layered in here. You must keep the `hardware_type`, number of NPUs per Pod, number of instance Pods, engine parallel parameters, and MF Store configuration from the selected model's and machine type's typical configuration; do not uniformly change them to the example values. When `gang_scheduling` and `scheduler_name` are omitted, Volcano Gang Scheduling is enabled by default for the first deployment. RBG creates Roles such as Controller, Coordinator, Prefill, Decode, and MF Store.

The current SGLang example uses an Atlas 800I A3 (`800I_A3`). RBG generates the `sp-block` hardware scheduling annotation, so you must use `scheduler_name: volcano` and cannot change it to `default-scheduler`. Selecting a supernode affinity scheduling policy is not currently supported; to deploy Prefill or Decode on specific nodes, configure the Kubernetes `nodeSelector` through `prefill_node_selector` or `decode_node_selector`, respectively. If you later use an A2 or 950 typical configuration, likewise keep the machine type resources and network parameters in the corresponding directory; Ascend 950PR&950DT products must also use Volcano.

RBG mode does not support ScaleP2D or container snapshots. When Gang Scheduling is enabled, all enabled Roles must use the same scheduler, and Role dependencies cannot be configured. For complete prerequisites and limitations, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md).

## Service Deployment and Verification

The following deployment and verification commands are executed on the master node of the Kubernetes cluster; logs, diagnostic files, and caches written by components must be viewed on the node where the corresponding component resides.

1. Obtain the startup script.

   The startup script is already included when you clone the repository and can be used directly. The script is located in `MindIE-Motor/examples/deployer`.

2. Start the service.

   ```bash
   # The namespace must be consistent with job_id in user_config.json
   kubectl create namespace mindie-motor-sglang

   # --config_dir specifies the directory where the configuration file is located
   cd examples/deployer
   # You can first add --dry-run to only generate and check the resource manifests
   python3 deploy.py --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3 --dry-run
   python3 deploy.py --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3
   ```

   >[!NOTE] Note
   >
   >- If starting the service fails, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are configured correctly. After making the changes, first refer to [Step 6](#step0006) to terminate the service and then restart it. For more details about troubleshooting service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).
   >- All deployment backends (including RBG) perform a security precheck before startup and `--dry-run` preview.
   >- If the command indicates that the inference TLS or API Key security precheck failed, see [Deployment Security Precheck](./README.md#deployment-security-precheck) to complete the security configuration. Only append `--skip-check` to the end of the original command if you need to keep the existing configuration in an isolated test environment.

   When the deployment command finishes, `all deploy end.` and `Deploy complete.` appear in the log.

3. Check the status.

   ```bash
   kubectl get pods -n mindie-motor-sglang -o wide
   ```

   In RBG mode, also check RoleBasedGroup and RoleInstance:

   ```bash
   kubectl get rolebasedgroup,roleinstance,coordinatedpolicy -n mindie-motor-sglang
   kubectl get pods,svc -n mindie-motor-sglang -o wide
   kubectl describe rolebasedgroup sglang -n mindie-motor-sglang
   ```

   If a top-level `scaling_policy` is configured, also check the HPA and ScalingAdapter:

   ```bash
   kubectl get rolebasedgroupscalingadapter,hpa -n mindie-motor-sglang
   ```

   | Service Pod Name | Description |
   | ---------------------------- | ----------------- |
   | `mindie-motor-controller-*` | Service management |
   | `mindie-motor-coordinator-*` | Request scheduling and service entry |
   | `mindie-motor-mf-store` | KV Cache transfer |
   | `sglang-p*` | Prefill instance |
   | `sglang-d*` | Decode instance |
   | `mindie-motor-kv-conductor-*` | KV affinity scheduling (not present if disabled) |

4. View logs.

   **Viewing Container Output**

   ```bash
   # In the examples/deployer directory
   # Change name_space to mindie-motor-sglang
   vim log_collect/log_config.ini
   # Collect logs and persist them to disk
   bash show_log.sh
   ```

   `show_log.sh` collects the standard output and standard error of Pod containers and saves them in `examples/deployer/log_collect/log/` on the deployment side.

   **Viewing Component Logs, Diagnostic Files, and Caches**

   When you deploy with the standard template that uses the existing `plog-path` hostPath log volume, the log files, diagnostic files, and caches written by each component in a Pod are by default located in `<host log root>/<model name>/<service_id>/<Pod name>/<container name>/` on the host where the Pod resides. The host log root is by default the same as `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json`, or `/root/ascend/log` when not configured; `multi_deployment` can specify the host log root through `logging_config.host_log_dir`. `service_id` is generated during environment generation as `<job_id>_<Beijing time YYYYMMDDhhmmss>`. For the mount scope, component subdirectories, and control plane directories, see [Log and Diagnostic File Directories](../../maintenance/log_directory.md).

5. Verify the service.

   When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to [HTTPS Verification](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

   ```bash
   # Replace <coordinator_node_ip> with the IP address of the node where the Coordinator resides, which can be found in the "Node IP" field at the end of the deployment log.
   # Replace <served_model_name> with the value of the served-model-name field in engine_config.
   # The default NodePort of the inference service is 31015. If you entered y after the port conflict prompt during deployment, replace 31015 with the Coordinator inference port displayed at the end of the deployment log.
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

   If `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned: the service is not ready yet. Wait until Prefill, Decode, and MF Store are ready and try again.

   If streaming JSON is returned: inference is working normally. For more interfaces, see [Service Interfaces](../../api/service_interfaces.md).

6. <a id="step0006"></a>Terminate the service.

   ```bash
   # Execute in the examples/deployer directory. The namespace is the same as job_id.
   bash delete.sh mindie-motor-sglang
   ```

## RBG Scaling

For manual scaling, modify `p_instances_num` or `d_instances_num` and then run:

```bash
python3 deploy.py \
  --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3 \
  --update_instance_num
```

If the command indicates that the Inference TLS or API Key security precheck failed, see [Deployment Security Precheck](README.md#deployment-security-precheck) to complete the security configuration. Only append `--skip-check` to the end of the original command if you need to keep the existing configuration in an isolated test environment.

In RBG mode, the `replicas` of the corresponding Role in the online RoleBasedGroup is updated. If the target Role already has a deployer-managed HPA or RoleBasedGroupScalingAdapter, the script refuses manual scaling. For complete operations, see [Manual Scaling](../../features/scaling_deployment/manual_scaling.md).

Auto scaling generates an HPA through the top-level `scaling_policy` in `user_config.json` and enables the ScalingAdapter for the corresponding Role. For configuration, deactivation, and verification, see [Automatic Elastic Scaling](../../features/scaling_deployment/auto_scaling.md#rbg-automatic-scaling). You can check the resources using the following commands:

```bash
kubectl get rolebasedgroupscalingadapter,hpa -n mindie-motor-sglang
kubectl describe hpa -n mindie-motor-sglang
```
