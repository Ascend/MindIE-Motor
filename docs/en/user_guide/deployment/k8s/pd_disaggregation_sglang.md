# PD-Disaggregated Service Deployment (Based on the SGLang Inference Engine)

This document guides developers through PD-disaggregated deployment in a Kubernetes environment based on the MindIE Motor SGLang inference engine.

When deploying in RBG mode (`deploy_mode: rbg`), see the [RBG Deployment Description](../../../../../examples/deployer/lib/rbg/README.md) for the PD-disaggregated service deployment configuration (based on the SGLang inference engine) and precautions.

The complete deployment process is as follows: 1. Obtain the image; 2. Prepare the configuration file; 3. Deploy and verify the service.

The following uses the DeepSeek-V4-Flash model and the Atlas 800I A3 SuperPoD server as an example to demonstrate the entire deployment process.

## Obtaining the Image

- Basic check

  1. The deployment node has completed [environment preparation](../../environment_preparation.md).

  2. Ensure that the model weight path is readable and that the number of NPU cards meets the standard configuration requirements.

- Downloading the image

  1. Go to the [Ascend image repository](https://www.hiascend.com/developer/ascendhub) and open the **mindie-motor** image repository.

  2. Open the **Image Download** tab, search for `sglang` in the search box on the right, and select the image version: `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12`.

  3. Select and download the ARM or x86 image based on the OS architecture.

  4. After the download is complete, confirm that all worker nodes in the Kubernetes cluster can use the image.

## Preparing the Configuration File

Obtain the configuration file for this example from the MindIE Motor repository:

1. Clone the repository and go to the repository root directory:

   ```bash
   git clone https://gitcode.com/Ascend/MindIE-Motor.git
   cd MindIE-Motor
   ```

2. The configuration file is located in `model_configs/sglang/models/deepseek_v4_flash_0731/A3`, that is, the `env.json` and `user_config.json` files in that directory.

3. Modify the following fields in `user_config.json` based on the actual environment:

   **`image_name`**: Enter the image name downloaded in the preceding section.

   **`weight_mount_path`**: Mount directory of the model weights in the container.

   **`model-path`**: Located in the `engine_config` of Prefill and Decode. Enter the model weight path under the mount directory.

   **`served-model-name`**: `deepseek-v4-flash` in this example.

   **`job_id`**: `mindie-motor-sglang` in this example, which will be used as the Kubernetes namespace later.

## Customizing Pod Labels, Resources, Scheduling Policies, and Other Content

To customize the Pod labels, resource requests, scheduling policies, and other content in the YAML configuration template, directly modify the `template_spec` field in the `user_config.json` file. For examples, see [Component-Level Template Override (templateSpec)](../../../../zh/user_guide/configuration/config_reference.md#template-spec).

## Service Deployment and Verification

The following deployment and verification commands are run on the master node of the Kubernetes cluster. Logs, diagnosis files, and caches written by components must be viewed on the node where the corresponding component is located.

1. Obtain the startup script.

   The startup script is already included when the repository is cloned, so you can use it directly. The script is located in `MindIE-Motor/examples/deployer`.

2. Start the service.

   ```bash
   # The namespace must be consistent with job_id in user_config.json
   kubectl create namespace mindie-motor-sglang

   # --config_dir specifies the directory where the configuration files are located
   cd examples/deployer
   # You can add --dry-run first to only generate and check the resource manifests
   python3 deploy.py --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3 --dry-run
   python3 deploy.py --config_dir ../../model_configs/sglang/models/deepseek_v4_flash_0731/A3
   ```

   >[!NOTE] Note
   >
   >- If the service fails to start, check whether the configuration file (user_config.json) and environment variable configuration file (env.json) are correctly configured. After the changes are complete, first refer to [Step 6](#step0006) to terminate the service and then restart it. For more details about locating service deployment failures, see the [Deployment Failure Troubleshooting Guide](../troubleshooting_guide.md).
   >- The security pre-check is also run before the startup and `--dry-run` preview.
   >- If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](./README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

   When the deployment command is complete, `all deploy end.` and `Deploy complete.` appear in the log.

3. View the status.

   ```bash
   kubectl get pods -n mindie-motor-sglang -o wide
   ```

   | Service Pod Name                    | Description                |
   | ---------------------------- | ----------------- |
   | `mindie-motor-controller-*`  | Service management              |
   | `mindie-motor-coordinator-*` | Request scheduling and service entry         |
   | `mindie-motor-mf-store`                   | KV Cache transfer       |
   | `sglang-p*`                  | Prefill instance        |
   | `sglang-d*`                  | Decode instance         |
   | `mindie-motor-kv-conductor-*`             | KV affinity scheduling (not present if disabled) |

4. View logs.

   **Viewing container output**

   ```bash
   # In the examples/deployer directory
   # Change name_space to mindie-motor-sglang
   vim log_collect/log_config.ini
   # Collect logs and persist them to disk
   bash show_log.sh
   ```

   `show_log.sh` collects the standard output and standard errors of Pod containers and saves them to `examples/deployer/log_collect/log/` on the deployment side.

   **Viewing component logs, diagnosis files, and caches**

   When deploying using the standard template with the existing `plog-path` hostPath log volume, the log files, diagnosis files, and caches written by the components in the Pod are located by default in `<host log root>/<model name>/<service_id>/<Pod name>/<container name>/` on the host where they are located. The host log root is the same as `motor_common_env.MOTOR_LOG_ROOT_PATH` in `env.json` by default, and is `/root/ascend/log` if not configured; `multi_deployment` can specify the host log root through `logging_config.host_log_dir`. `service_id` is generated as `<job_id>_<Beijing time YYYYMMDDhhmmss>` in the environment generation phase. For the hostPath scope, component subdirectories, and control-plane directory, see [Log and Diagnosis File Directory](../../../../zh/user_guide/maintenance/log_directory.md).

5. Verify the service.

   When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

   - node_ip: IP address of the node that exposes the Coordinator Infer NodePort.
   - infer_port: coordinator_infer_node_port in user_config.json.
   - model: served-model-name in engine_config.

   ```bash
   curl -s http://<node_ip>:<infer_port>/v1/models

   curl -X POST http://<node_ip>:<infer_port>/v1/chat/completions \
     -H "Content-Type: application/json" \
     -d '{
       "model": "<model>",
       "messages": [{"role": "user", "content": "who are you?"}],
       "max_tokens": 360,
       "stream": true
     }'
   ```

   If `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned, the service is not ready yet. Wait until Prefill, Decode, and MF Store are ready and then retry.

   If streaming JSON is returned, inference is working normally. For more interfaces, see [Service Interfaces](../../../../zh/user_guide/api/service_interfaces.md).

6. <a id="step0006"></a>Terminate the service.

   ```bash
   # Run in the examples/deployer directory; the namespace is consistent with job_id
   bash delete.sh mindie-motor-sglang
   ```
