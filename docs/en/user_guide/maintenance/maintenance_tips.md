# Configuring the MindIE Motor Service Using a YAML File

## Deploying Multiple Motor Services in the Same Cluster

If multiple sets of PD instances are deployed in the same K8s cluster, there will be correspondingly multiple sets of Coordinator and Controller instances. In this case, you need to configure different ports for different Coordinator instances to avoid port conflicts.

The default port of a Coordinator instance is 31015. If two sets of PD instances are deployed onsite, the ports of the two corresponding Coordinator instances are 31015 and 31016 respectively. The steps for modifying the ports are as follows:

  1. Go to the folder specified by the YAML file and open the corresponding file.

      ```bash
      cd examples/deployer/yaml_template/
      vim infer_service_template.yaml
      ```

  2. Search for the `name: coordinator` keyword to locate the following configuration block, modify the `nodePort` field, and save the file.

      ```yaml
      ...
      - name: coordinator
        replicas: 1
        services:
        - name: mindie-motor-coordinator-infer
          spec:
            ports:
            - nodePort: 31015          # This field needs to be modified and represents the service inference plane port
              port: 1025
              protocol: TCP
              targetPort: 1025
            selector:
              app: mindie-motor-coordinator
            sessionAffinity: None
            type: NodePort
            ...
        - name: mindie-motor-coordinator-obs
          spec:
            ports:
            - nodePort: 31017      # This field needs to be modified and represents the service metric observation port
              port: 1027
              protocol: TCP
              targetPort: 1027
            selector:
              app: mindie-motor-coordinator
            sessionAffinity: None
            type: NodePort
      ```

  3. Search for the `name: controller` keyword to locate the following configuration block, modify the `nodePort` field, and save the file.

      ```yaml
      ...
      - name: controller
        replicas: 1
        services:
        - name: mindie-motor-service
          spec:
            ports:
            - port: 1026
              protocol: TCP
              targetPort: 1026
            selector:
              app: mindie-motor-controller
            sessionAffinity: None
            type: ClusterIP
        - name: mindie-motor-observability
          spec:
            ports:
            - nodePort: 31067         # This field needs to be modified and represents the service management plane port
              port: 1027
              protocol: TCP
              targetPort: 1027
            selector:
              app: mindie-motor-controller
            sessionAffinity: None
            type: NodePort
            ...
      ```

      >[!NOTE] Note
      > If `"deploy_mode": "multi_deployment"` is configured in `user_config.json`, the traditional multi-YAML deployment method is used. The content to be modified is the same as above, but the files to be modified are different:
      >
      > - Coordinator port: Modify the `nodePort` field in `coordinator_template.yaml`.
      > - Controller port: Modify the `nodePort` field in `controller_template.yaml`.
      >
      > Example commands are as follows:
      >
      > ```bash
      > cd examples/deployer/yaml_template/
      > vim coordinator_template.yaml
      > vim controller_template.yaml
      > ```

## Deploying Coordinator/Controller/Inference Pods on Fixed Servers

By default, Coordinator, Controller, and inference Pods are randomly scheduled among the servers in the K8s cluster. To fix each Pod to a specified server, directly configure `nodeSelector` in `motor_deploy_config` of `user_config.json`; there is no need to modify the deployment YAML.

| Field | Function |
|------|------|
| `coordinator_node_selector` | Fixes the node where the Coordinator Pod is located |
| `controller_node_selector` | Fixes the node where the Controller Pod is located |
| `prefill_node_selector` | Fixes the node where the Prefill instance Pod is located |
| `decode_node_selector` | Fixes the node where the Decode instance Pod is located |
| `hybrid_node_selector` | Fixes the node where the PD aggregation (union) inference instance Pod is located |

The field value is a JSON object, where the key is the node label name and the value is the label value. You can enter any label on the node, and multiple key-value pairs must all be satisfied (AND relationship). `kubernetes.io/hostname` is a built-in K8s node name label and can be used directly. When using a custom label, first run `kubectl label node <node name> <key>=<value>` to label the node.

The following example deploys the P instance on `work-19`, and deploys the D instance, Controller, and Coordinator on `work-11` (only fields related to this feature are listed; other fields keep their original configuration):

```json
{
  "motor_deploy_config": {
    "prefill_node_selector": {
      "kubernetes.io/hostname": "work-19"
    },
    "decode_node_selector": {
      "kubernetes.io/hostname": "work-11"
    },
    "controller_node_selector": {
      "kubernetes.io/hostname": "work-11"
    },
    "coordinator_node_selector": {
      "kubernetes.io/hostname": "work-11"
    }
  }
}
```

After modifying the configuration, redeploy and check the scheduling result:

```bash
cd examples/deployer
python deploy.py --config_dir <configuration directory>
kubectl get pod -n <namespace> -o wide
```

If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](../deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment can you append `--skip-check` to the end of the original command.

When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the log.

>[!NOTE] Note
>
> - A custom selector is merged with the hardware labels (such as `accelerator` and `accelerator-type`) generated by the deployer based on `hardware_type`, and for a key with the same name, `user_config.json` prevails.
> - The preceding fields take effect for both the `infer_service_set` and `multi_deployment` deployment modes. In `single_container` mode, all components share one Pod, so they do not take effect per component.
> - In a PD aggregation scenario, the union inference instance uses `hybrid_node_selector` to fix the node. In this case, `prefill_node_selector` / `decode_node_selector` do not take effect (the selectors of the Controller and Coordinator still take effect).
