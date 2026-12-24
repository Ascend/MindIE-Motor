# Automatic Elastic Scaling Feature

## Feature Introduction

The automatic elastic scaling feature supports automatically adjusting the number of Prefill, Decode, Encode, or union instances based on the real-time load of inference instances. When the request volume rises, it automatically scales out; when the load falls back, it automatically scales in, improving resource utilization while ensuring service SLA. MindIE Motor supports two automatic scaling backends, Infer Operator and RoleBasedGroup (RBG). The two share the same metrics pipeline but differ in resource objects and configuration entries.

### Working Principle

HPA (Horizontal Pod Autoscaler) obtains the engine-level load metrics aggregated by MindIE Motor (such as the number of queued requests, TPS, KV Cache utilization, and so on) through External Metrics Adaptor or Prometheus + Prometheus Adapter, and adjusts the number of instance replicas according to the scaling thresholds configured by the user:

- Infer Operator backend: HPA → role workload managed by Infer Operator → Engine Pods.
- RBG backend: HPA → RoleBasedGroupScalingAdapter → RoleBasedGroup Role → RoleInstance / Engine Pods.

```text
┌────────────────────────────────────────────────────────────────────────┐
│                             K8s Cluster                                │
│                                                                        │
│  Engine Pods (Prefill / Decode / Encode / union)                       │
│        │ /metrics                                                      │
│        ▼                                                               │
│  MindIE Motor Coordinator                                              │
│        │                                                               │
│        ▼                                                               │
│  External Metrics Adaptor or Prometheus + Prometheus Adapter           │
│        │ External Metrics API                                          │
│        ▼                                                               │
│       HPA                                                              │
│        │                                                               │
│        ├── infer_service_set ──> Infer Operator ──> Engine Pods        │
│        │                                                               │
│        └── rbg ──> RoleBasedGroupScalingAdapter                        │
│                         │                                              │
│                         ▼                                              │
│                  RoleBasedGroup Role                                   │
│                         │                                              │
│                         ▼                                              │
│                  RoleInstance / Engine Pods                            │
└────────────────────────────────────────────────────────────────────────┘
```

1. MindIE Motor Coordinator collects Prometheus metrics from all Engine Pods, aggregates them by semantics, and exposes them through the /metrics endpoint.
2. The metric integration component converts Coordinator metrics into the Kubernetes External Metrics API: External Metrics Adaptor connects to the Coordinator directly; alternatively, the metrics are scraped by Prometheus and then registered as External metrics by Prometheus Adapter.
3. The HPA obtains load data from the External Metrics API and compares it with the target thresholds configured by the user.
4. When the metrics continuously exceed the thresholds, the HPA increases the number of replicas through Infer Operator or RBG ScalingAdapter; when they fall below the thresholds, it decreases the number of replicas.

### Constraints and Limitations

| Constraint Dimension | Requirement |
|----------|------|
| Hardware | <ul><li>Atlas 800I A2</li><li>Atlas 800I A3 super-node server</li></ul> |
| Deployment Scenario | The `infer_service_set` and `rbg` deployment modes are supported.<ul><li>Infer Operator: configure `scalingPolicy` in the role template, or use the top-level `scaling_policy` in `user_config.json`;</li><li>RBG: use the top-level `scaling_policy` in `user_config.json`; the deployer generates the HPA and CoordinatedPolicy, and enables the ScalingAdapter of the corresponding Role;</li><li>PD disaggregation: configure `prefill` and `decode` roles separately; in an RBG topology with an Encode role, `encode` can also be configured;</li><li>PD aggregation: configure the `union` role, and `metric` must be explicitly specified; `encode` also has no default metric, so `metric` must be explicitly specified when enabled;</li><li>`multi_deployment` and `single_container` do not support the automatic scaling described in this document.</li></ul>Controller and Coordinator are not within the scaling scope. |
| Feature mutual exclusion | Manual scaling and automatic scaling are mutually exclusive and cannot be used together. |
| Software Dependencies | The Infer Operator backend requires Infer Operator ≥ 26.1.0 with support for role-level `scalingPolicy`; the RBG backend requires the `workloads.x-k8s.io/v1alpha2` CRDs and their controller to be installed in the cluster. For specific prerequisites, see the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md). For metric integration, both backends can use either External Metrics Adaptor or Prometheus + Prometheus Adapter. |
| Other Limitations | <ul><li>Scale-in has a stable window (5 minutes by default) to avoid frequent scaling caused by short-term load fluctuations;</li><li>New instances added by scale-out have no KV Cache, and the Prefix Cache feature rebuilds the cache gradually, so the inference performance of new instances may degrade slightly and recover after a period of time;</li><li>It is recommended to set `minReplicas` to at least 1 to avoid scaling down to 0, which would make the service completely unavailable;</li><li>Counter-type metrics (such as the total number of tokens) are not reset by /metrics requests; it is recommended to prioritize Gauge-type metrics or the TPS metric calculated by MindIE Motor as the basis for scaling;</li><li>If the /metrics endpoint without the `type` parameter (default `full`) is used, the HPA obtains a globally aggregated value; when scaling independently by Prefill/Decode roles, External Metrics Adaptor needs to request the `type=role` view separately, and the Prometheus path needs to aggregate by role during scraping or in PromQL.</li></ul> |

## Feature Usage

### General Environment Preparation

- The Infer Operator backend has completed the Infer Operator installation; for installation steps, see the [Infer Operator Installation Guide](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/en/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/07_infer_operator.md). The RBG backend has installed the RBG CRDs and controller according to the [RBG Deployment Guide](../../../../../examples/deployer/lib/rbg/README.md) and meets the relevant restrictions.
- An `infer_service_set` or `rbg` PD-disaggregated or PD-aggregated deployment configuration has been prepared, and idle NPU resources needed to adjust instances are available. When scaling is enabled for an existing service, keep the original namespace, model, mounts, and port configuration.
- A metric integration component has been deployed (choose one of the two; both are used to convert MindIE Motor metrics into Kubernetes External Metrics): [External Metrics Adaptor](https://gitcode.com/Ascend/mindcluster-deploy/tree/master/infer-operator-metrics-adaptor) (mindcluster-deploy provides a directly deployable example), or Prometheus + Prometheus Adapter.

### General Metrics Preparation

1. Configure MindIE Motor to expose Metrics.

   The observation port of the MindIE Motor Coordinator exposes metrics through `/metrics` by default. The following uses the default port 1027; when accessing from outside the cluster, replace it with an actually reachable Service/NodePort address, and use HTTPS and certificates when TLS is enabled.

   The Coordinator `/metrics` endpoint provides multiple aggregation views, switched by the `type` parameter:

   | type Value | Description | Applicable Scenarios |
   |---------|------|---------|
   | full (default) | Global aggregation, where metrics of all instances are aggregated into a single value | Prometheus scraping, HPA global scaling |
   | instance | Instance-level metrics, with `instance_id` and `role` labels injected | Single-instance troubleshooting |
   | role | Aggregated by role (Prefill / Decode) | Independent scaling by role |

   ```bash
   # View globally aggregated metrics (default)
   curl http://{coordinator-ip}:1027/metrics

   # View metrics separately by role
   curl "http://{coordinator-ip}:1027/metrics?type=role&role=prefill"
   curl "http://{coordinator-ip}:1027/metrics?type=role&role=decode"
   ```

2. Deploy metric integration (choose one of the two).

   Both paths ultimately provide the Kubernetes External Metrics API to the HPA. After deployment, verify that the metric is available according to [Step 3](#step-2-3), and then set `scalingPolicy` according to [Infer Operator configuration Step 1](#step-3).

   <a id="step-2-1"></a>

   - **External Metrics Adaptor**

      Link: `Coordinator → External Metrics Adaptor → External Metrics API`

      The External Metrics Adaptor periodically pulls Prometheus-format metrics from the Coordinator and registers them as External metrics. You can deploy the [External Metrics Adaptor](https://gitcode.com/Ascend/mindcluster-deploy/tree/master/infer-operator-metrics-adaptor) directly, or implement it yourself as needed.

      Configuration points:

      - Correctly configure the Coordinator metrics endpoint address and scrape interval.
      - When scaling Prefill/Decode roles independently, the Adaptor should request `/metrics?type=role&role=prefill` and `/metrics?type=role&role=decode` respectively (the HPA generated by Infer Operator carries role labels).

   <a id="step-2-2"></a>

   - **Prometheus + Prometheus Adapter**

      Link: `Coordinator → Prometheus → Prometheus Adapter → External Metrics API`

      1. Prometheus collects metrics from the Coordinator's `/metrics` endpoint.
      2. Prometheus Adapter queries Prometheus based on the `metricsQuery` in `externalRules` and registers the results with `external.metrics.k8s.io`.
      3. The HPA consumes the metric through `type: External` and `external.metric.name`.

      `metricsQuery` is the configuration location for combining multiple metrics or performing time-window aggregation; the Motor deployer only passes through the HPA `scalingPolicy` and does not participate in PromQL calculation. The metric name exposed by the Adapter must be consistent with the `external.metric.name` in [Infer Operator configuration Step 1](#step-3); if the HPA configures the `kubernetes_namespace` or `infer_huawei_com_inferservice_name` selector, the Prometheus time series and Adapter rules must retain the corresponding labels.

3. <a id="step-2-3"></a>Use the following methods to verify whether the metric is available.

   1. Query the External Metrics API with the metric name that the HPA will actually use. For how to select the metric name, see [Which External Metric Name Should Be Filled In](#which-external-metric-name-should-be-filled-in).
   2. Check the query result against the value on the Coordinator `/metrics` endpoint; proceed to [Infer Operator configuration Step 1](#step-3) only after the returned value is non-empty and reasonable.
   3. External Metrics Adaptor path: the query must carry `labelSelector` (the InferService name and role labels); without the selector, the Adaptor cannot determine the InferService:

      ```bash
      kubectl get --raw "/apis/external.metrics.k8s.io/v1beta1/namespaces/{namespace}/{metric-name}?labelSelector=infer.huawei.com%2Finferservice-name%3D{is-name}%2Cinfer.huawei.com%2Frole-name%3D{prefill|decode}"
      ```

   4. Prometheus Adapter path: query by the metric name registered by the Adapter and the HPA selector, for example:

      ```bash
      kubectl get --raw "/apis/external.metrics.k8s.io/v1beta1/namespaces/{namespace}/{metric-name}"
      ```

### Infer Operator Automatic Scaling

1. <a id="step-3"></a>Configure the elastic scaling policy.

   The following example is based on the External Metrics Adaptor path: Prefill scales by the number of queued requests, and Decode scales by the token generation rate.

   In examples/deployer/yaml_template/infer_service_template.yaml, add the `scalingPolicy` field to the role configuration block (`prefill`/`decode` for PD disaggregation, `union` for PD aggregation).

   When the deployer generates the YAML, it updates `kubernetes_namespace` to `motor_deploy_config.job_id` and `infer_huawei_com_inferservice_name` to `<InferServiceSet name>-0`.

   ```yaml
   roles:
     # ========== Prefill role ==========
     - name: prefill
       replicas: 4
       workload:
         apiVersion: apps/v1
         kind: StatefulSet
       scalingPolicy:            # Newly added: elastic scaling policy
         type: HPA
         spec:
           minReplicas: 1
           maxReplicas: 4
           metrics:
           - type: External
             external:
               metric:
                 # External metric name: enter the name from which the metric integration component can obtain a value (in this example, the Adaptor directly uses the original name)
                 name: "vllm:num_requests_waiting"
               target:
                 type: AverageValue
                 averageValue: "5"
       metadata:
         labels:
           infer.huawei.com/gang-schedule: 'true'
       spec:
         # ... Other configurations remain unchanged ...

     # ========== Decode role ==========
     - name: decode
       replicas: 4
       workload:
         apiVersion: apps/v1
         kind: StatefulSet
       scalingPolicy:            # Newly added: elastic scaling policy
         type: HPA
         spec:
           minReplicas: 1
           maxReplicas: 4
           metrics:
           - type: External
             external:
               metric:
                 # External metric name: enter the name from which the metric integration component can obtain a value (in this example, the Adaptor directly uses the original name)
                 name: "motor:generation_tokens_per_second"
               target:
                 type: AverageValue
                 averageValue: "10"
       metadata:
         labels:
           infer.huawei.com/gang-schedule: 'true'
       spec:
         # ... Other configurations remain unchanged ...
   ```

   >[!NOTE] Note
   >On the Prometheus Adapter path, add `selector.matchLabels` under `external.metric` (see [Prometheus + Prometheus Adapter](#step-2-2)), as shown in the following example:
   >
   >```yaml
   >metrics:
   >- type: External
   >  external:
   >    metric:
   >      name: motor_prefill_utilization
   >      selector:
   >        matchLabels:
   >          infer_huawei_com_inferservice_name: vllm-0
   >          kubernetes_namespace: mindie-motor
   >    target:
   >      type: Value
   >      value: "0.8"
   >```

   The scalingPolicy parameters are described as follows:

   | Parameter | Description | Value |
   |------|------|------|
   | scalingPolicy.type | Elastic scaling policy type | Currently only HPA is supported |
   | scalingPolicy.spec.minReplicas | Scale-in lower limit; the number of instances will not fall below this value | Positive integer |
   | scalingPolicy.spec.maxReplicas | Scale-out upper limit; the number of instances will not exceed this value | Positive integer, and ≥ `minReplicas` |
   | scalingPolicy.spec.metrics[].type | Metric type | External (provided by External Metrics Adaptor or Prometheus Adapter) |
   | scalingPolicy.spec.metrics[].external.metric.name | External metric name | Must be consistent with the metric name exposed by the selected metric integration component; see [Step 3](#step-2-3) for the verification method |
   | scalingPolicy.spec.metrics[].external.metric.selector | Metric selector | Required only in the Prometheus Adapter scenario; not required in the External Metrics Adaptor scenario |
   | scalingPolicy.spec.metrics[].external.metric.selector.matchLabels.kubernetes_namespace | Namespace to which the metric belongs | Configured only in the Prometheus Adapter scenario; when the template contains this label, the deployer updates it to `motor_deploy_config.job_id` in the generated YAML |
   | scalingPolicy.spec.metrics[].external.metric.selector.matchLabels.infer_huawei_com_inferservice_name | InferService to which the metric belongs | Configured only in the Prometheus Adapter scenario; when the template contains this label, the deployer automatically updates it to `<InferServiceSet name>-0` |
   | scalingPolicy.spec.metrics[].external.target.type | Target value type | Value / AverageValue. Total number of requests and total TPS are used with AverageValue; already-averaged KV utilization and capacity utilization are used with Value to avoid being divided again by the number of replicas |
   | scalingPolicy.spec.metrics[].external.target.value / averageValue | Target threshold | Value uses `value`, AverageValue uses `averageValue`; set according to the final output dimension of the metric integration component |

   The HPA is managed by the Infer Operator: directly modifying the HPA with `kubectl patch` will be rolled back by the Operator. It must be modified through the template `scalingPolicy` or the `scaling_policy` in `user_config.json`.

   - Typical configuration example of an elastic scaling policy:

      ```yaml
      roles:
        # ========== Prefill role ==========
        - name: prefill
          replicas: 4
          workload:
            apiVersion: apps/v1
            kind: StatefulSet
          scalingPolicy:            # Newly added: elastic scaling policy
            type: HPA
            spec:
              minReplicas: 1
              maxReplicas: 4
              metrics:
              - type: External
                external:
                  metric:
                    name: motor_prefill_utilization
                    selector:
                      matchLabels:
                        infer_huawei_com_inferservice_name: vllm-0
                        kubernetes_namespace: mindie-motor
                  target:
                    type: Value
                    value: "0.8"
          metadata:
            labels:
              infer.huawei.com/gang-schedule: 'true'
          spec:
            # ... Other configurations remain unchanged ...

        # ========== Decode role ==========
        - name: decode
          replicas: 4
          workload:
            apiVersion: apps/v1
            kind: StatefulSet
          scalingPolicy:            # Newly added: elastic scaling policy
            type: HPA
            spec:
              minReplicas: 1
              maxReplicas: 4
              metrics:
              - type: External
                external:
                  metric:
                    name: motor_decode_utilization
                    selector:
                      matchLabels:
                        infer_huawei_com_inferservice_name: vllm-0
                        kubernetes_namespace: mindie-motor
                  target:
                    type: Value
                    value: "0.8"
          metadata:
            labels:
              infer.huawei.com/gang-schedule: 'true'
          spec:
            # ... Other configurations remain unchanged ...
      ```

2. Generate and apply the scaling configuration.

   <a id="step-4"></a>

   The following YAML preview and deployment commands both perform the [Deployment Security Precheck](../../deployment/k8s/README.md#deployment-security-precheck). To continue using the existing configuration in an isolated test environment only, append `--skip-check` to the end of the original command.

   Modifying the local template does not update the deployed resources. First generate the YAML using the same configuration as the original deployment, and check the namespace, roles, replica limits, metric names, and selector in the output:

   ```bash
   cd examples/deployer
   python deploy.py --config_dir ../../model_configs/vllm --dry-run
   ```

   The generated file is located at `output_yamls/infer_service.yaml`. After confirming that it is correct, apply the configuration through the deployment entry during the planned change window:

   ```bash
   python deploy.py --config_dir ../../model_configs/vllm
   ```

   The second command above changes cluster resources. `--update_instance_num` is used only to manually adjust the number of instances and does not re-read the template; it cannot replace the generation step for the newly added policy. After the HPA is enabled, the number of role replicas is managed by the HPA. Avoid having another automation program continuously write the replicas of the same role at the same time.

### RBG Automatic Scaling

The RBG backend does not use the `scalingPolicy` in the InferServiceSet template. Configure `scaling_policy` at the top level of `user_config.json`; the deployer generates an HPA for each enabled role and sets the HPA target to that role's `RoleBasedGroupScalingAdapter`.

PD disaggregation example:

```json
{
  "motor_deploy_config": {
    "deploy_mode": "rbg",
    "job_id": "mindie-motor",
    "p_instances_num": 1,
    "d_instances_num": 1,
    "rbg_config": {
      "name": "vllm",
      "logical_service_name": "vllm"
    }
  },
  "scaling_policy": {
    "prefill": {
      "min_replicas": 1,
      "max_replicas": 4,
      "target": 0.8
    },
    "decode": {
      "min_replicas": 1,
      "max_replicas": 4,
      "target": 0.8,
      "behavior": {
        "scaleDown": {
          "stabilizationWindowSeconds": 300
        }
      }
    }
  }
}
```

Parameter description:

| Parameter | Description |
|------|------|
| `min_replicas` / `max_replicas` | HPA replica lower and upper limits; must satisfy `min_replicas <= max_replicas`. |
| `metric` | External metric name. When not configured, Prefill and Decode use `motor_prefill_utilization` and `motor_decode_utilization` respectively; the `union` role must be explicitly configured. |
| `target` | Target threshold; the `Value` type is used by default. |
| `target_type` | Optional; supports `Value` or `AverageValue`. |
| `behavior` | Optional; written as-is to the HPA `spec.behavior`, used to configure the stable window and scaling policy. |

RBG also supports configuring `scaling_policy` for the `encode` role, but you must first enable the Encode Role in the deployment configuration and explicitly fill in `metric`. HPA cannot be used for a Role whose current replica count is 0; it should first be manually scaled out to at least 1 replica. The minimum number of replicas for HPA must be at least 1.

The generated HPA automatically carries the `kubernetes_namespace` and `infer_huawei_com_inferservice_name` selectors. The following YAML preview and deployment commands both perform the [Deployment Security Precheck](../../deployment/k8s/README.md#deployment-security-precheck). Before deployment, run `--dry-run` and check the output:

```bash
cd examples/deployer
python deploy.py --config_dir ../../model_configs/vllm --dry-run
python deploy.py --config_dir ../../model_configs/vllm
```

On the first RBG deployment, even if `scaling_policy` is not configured, a CoordinatedPolicy with the same name is generated for coordination between roles, but no HPA is generated. When updating an existing service, omitting `scaling_policy` means keeping the compatible existing policy; explicitly setting it to an empty object `"scaling_policy": {}` means disabling and deleting the Motor-managed role HPAs. After configuring an automatic policy, do not perform `--update_instance_num` manual scaling on the same role.

Check the RBG scaling resources:

```bash
kubectl get rolebasedgroup,coordinatedpolicy,rolebasedgroupscalingadapter,hpa -n {namespace}
kubectl describe hpa {rbg-name}-prefill-hpa -n {namespace}
kubectl get rolebasedgroup {rbg-name} -n {namespace} -o jsonpath='{range .spec.roles[*]}{.name} replicas={.replicas}{"\n"}{end}'
kubectl get roleinstance -n {namespace} -l rbg.workloads.x-k8s.io/group-name={rbg-name}
```

The `REFERENCE` of the HPA should point to `RoleBasedGroupScalingAdapter/{rbg-name}-{role}`. After a load is triggered, observe whether the `replicas` of the corresponding Role, the RoleInstance, and the number of Pods change within the upper and lower limits.

### Verifying Infer Operator Automatic Scaling

1. Check the HPA status.

   ```bash
   kubectl get hpa -n {namespace}
   ```

   The following is an example of the output format. The resource names and values are subject to the actual results of this cluster:

   ```output
   NAME                     REFERENCE                    TARGETS          MINPODS   MAXPODS   REPLICAS   AGE
   vllm-0-prefill-scaler    InstanceSet/vllm-0-prefill   116m/800m        1         4         1          34m
   vllm-0-decode-scaler     InstanceSet/vllm-0-decode    897m/800m        1         4         2          34m
   ```

   - The REFERENCE column points to the role workload generated by Infer Operator. The `workload` notation of a role in the template may not have the same name as the actual resource type; refer to the actual output of this cluster.
   - The TARGETS column shows the current value/target value, presented in K8s milli-units (`800m` means 0.8). The actual scaling is also subject to tolerance, the stable window, replica limits, and resource supply constraints. When `<unknown>` appears, first troubleshoot the metric pipeline and the Infer Operator version.
   - The REPLICAS column shows the current actual number of replicas.

2. Simulate load to trigger scale-out.

   Send a large number of concurrent inference requests and observe whether the HPA scales out automatically:

   ```bash
   # Send requests concurrently.
   for i in {1..100}; do
     curl -X POST "http://{service-ip}:31015/v1/chat/completions" \
       -H "Content-Type: application/json" \
       -d '{"model": "your-model", "max_tokens": 100, "messages": [{"role": "user", "content": "Hello"}]}' &
   done
   ```

   A single short request burst may be shorter than the collection/HPA synchronization cycle. During verification, maintain a sufficiently long load and confirm that the actual metric exceeds the target. Then check the HPA status and the newly added engine Pods (the continuous watch and Pod query can be run in two terminals separately):

   ```bash
   kubectl get hpa -n {namespace} --watch
   kubectl get pod -n {namespace} | grep -E "prefill|decode"
   ```

3. Verify scale-in.

   After the load stops, observe the metrics and the number of replicas fall back. The default scale-in stable window is 5 minutes; if the policy overrides the window, the actual configuration prevails. The replicas can gradually return to `minReplicas` only when the recommendations of all valid metrics allow scale-in; when some metrics fail to be retrieved or metrics such as KV remain high, returning to the lower limit is not guaranteed:

   ```bash
   kubectl get hpa -n {namespace} --watch
   ```

## Tuning Recommendations

The MindIE Motor /metrics endpoint provides a rich set of engine-level metrics. The following table lists the key metrics recommended for automatic scaling:

### Recommended Scaling Metrics for Prefill

| Metric Name | Type | Description | Recommended Threshold |
|--------|------|------|-------------|
| vllm:num_requests_waiting | Gauge | Number of requests waiting to be scheduled | A single target value determines both directions; scale-out and scale-in thresholds are not set separately. For example, set target=5 as the Pod average: scale out when above the target and scale in when below the target; deviations within the HPA default 10% tolerance do not trigger actions |
| vllm:num_requests_running | Gauge | Number of currently running requests | Depends on the NPU specification and model |
| vllm:kv_cache_usage_perc | Gauge | KV Cache utilization (0-1) | For example, target=0.8: scale out when above the target and scale in when below the target |
| motor:prompt_tokens_per_second | Gauge | Prompt token processing rate (calculated by Motor) | Set according to the SLA target |
| vllm:time_to_first_token_seconds | Histogram | Time to first token latency (TTFT) | Set according to the SLA target (for example, p95 < 500ms) |

### Recommended Scaling Metrics for Decode

| Metric Name | Type | Description | Recommended Threshold |
|--------|------|------|-------------|
| vllm:num_requests_waiting | Gauge | Number of requests waiting to be scheduled | Same as Prefill: a single target value determines both directions; example target=5 averaged per Pod |
| vllm:num_requests_running | Gauge | Number of currently running requests | Depends on the NPU specification and model |
| motor:generation_tokens_per_second | Gauge | Token generation rate (calculated by Motor) | Set according to the SLA target |
| vllm:e2e_request_latency_seconds | Histogram | End-to-end request latency | Set according to the SLA target (for example, p95 < 2s) |
| vllm:time_per_output_token_seconds | Histogram | Time per output token (TPOT) | Set according to the SLA target (for example, p95 < 50ms) |

> [!NOTE] Note
>
>- `motor:prompt_tokens_per_second` and `motor:generation_tokens_per_second` are service-level metrics calculated by the MindIE Motor Coordinator. They are derived by computing the delta rate from the raw vLLM counters, which more accurately reflects real-time throughput.
>- Histogram-type metrics (such as `vllm:e2e_request_latency_seconds`) need to have their quantiles (p50/p95/p99) calculated on the metric integration component side and then be exposed as independent metrics.
>- It is recommended to configure different scaling metrics for Prefill and Decode separately to match their respective computational characteristics (Prefill is compute-intensive, while Decode is memory-access-intensive).
>- The metrics in the table must first be confirmed to have sufficient differentiation under the current model, `max_model_len`, and load: when requests are not queued, `vllm:num_requests_waiting` remains 0 for a long time, and under short sequences `vllm:kv_cache_usage_perc` is also close to 0. Such metrics cannot drive scaling, and [Capacity Planning Utilization](#capacity-planning-utilization-recommended) should be used instead.

### Multi-Metric Combination Strategy

Multiple metrics can be configured in the HPA. The HPA calculates the desired replica count for each metric separately and takes the maximum value: for example, when 2 and 6 replicas are recommended respectively, 6 is adopted, and then constrained by the upper and lower limits. If a metric fails to be retrieved and the other metrics only recommend scale-in, the HPA skips the scale-in; if a valid metric recommends scale-out, scale-out can still be performed. See the [Kubernetes HPA algorithm description](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/).

In the following example, the KV utilization is aggregated into an average value by the Coordinator, and the metric integration component is required to preserve this semantic, so `Value` is used:

```yaml
scalingPolicy:
  type: HPA
  spec:
    minReplicas: 1
    maxReplicas: 4
    metrics:
    - type: External
      external:
        metric:
          name: "vllm:num_requests_waiting"
        target:
          type: AverageValue
          averageValue: "5"
    - type: External
      external:
        metric:
          name: "vllm:kv_cache_usage_perc"
        target:
          type: Value
          value: "0.8"
```

### Capacity Planning Utilization (Recommended)

Motor currently also provides `motor_prefill_utilization` and `motor_decode_utilization`, which represent the demand/supply ratio of each role respectively. The calculation formula is `demand_tps / (number of active instances × per-instance capacity capacity_tps)`, and both the original name containing a colon and the colon-free alias are output simultaneously. They have already been normalized by the current number of instances, so HPA should use `Value`, and the initial target can be set to `0.8`. For the relevant capacity priors, calibration status, and calculation method, see [Monitoring Interfaces](../../api/metrics_interfaces.md). When not calibrated, this utilization is not output (it is likewise not output when the capacity is 0 or there are no active instances), so do not treat "metric missing" as zero load. Conversely, **a non-zero metric does not mean there is currently load**: the demand side is an EMA, which does not decay to 0 when idle (in practice, when idle, this value can remain at the same non-zero value for a long time), and when the capacity estimate is small in the early stage of calibration, the utilization is inflated, which may trigger a scale-out even when there is no load, after which the capacity is raised and then scaled back in according to the stable window. You can first use `motor:capacity_calibrated{role="prefill"}` and `motor:capacity_calibrated{role="decode"}` to confirm whether the corresponding role has been calibrated (1 means calibrated). This metric is output only in the default `full` view; it is not present in the `type=role` view requested by role, and it appears in pairs by the role label, so it is also missing when a role has never appeared.

In addition to modifying the YAML template, for the Infer Operator backend you can also add the following configuration at the top level of `user_config.json`, and the deployer will generate the policy. For the same role, this configuration overrides the scalingPolicy in the template, so choose one method to maintain it. The RBG backend uses only this top-level configuration; for the specific differences, see [RBG Automatic Scaling](#rbg-automatic-scaling).

```json
{
  "scaling_policy": {
    "prefill": {"min_replicas": 1, "max_replicas": 4, "target": 0.8},
    "decode": {"min_replicas": 1, "max_replicas": 4, "target": 0.8}
  }
}
```

The default metrics are the P/D utilization described above, and the default type is `Value`. The generator sets both the `kubernetes_namespace` and `infer_huawei_com_inferservice_name` selectors at the same time. The Adaptor/Prometheus time series and query rules must provide the corresponding labels, and the values must match the generation results; otherwise, even if the metric is registered successfully, HPA may not be able to query the value. When only the template is modified, the generator only backfills these two labels already configured in the template and does not automatically fill in missing labels.

## FAQs

### Template Modified but No HPA

**Problem Description**

`infer_service_template.yaml` or `user_config.json` has been modified and deploy has been executed, but no HPA resource appears in the cluster.

**Cause Analysis**

1. The deployment mode is `multi_deployment` or `single_container`, which does not support HPA; alternatively, the RBG backend has an explicitly configured empty `scaling_policy`.
2. Only the local template was modified, and [Infer Operator configuration Step 2](#step-4) was not executed to generate and apply the YAML.
3. The Infer Operator version is too old, or `scalingPolicy` was not created correctly.
4. The HPA was directly patched with `kubectl patch` and then rolled back by the Operator.

**Resolution Steps**

1. Confirm that the service runs in `infer_service_set` or `rbg` mode; for unsupported modes, see [Manual Scaling](manual_scaling.md).
2. For the Infer Operator backend, execute [Step 2](#step-4) to generate and apply the configuration, and check whether each role in `output_yamls/infer_service.yaml` contains `scalingPolicy`.
3. For the RBG backend, check whether the top-level `scaling_policy` is empty and whether the `replicas` of the corresponding Role is greater than 0, and check whether the generated HPA points to `RoleBasedGroupScalingAdapter`.
4. According to the backend, check the Infer Operator events and logs, or the events of the RBG controller, ScalingAdapter, and CoordinatedPolicy.

### Which External Metric Name Should Be Filled In

**Problem Description**

It is uncertain whether `scalingPolicy.spec.metrics[].external.metric.name` should be filled with the original name on the Coordinator `/metrics` endpoint or the external metric name exposed by the Adapter.

**Cause Analysis**

1. The External Metrics Adaptor and Prometheus Adapter may map or rename the original Prometheus names.
2. Motor contract metrics have colon-free aliases (such as `motor_prefill_utilization`), while non-contract metrics usually only have the original series containing colons.
3. The Adaptor example in mindcluster-deploy performs literal name lookup without colon-to-underscore mapping; filling in an incorrect name may silently return 0.

**Resolution Steps**

1. After deployment, query the External Metrics API according to [Step 2.3](#step-2-3), and fill in `external.metric.name` based on the actual returned value.
2. For the set of contract metrics, see [Monitoring Interfaces](../../api/metrics_interfaces.md); when using the mindcluster-deploy Adaptor example, non-contract metrics must be filled with the original name containing colons (such as `vllm:num_requests_waiting`).
3. When scaling by role, the External Metrics Adaptor uses the `type=role` view; the Prometheus path must be aggregated by role during scraping or in PromQL, and the HPA side must use a selector to constrain this service.

### TARGETS Shows unknown, or FailedGetExternalMetric Is Reported

**Problem Description**

The TARGETS column of the HPA shows `<unknown>`, or `FailedGetExternalMetric` appears in events.

**Cause Analysis**

1. The External Metrics API is unavailable, or the APIService is not registered.
2. The External Metrics Adaptor path lacks `labelSelector`, causing the query to fail directly.
3. The scraping, `externalRules`, and HPA `selector.matchLabels` on the Prometheus Adapter path are inconsistent.
4. The external metric name does not match the integration component mapping rule (the mindcluster-deploy Adaptor silently returns 0 for an incorrect name).
5. Capacity metrics have not yet been calibrated.

**Resolution Steps**

1. Confirm that the metric API is available, and query the specific value by the metric name and selector used by the HPA:

   ```bash
   kubectl get apiservice v1beta1.external.metrics.k8s.io
   kubectl describe hpa "<hpa-name>" -n "<namespace>"
   kubectl get --raw "/apis/external.metrics.k8s.io/v1beta1/namespaces/<namespace>/<metric-name>?labelSelector=infer.huawei.com%2Finferservice-name%3D<is-name>%2Cinfer.huawei.com%2Frole-name%3D<role>"
   ```

2. Confirm that the returned items are non-empty, the timestamps are continuously updated, and the labels match the HPA selector.
3. When the value is always 0, verify the metric name mapping, service labels, role filtering, and collection endpoint; for capacity metrics, check the calibration status.

### Load Present but No Scale-Out

**Problem Description**

The service load has increased, but the HPA has not increased the number of replicas.

**Cause Analysis**

1. The current metric has not exceeded the target value and the HPA default 10% tolerance.
2. The load duration is shorter than the metric collection and HPA synchronization cycle.
3. The HPA has already reached `maxReplicas`.
4. The HPA has increased the target replicas, but the newly added Pods are Pending due to insufficient NPU resources or other reasons.

**Resolution Steps**

1. Maintain a sufficiently long load and confirm that the actual metric exceeds the target; check the External Metrics values against [Step 3](#step-2-3).
2. Check the HPA TARGETS and REPLICAS columns to distinguish between "no decision made" and "decision made but Pod Pending".
3. When Pending, check NPU resources, node selection, and scheduling events.

### No Scale-In to the Lower Limit After Stopping Requests

**Problem Description**

After requests stop being sent, the number of instances does not fall back to `minReplicas` for a long time.

**Cause Analysis**

1. The scale-in stable window (5 minutes by default) has not yet ended.
2. In the multi-metric policy, some metrics still recommend maintaining a higher replica count.
3. A metric fails to be obtained, and HPA skips scale-in.
4. Metrics such as KV Cache utilization remain high for a long time due to cache retention, which is not equivalent to "no active requests".

**Resolution Steps**

1. Observe for a sufficiently long time to confirm that the stable window has passed.
2. Check the TARGETS and events of each HPA metric to troubleshoot metric retrieval failures.
3. Select metrics according to the capacity target to be controlled, and avoid equating "no requests" with "all metrics being low".

### Multiple Motor Services Read the Same Metric

**Problem Description**

The HPAs of multiple Motor services read the same or confused metric values, causing their scaling behaviors to interfere with each other.

**Cause Analysis**

1. The query scope of the metric integration component is too broad, mixing in metrics from other services or services of the opposite role.
2. The HPA does not configure or does not correctly match the `kubernetes_namespace` and `infer_huawei_com_inferservice_name` selectors.
3. The global aggregation `/metrics` view is used without isolation by service or role.

**Resolution Steps**

1. Check the query scope of the metric integration component and the HPA selectors.
2. Retain the namespace and InferService labels for each service, and verify the actual label values in the generated YAML.
3. When scaling by role, use the `type=role` view or an equivalent PromQL aggregation to avoid mixing in other services through global aggregation.
