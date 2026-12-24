# Deploying Multiple Services in the Same Namespace

This document explains how to deploy multiple independent Motor services in the same Kubernetes namespace. The multiple-service deployment applies only to the default deployment mode `infer_service_set`. The startup steps for a single service still follow [PD Disaggregation Service Deployment](../README.md#k8s-pd-disaggregation) or [PD Aggregation Service Deployment](./pd_aggregation_deployment.md); this document only explains how to configure, access, and uninstall the second service.

In addition, the `multi_deployment`, `single_container`, and `rbg` deployment modes do not assign service sequence numbers, and the resource names remain the same as before. These three modes cannot share a namespace with another deployment mode, and redeploying in the same mode still updates the original resources; a namespace that already has such services cannot additionally add `infer_service_set`. When mixed, the deployer reports an error before writing cluster resources. Docker and Slurm do not belong to the Kubernetes multi-service deployment described here.

## How Services Are Distinguished

Multiple services are controlled by `motor_deploy_config.enable_multi_service`, which defaults to `false` (disabled). `job_id` is still the namespace.

When disabled, the original names are kept: no `serviceN` prefix is added, the ConfigMap is `motor-config`, and the InferServiceSet keeps the template root name (default `vllm`). When a surviving service already exists in this namespace, running `deploy.py` again reports an error directly, without overwriting or splitting out another service.

When enabled, the deployer reads the surviving InferServiceSets in the namespace and assigns "maximum number + 1". The first service in an empty namespace is `service1`. If `service_name` is written in the configuration, the deployer ignores it; the sequence number is assigned only by the deployer.

The switches of surviving services in the same namespace must be consistent, taking the currently surviving service as the reference:

- When a service without the `serviceN` prefix already exists, you cannot turn on the switch to deploy another one.
- When a numbered service already exists, you cannot turn off the switch to deploy. To continue operating this service, keep `enable_multi_service` as `true` in the configuration.
- When there is no surviving service in the namespace, the switch can be turned on or off. The `motor-config` left after manually deleting the InferServiceSet is not counted as a surviving service, so it does not block redeployment and does not raise the next sequence number. An InferServiceSet that is being deleted is also not counted.

The sequence number appears only when the switch is enabled and is added before the template's original name, with the original name kept. The InferServiceSet name of the default template is `vllm`, so the Pods look like:

| Role | Pod Name |
| --- | --- |
| Controller | `service1-vllm-0-controller-0-<hash>` |
| Coordinator | `service1-vllm-0-coordinator-0-<hash>` |
| Prefill | `service1-vllm-0-prefill-0-0` |
| Decode | `service1-vllm-0-decode-0-0` |

The second service in the same namespace is `service2-vllm-0-*`, and the third is `service3-vllm-0-*`. Another namespace starts over from its own `service1`. Pods that are already deployed and have no `serviceN-` in their names are not renamed.

When the switch is enabled, each service also has its own:

| Object | Name |
| --- | --- |
| InferServiceSet | `serviceN-vllm` |
| ConfigMap | `motor-config-serviceN` |
| Ownership label | `motor.mindie.io/service=serviceN` |
| Manifest directory | `examples/deployer/output_yamls/<namespace>/serviceN` |

The inference entry point, configuration, and uninstallation all use this service's names. The entry point of one service does not select the Pods of another service.

## Deploying the Next Service

The following commands run in the `examples/deployer` directory on the K8s management node. The first service is already ready in `mindie-motor` and was deployed with `enable_multi_service` enabled. If the first service is disabled, you cannot start another one alongside it; uninstall it first, then turn on the switch and redeploy.

1. Copy the first service's `user_config.json` to a separate directory to avoid overwriting the configuration in use by the first service. Keep `job_id` as the same namespace and keep `enable_multi_service` as `true`.

2. Fill in three mutually different NodePorts for the second service. NodePorts must not repeat within the entire cluster, and the range is 30000-32767. The three fields must be written together; when none are written, the template ports `31015`, `31017`, and `31027` are used, and the second service will conflict with the first.

    ```json
    "motor_deploy_config": {
      "job_id": "mindie-motor",
      "enable_multi_service": true,
      "coordinator_infer_node_port": 31025,
      "coordinator_obs_node_port": 31037,
      "controller_observability_node_port": 31047
    }
    ```

    | Field | Purpose | Template Default |
    | --- | --- | --- |
    | coordinator_infer_node_port | Inference entry point | 31015 |
    | coordinator_obs_node_port | Coordinator observability port | 31017 |
    | controller_observability_node_port | Controller observability port | 31027 |

3. Start the second service. The deployer assigns `service2` and does not overwrite `service1`.

    ```bash
    cd examples/deployer
    python3 deploy.py --config_dir <second service configuration directory>
    ```

    The security precheck is also executed when starting the second service.

    If the command indicates that the Inference TLS or API Key security precheck failed, see [Deployment Security Precheck](README.md#deployment-security-precheck) to complete the security configuration. Only when the existing configuration must be kept in an isolated test environment, append `--skip-check` to the end of the original command.

    When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs.

4. Confirm that both services exist and their names do not overlap.

    ```bash
    kubectl get pods -n mindie-motor -o wide
    kubectl get pods -n mindie-motor -l motor.mindie.io/service=service2
    ```

5. Send requests to the second service's own inference NodePort. Use the second service's `coordinator_infer_node_port` as the port.

    When inference TLS is enabled, use the domain name or IP covered by the second service's certificate and the corresponding CA according to [HTTPS Verification](README.md#verify-inference-tls). The HTTP example below applies to an isolated test environment with inference TLS disabled, where `<node_ip>` is a cluster node IP.

    ```bash
    curl -X POST http://<node_ip>:31025/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<served_model_name>",
        "messages": [{"role": "user", "content": "Who are you?"}],
        "max_tokens": 64,
        "stream": false
      }'
    ```

When deploying the third service, repeat the steps above and switch to another set of unoccupied ports. The deployer assigns `service3`.

## Uninstallation

The uninstallation command must run in the `examples/deployer` directory so that the script can find the manifests generated at that time.

Uninstall only one service:

```bash
bash delete.sh mindie-motor service2
```

This command deletes the manifests of `service2`, the Pods with the label `motor.mindie.io/service=service2`, and the ConfigMap `motor-config-service2`. `service1` and other services continue running. When the corresponding `output_yamls/mindie-motor/service2` does not exist, the command reports an error and stops, rather than uninstalling the entire namespace.

Uninstall all services in this namespace:

```bash
bash delete.sh mindie-motor
```

Without the second parameter, the manifests and Pods of every service under that namespace are deleted, as well as `motor-config` and `motor-config-serviceN`.

## Example Results

The following screenshots come from a deployment in the default namespace `mindie-motor`. Three services are in the `1/1 Running` state at the same time, with Pod names `service1-vllm-0-*`, `service2-vllm-0-*`, and `service3-vllm-0-*` respectively.

![Three services Running at the same time](../../../imgs/multi_service_pods.png)

Send a completion request to the inference entry point `30501` of `service1`, which returns HTTP 200 with model `qwen`. The port used this time is the separately configured 30501, not the template default 31015.

![service1 inference returns HTTP 200](../../../imgs/multi_service_infer.png)

Then run `bash delete.sh mindie-motor service2`. The four Pods of `service2` enter `Terminating`, while `service1` and `service3` remain `Running`. The lower half of the same figure also contains a `bash delete.sh mindie-multi-service` without a service name, which uninstalls the whole set of objects in another namespace.

![Uninstalling only service2](../../../imgs/multi_service_delete.png)

## Usage Limitations

- `serviceN` only distinguishes deployment objects within the same namespace and does not replace Kubernetes permissions, quotas, or network isolation.
- `show_log.sh` reads `log_collect/log_config.ini`. When `service_name` is left empty, logs of all services in the namespace are collected; when it is written as `service2`, only that service is collected. When collecting by sequence number, the service must have been deployed with the switch enabled, because only then do the Pods carry the `motor.mindie.io/service` label.
- `python3 deploy.py --update_scaling_policy` requires that the namespace has only one InferServiceSet. When there is more than one, the command reports an error and exits, without selecting one of them to modify.
- When two deployments run against the same empty namespace at the same time, they may read the same sequence number. Wait for the previous deployment to complete before starting the next one.
