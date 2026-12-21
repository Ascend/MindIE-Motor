# Instance Rescheduling

## Feature Introduction

Instance rescheduling is used to automatically reclaim a faulty instance and create a new instance on a healthy node when an unrecoverable fault occurs on the Pod of an inference instance or on the node where it resides, thereby reducing manual intervention and service capacity loss. In a Kubernetes cluster, MindIE Motor first detects the exception, isolates the faulty instance from the scheduling pool, and triggers the abnormal Pod to exit. Then, MindCluster reclaims the original instance, reallocates NPU resources, and creates a Pod. Finally, MindIE Motor completes the registration and assembly of the new instance and starts the inference engine.

Instance rescheduling and [request rescheduling](./request_rescheduler.md) operate at different levels. Instance rescheduling restores the capacity of inference instances, while request rescheduling forwards affected inference requests to other healthy instances. The two capabilities can be used simultaneously to shorten the request interruption time during a fault.

> [!NOTE] NOTE
> Instance rescheduling does not need to be enabled separately in `user_config.json`. The current Motor deployment template configures `fault-scheduling: grace` and `fault-retry-times: "10000"` for inference Pods by default. When Infer Operator is used to manage workloads, `fault-scheduling` also supports the `external-*` mode in which Infer Operator takes over Pod deletion.

### Working Principle

1. NodeManager continuously monitors the inference engine status within its own Pod and reports instance heartbeats to the Controller. The Controller also detects hardware faults through the node and NPU fault information maintained by MindCluster.
2. When the Controller confirms that an instance is abnormal, it marks the instance as `INACTIVE` and notifies the Coordinator to remove the instance, preventing new requests from being scheduled to the faulty instance. For multi-Pod instances where some Pods are disconnected, the Controller also notifies the still-reachable NodeManagers to exit, avoiding the coexistence of old and new Pods in the same collective communication group.
3. For engine process faults, Motor first attempts the enabled lightweight recovery strategy, such as restarting the engine in place. If recovery fails or the conditions for lightweight recovery are not met, NodeManager exits in an abnormal state, and K8s and MindCluster enter the instance rescheduling process.
4. MindCluster processes the faulty instance according to `fault-scheduling` and `fault-retry-times`, deletes the original instance Pod, reselects a healthy node that satisfies the resource, affinity, and hardware type constraints, and creates a new Pod.
5. The NodeManager in the new Pod registers with the Controller. The Controller reassembles the instance by `job_name` and role, assigns an instance ID to the new instance, and issues startup commands to all NodeManagers.
6. NodeManager starts the inference engine and resumes heartbeats. After all instance endpoints are ready, the status changes from `INITIAL` to `ACTIVE`, and the Controller republishes the new instance to the Coordinator to resume request scheduling.

If the NPU on the faulty node is still marked as unavailable, the new instance will not be rescheduled to that faulty resource. The actual rescheduling location is determined by Kubernetes and MindCluster based on resource availability, node labels, affinity, and fault isolation status.

### Constraints and Limitations

| Constraint Dimension | Requirement |
| -------------------- | ----------- |
| Deployment Mode | Only K8s deployment is supported, and it depends on MindCluster to manage inference tasks. Docker-only deployment has no instance scheduler and does not support instance rescheduling. |
| Inference Engine | vLLM and SGLang are supported. Instance rescheduling operates at the container and instance lifecycle layer and does not depend on the request protocol. |
| Software Dependencies | Kubernetes, Volcano, Ascend Device Plugin, ClusterD, and MindCluster Infer Operator that match the current Motor version must be installed. For matching versions, see [Version Matching Notes](../../../release_note_motor_en.md). |
| Resource Requirements | The cluster must contain healthy resources that meet the requirements for the instance's NPU count, hardware model, node labels, affinity, and network topology. When resources are insufficient, the new Pod remains in `Pending` and the instance cannot be recovered. |
| Multi-Pod Instance | Instance-level rescheduling requires reclaiming and rebuilding the complete instance. Direct deletion of a single Pod in a P/D multi-Pod instance does not guarantee triggering complete instance rescheduling, and may also cause the remaining Pods to wait for collective communication. When verifying fault recovery, trigger it through a real fault or through the instance-level method supported by the deployment platform. |
| RoCE Network | When the RoCE network is not configured or is unhealthy, single-machine inference instances in non-SuperPoD scheduling scenarios may still complete scheduling normally, but KV transfer between inference instances may be abnormal, causing the inference task to fail to run normally. In SuperPoD scheduling scenarios, the same risk exists when the number of logical SuperPoDs is 1. An instance being in `Running` or having completed rescheduling does not mean that the KV transfer link is normal. For details, see the MindCluster 26.0 document *[Deploying MindIE Motor Inference Tasks](https://www.hiascend.com/document/detail/en/mindcluster/2600/clustersched/dlug/docs/en/scheduling/usage/mindie_motor_best_practice/01_deploying_mindie_motor.md)*. |
| Service Continuity | From the time the faulty instance is removed from the scheduling pool until the new instance becomes `ACTIVE`, the instance does not accept new requests. If there are no other healthy instances, the inference interface may be temporarily unavailable; whether requests already being executed on the faulty instance are resumed depends on the request rescheduling configuration. |
| State Data | Instance rescheduling creates a new Pod and restarts the engine, and non-persistent data local to the Pod is not retained. Model weights, configuration, logs, and KV Cache must use shared storage or persistent volumes as required by the service. |
| Other Features | Container snapshots can shorten the engine recovery time after rescheduling; under PR/DT heterogeneous deployment, Prefill can only be rescheduled to PR nodes, and Decode can only be rescheduled to DT nodes. When there are no idle nodes of the corresponding type, recovery is not possible. |

## Feature Usage

### Environment Preparation

- Kubernetes, Volcano, and MindCluster components have been installed as described in [Environment Preparation](../../environment_preparation.md), and Infer Operator is running properly.
- The inference service has been created using the K8s deployment mode provided by Motor, and Controller, Coordinator, and inference instances are all ready.
- The cluster has idle healthy nodes that meet the resource and scheduling constraints of the faulty instance; for multi-Pod instances, the resource requirements of the complete instance must also be met at once.
- If requests need to continue being processed during recovery, keep at least one healthy instance of the same role, and enable [request rescheduling](./request_rescheduler.md) as required by the business.

### Usage Example

The inference Pod template of Motor contains the following labels by default, which means instance rescheduling is enabled by default:

```yaml
spec:
  template:
    metadata:
      labels:
        fault-scheduling: grace
        fault-retry-times: "10000"
```

The following are common configurations. For the complete definition, see the latest [task YAML configuration description](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/06_api/15_yaml_configuration.md) of MindCluster. Among them, the Deployment and Infer Operator workloads support multiple `fault-scheduling` values:

| Parameter | Value | Description |
| --- | --- | --- |
| `fault-scheduling` | `grace` | Volcano initiates the deletion, and Kubernetes leaves time for the containers of the original Pod to exit. |
| `fault-scheduling` | `force` | Volcano forcibly deletes the original Pod. |
| `fault-scheduling` | `external-force` | Volcano only writes the fault cause into the Pod annotation. External components such as Infer Operator detect the fault and forcibly delete the original Pod. This applies to scenarios where Infer Operator is responsible for instance-level rescheduling. |
| `fault-scheduling` | `external-grace` | Volcano only writes the fault cause into the Pod annotation. External components such as Infer Operator initiate the deletion, and Kubernetes leaves time for the containers of the original Pod to exit. |
| `fault-scheduling` | `external-force-pod-failed` | Volcano only marks the fault, which is handled by external components such as Infer Operator. The original Pod is forcibly deleted only when a service-plane fault occurs, that is, when a process in the Pod exits with a non-zero status. In the case of a hardware fault, the Pod on the faulty node is not deleted. When `fault-scheduling` is set to `external-force-pod-failed`, to achieve rescheduling, you must also configure `pod-rescheduling: "on"`. When fault tolerance is enabled on both the Controller and the engine of the corresponding role, enabling DP scale-down or fast recovery sets the `fault-scheduling` of that role to `external-force-pod-failed`. When DP scale-down is enabled, `pod-rescheduling: on` is also set. |
| `fault-scheduling` | `off`, unconfigured, or other values | The MindCluster checkpoint-based fault handling is not enabled, but the retry mechanism of the K8s workload itself may still take effect. |
| `fault-retry-times` | An integer greater than `0` | The number of times that unconditional retry is allowed for service-plane faults. To use this capability, the process must exit with a non-zero status when a service-plane fault occurs. If it is not configured or is configured as `0`, unconditional retry for service-plane faults is not enabled. The default value in the Motor template is `10000`. |

To confirm the deployment result of the instance rescheduling feature, run the following command:

```bash
kubectl get pod -n <namespace> -L fault-scheduling,fault-retry-times,pod-rescheduling
```

In the default template, the `fault-scheduling` of inference Pods is `grace`, and `fault-retry-times` is `10000`. When `fault-scheduling` is set to `external-force-pod-failed`, to achieve rescheduling, you must also configure `pod-rescheduling: "on"`. When fault tolerance is enabled on both the Controller and the engine of the corresponding role, enabling DP scale-down or fast recovery sets the `fault-scheduling` of that role to `external-force-pod-failed`. When DP scale-down is enabled, `pod-rescheduling: on` is also set. Non-inference Pods such as Controller and Coordinator do not need these labels.

When an engine fault cannot be recovered continuously, `fault_tolerance_config.container_restart_managed` determines whether NodeManager exits; after NodeManager exits, the external scheduler takes over recovery. Its default value is `null`, which is automatically resolved to enabled within a K8s Pod and usually does not need to be explicitly configured. If it is configured as `false`, Motor retains the NodeManager process, and the instance rescheduling fallback will not be triggered through this abnormal path.

### Verifying the Feature

> [!WARNING] ⚠️ WARNING
> Fault injection interrupts requests on the target instance. Perform it only in a test environment, and confirm that the service can infer normally and that the cluster has sufficient spare resources.

1. Replace `<namespace>` with the service namespace and run the following command to view the name, IP, and node of the target Pod.

   ```bash
   kubectl get pod -n <namespace> -o wide
   ```

2. Record the names and UIDs of all inference Pods of the target instance. When the default InferServiceSet template is used, you can identify Pods under the same StatefulSet through the `OWNER` column of the following command.

   ```bash
   kubectl get pods -n <namespace> -o custom-columns='POD:.metadata.name,OWNER:.metadata.ownerReferences[0].name,UID:.metadata.uid'
   ```

3. Run the following command in another terminal to observe the subsequent process of the old Pod exiting and the new Pod being created.

   ```bash
   kubectl get pods -n <namespace> -w
   ```

4. Replace `<pod-name>` with the name of an inference Pod in the target instance, and delete that Pod.

   ```bash
   kubectl -n <namespace> delete pod <pod-name> --wait=false
   ```

   To verify a node or NPU fault, follow the cluster's fault management process, and confirm that the faulty resource has been marked as unschedulable to prevent the new instance from using the same faulty resource again.

5. Replace `<controller-pod-name>` with the name of the Controller Pod and view the log. When a complete instance rescheduling occurs, you should see the old instance being isolated or removed, followed by new NodeManager registration, and the Controller completing instance assembly and updating the new instance status to `ACTIVE`.

   ```bash
   kubectl logs -n <namespace> <controller-pod-name> -f
   ```

6. Run the command in step 2 again and compare the UIDs. A changed UID indicates that the corresponding Pod has been rebuilt. For complete instance rescheduling of a multi-Pod instance, confirm that all old Pods of the target instance have been replaced and that the Controller log shows the new instance has entered `ACTIVE`. After all new Pods are ready, send inference requests to verify that the service has recovered.

## FAQ

### No New Pod Created After a Fault

**Problem Description**

The faulty instance has exited, but no new Pod has been created for a long time.

**Cause Analysis**

The following causes may exist:

- The inference Pod is not configured with `fault-scheduling` or `fault-retry-times`, or the label values are not supported by the current MindCluster version.
- `fault-scheduling` is `external-force-pod-failed`, but `pod-rescheduling: "on"` is not configured. This policy only marks service-plane faults and does not perform rescheduling.
- Infer Operator, Volcano, ClusterD, or Ascend Device Plugin is abnormal.
- The rescheduling count of the workload has been exhausted.
- The Docker only deployment mode is used, and there is no cluster scheduler that can perform instance rescheduling.

**Resolution Steps**

1. Check the `fault-scheduling`, `fault-retry-times`, and `pod-rescheduling` labels on the inference Pod. When `fault-scheduling` is `external-force-pod-failed`, confirm that `pod-rescheduling` is `"on"`.
2. Check the Pod status and logs of Infer Operator, Volcano, ClusterD, and Ascend Device Plugin.
3. View the inference workload and Pod events to confirm whether there is information about exhausted retry count or scheduling failure.
4. Confirm that the K8s deployment mode is used.

### New Pod Stays in Pending State

**Problem Description**

MindCluster has created a new Pod, but the Pod remains in the `Pending` state for a long time.

**Cause Analysis**

There are no healthy resources in the cluster that simultaneously satisfy the requirements for NPU quantity, hardware model, node label, affinity, network topology, and fault isolation. In PR/DT heterogeneous scenarios, the corresponding role also requires a matching node type.

**Resolution Steps**

1. Run the following command to view the Pod scheduling events.

   ```bash
   kubectl describe pod -n <namespace> <pod-name>
   ```

2. Check the NPU remaining capacity, taints and tolerations, `nodeSelector`, Pod anti-affinity, and fault isolation status of the target nodes.
3. Release or expand node resources that meet the constraints for the corresponding role. When Decode resources are insufficient and the usage conditions are met, see [ScaleP2D fault recovery](./scale_p2d.md).

### The Instance Is Not Fully Rescheduled After a Pod Is Deleted

**Problem Description**

After directly deleting one Pod of a multi-Pod Prefill or Decode instance, only a single Pod is rebuilt, or the instance remains unable to become ready.

**Cause Analysis**

If the Pod template of the target role in the `infer_service_template.yaml` used for deployment lacks `fault-scheduling` or `fault-retry-times`, or the label values are not correctly configured, complete instance rescheduling may not be triggered. When `fault-scheduling` is `external-force-pod-failed`, rescheduling also does not occur if `pod-rescheduling: "on"` is not configured.

**Resolution Steps**

1. Check the [infer_service_template.yaml](../../../../../examples/deployer/yaml_template/infer_service_template.yaml) used for deployment. Configure the following labels under `spec.template.metadata.labels` of the target `prefill` or `decode` role.

   ```yaml
   spec:
     template:
       metadata:
         labels:
           fault-scheduling: grace
           fault-retry-times: "10000"
   ```

2. If the template was modified, redeploy the inference service. After the Pods are ready, query the actual labels of the target Pod. The default policy should show `grace` and `10000`; when DP scale-down or fast recovery is enabled, check the labels against the corresponding policy above.

   ```bash
   kubectl -n <namespace> get pod <pod-name> -L fault-scheduling,fault-retry-times,pod-rescheduling
   ```

3. In a test environment, record the UIDs of all Pods of the target instance according to step 2 of [Verifying the Feature](#verifying-the-feature), then delete the Pod, check the Controller log and Pod UIDs as described in the steps, and confirm whether the instance has been completely rebuilt.

### The New Instance Is Running but the Inference Service Is Still Unavailable

**Problem Description**

All new Pods are `Running`, but the inference interface still returns that the service is unavailable.

**Cause Analysis**

`Running` only indicates that the container has started, not that the inference engine and the complete instance are ready. The new instance may still be loading the model, waiting for other Pods to register, or stuck in the `INITIAL` status due to issues with the number of endpoints, the Rank Table, or network connectivity.

**Resolution Steps**

1. Check the logs of all NodeManagers and inference engines of the new instance to confirm that the model is loaded successfully.
2. Check the Controller logs to confirm that the instance has changed from `INITIAL` to `ACTIVE`.
3. For a multi-Pod instance, confirm that all Pods are registered and that the number of endpoints is consistent with the parallel configuration.
4. Check the network connectivity from the Controller to the Coordinator, from the Controller to the NodeManager, and within the instance.
