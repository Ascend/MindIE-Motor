# Deploying Multiple Sets of Services in the Same Namespace

This document describes how to deploy multiple independent Motor services in the same Kubernetes namespace, and applies only to the default deployment mode `infer_service_set`. The startup steps of a single set still follow [PD-Disaggregated Service Deployment](../README.md#k8s-pd-disaggregation) or [PD-Colocated Service Deployment](./pd_aggregation_deployment.md). This document only describes how to configure, access, and uninstall the second set.

In addition, the `multi_deployment`, `single_container`, and `rbg` deployment modes do not assign service numbers, and resource names remain unchanged. These three modes cannot share a namespace with another deployment mode, and redeployment in the same mode still updates the original resources. A namespace that already has services of these types cannot have `infer_service_set` appended either. When they are mixed, the deployer reports an error before writing cluster resources. Docker and Slurm are not covered by the Kubernetes multi-service deployment described here.

## How Services Are Distinguished

Multiple sets of services are controlled by `motor_deploy_config.enable_multi_service`, which defaults to `false` (disabled). `job_id` is still the namespace.

When it is disabled, the original names are used: no `serviceN` prefix is added, the ConfigMap is `motor-config`, and the InferServiceSet retains the template root name (default `vllm`). When a set of live services already exists in this namespace, running `deploy.py` again reports an error directly, without overwriting or creating another set.

When it is enabled, the deployer reads the InferServiceSets still live in this namespace and assigns "largest number + 1". The first set in an empty namespace is `service1`. If `service_name` is written in the configuration, the deployer ignores it, and the number is assigned only by the deployer.

The switches of live services in the same namespace must be consistent, subject to the currently live set:

- If a service without `serviceN` already exists, you cannot enable the switch to deploy another set.
- If numbered services already exist, you cannot disable the switch for deployment. To continue maintaining this set of services, keep `enable_multi_service` as `true` in the configuration.
- If no live service exists in the namespace, the switch can be either enabled or disabled. The `motor-config` left after manually deleting an InferServiceSet does not count as a live service, does not prevent redeployment, and does not push up the next number. An InferServiceSet being deleted also does not count.

The number appears only when the switch is enabled, is added before the original template name, and the original name is retained. The InferServiceSet name of the default template is `vllm`, so Pods are named as follows:

| Role | Pod Name |
| --- | --- |
| Controller | `service1-vllm-0-controller-0-<hash>` |
| Coordinator | `service1-vllm-0-coordinator-0-<hash>` |
| Prefill | `service1-vllm-0-prefill-0-0` |
| Decode | `service1-vllm-0-decode-0-0` |

The second set in the same namespace is `service2-vllm-0-*`, and the third set is `service3-vllm-0-*`. Another namespace starts again from its own `service1`. Deployed Pods without `serviceN-` in their names are not renamed.

When the switch is enabled, each set of services also has its own:

| Object | Name |
| --- | --- |
| InferServiceSet | `serviceN-vllm` |
| ConfigMap | `motor-config-serviceN` |
| Ownership label | `motor.mindie.io/service=serviceN` |
| Manifest directory | `examples/deployer/output_yamls/<namespace>/serviceN` |

The inference entry, configuration, and uninstallation are all based on these names. The entry of one set of services does not select Pods of another set.

## Deploying the Next Set

The following commands are run on the K8s management node in the `examples/deployer` directory. The first set is ready in `mindie-motor` and is deployed with `enable_multi_service` enabled. If the first set is deployed with the switch disabled, you cannot start another set beside it. Uninstall it first, enable the switch, and deploy again.

1. Copy the `user_config.json` and `env.json` of the first set to a separate directory, to avoid overwriting the configuration in use by the first set. The directory pointed to by `--config_dir` must contain both files. Copying only `user_config.json` causes an error and exit due to the missing `env.json`. Keep `job_id` as the same namespace, and keep `enable_multi_service` as `true`.

2. Fill in three distinct NodePorts for the second set. NodePorts cannot be duplicated within the entire cluster, and the range is 30000-32767. The three fields must be written together. If none of them is written, the template ports `31015`, `31017`, and `31027` are used, and the second set conflicts with the first set.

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
    | coordinator_infer_node_port | Inference entry | 31015 |
    | coordinator_obs_node_port | Coordinator observability port | 31017 |
    | controller_observability_node_port | Controller observability port | 31027 |

3. Start the second set. The deployer assigns `service2` and does not overwrite `service1`.

    ```bash
    cd examples/deployer
    python3 deploy.py --config_dir <*configuration directory of the second set*>
    ```

    The security pre-check is also run when the second set is started.

    If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

    When the deployment command is complete, `all deploy end.` and `Deploy complete.` appear in the log.

4. Confirm that both sets exist and that their names do not overlap.

    ```bash
    kubectl get pods -n mindie-motor -o wide
    kubectl get pods -n mindie-motor -l motor.mindie.io/service=service2
    ```

5. Send requests to the inference NodePort of the second set itself. The port is the `coordinator_infer_node_port` of the second set.

    When inference TLS is enabled, use the domain or IP covered by the certificate of the second set and the corresponding CA according to the [HTTPS verification method](README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled, where `<node_ip>` is the IP address of a cluster node.

    ```bash
    curl -X POST http://<node_ip>:31025/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<served_model_name>",
        "messages": [{"role": "user", "content": "who are you?"}],
        "max_tokens": 64,
        "stream": false
      }'
    ```

To deploy a third set, repeat the preceding steps and use another group of unoccupied port values. The deployer assigns `service3`.

## Uninstallation

The uninstallation command must be run in the `examples/deployer` directory so that the script can find the manifests generated at that time.

Uninstalling only one set:

```bash
bash delete.sh mindie-motor service2
```

This command deletes the manifests of `service2`, Pods with the label `motor.mindie.io/service=service2`, and the ConfigMap `motor-config-service2`. `service1` and other sets continue running. If the corresponding `output_yamls/mindie-motor/service2` does not exist, the command reports an error and stops, and does not switch to uninstalling the entire namespace.

Uninstalling all services in this namespace:

```bash
bash delete.sh mindie-motor
```

When the second parameter is not provided, the command deletes the manifests and Pods of each set in the namespace, as well as `motor-config` and `motor-config-serviceN`.

## Result Example

The following screenshots come from a deployment in the default namespace `mindie-motor`. Three sets of services are `1/1 Running` at the same time, and the Pod names are `service1-vllm-0-*`, `service2-vllm-0-*`, and `service3-vllm-0-*`.

![Three sets of services Running at the same time](../../../../zh/imgs/multi_service_pods.png)

A completion request is sent to the inference entry `30501` of `service1`, and HTTP 200 is returned, with the model being `qwen`. The port used this time is the separately configured 30501, not the template default 31015.

![service1 inference returns HTTP 200](../../../../zh/imgs/multi_service_infer.png)

Then `bash delete.sh mindie-motor service2` is executed. The four Pods of `service2` enter `Terminating`, while `service1` and `service3` remain `Running`. The lower half of the same figure also contains a `bash delete.sh mindie-multi-service` without a service name, which uninstalls the entire set of objects in another namespace.

![Uninstalling only service2](../../../../zh/imgs/multi_service_delete.png)

## Usage Restrictions

- `serviceN` only distinguishes deployment objects in the same namespace, and does not replace Kubernetes permissions, quotas, or network isolation.
- `show_log.sh` reads `log_collect/log_config.ini`. When `service_name` is left empty, all services in the namespace are collected. When it is set to `service2`, only that set is collected. When collecting by number, the set must be deployed with the switch enabled, because only then do the Pods have the `motor.mindie.io/service` label.
- `python3 deploy.py --update_scaling_policy <policy.json>` requires that only one InferServiceSet exists in the namespace. When more than one exists, the command exits with an error instead of selecting one to modify. The top level of `<policy.json>` can contain only the two fields `namespace` and `roles`, `roles` allows only `prefill` / `decode`, and the policy of each role supports only `type: HPA` and `spec`.
- When two deployments are run on the same empty namespace at the same time, they may read the same number. Wait until the previous deployment is complete before starting the next one.
