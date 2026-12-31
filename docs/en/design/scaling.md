# Instance Scaling Design Document

MindIE Motor provides two instance scaling approaches, meeting different O&M scenario needs:

- **Automatic elastic scaling**: automatically adjusts the Prefill / Decode instance count based on the inference instances' real-time load, suitable for scenarios with high load fluctuation and a pursuit of resource utilization.
- **Manual scaling**: manually changes the instance count and executes an incremental adjustment, suitable for scenarios needing deterministic change behavior, or clusters without the conditions for automatic elastic scaling.

The two approaches complement each other, corresponding to the "load-adaptive" and "manual decision" scaling semantics. This document introduces the design of both automatic elastic scaling and manual scaling.

## 1. Automatic Elastic Scaling

### 1.1 Feature Overview

The automatic elastic scaling feature supports automatically adjusting the Prefill and Decode instance counts based on the inference instances' real-time load. It scales out when the request volume rises and scales in when the load falls, improving resource utilization while guaranteeing the service SLA.

Core mechanism: the Infer Operator creates HPA (Horizontal Pod Autoscaler) resources for the inference instances; the HPA obtains the engine-level load metrics aggregated by MindIE Motor (such as queued request counts, TPS, KV Cache usage) through an External Metrics Adaptor or Prometheus Adapter, and automatically adjusts the instance replica count per the user-configured scaling thresholds.

Supports the Atlas 800I A2 inference server / Atlas 800I A3 SuperPoD server / Atlas 850 SuperPoD (Air-Cooled) / Atlas 850E SuperPoD (Air-Cooled), with prerequisites of an Infer Operator deployment and either an External Metrics Adaptor or a Prometheus Adapter (for converting Motor metrics to Kubernetes External Metrics).

### 1.2 How It Works

```text
+------------------------------------------------------------------+
|                         K8s Cluster                              |
|                                                                  |
|   +------------+     +-----------+     +-------------------+     |
|   |    HPA     |     |  Infer    |     |    Engine Pods    |     |
|   |(autoscaler)|---->| Operator  |---->| (Prefill / Decode)|     |
|   +------------+     +-----------+     +---------+---------+     |
|         ^                                        |               |
|         |                                        |               |
|         |        +------------------+            |               |
|         |        |   MindIE Motor   |            |               |
|         +--------|   Coordinator    |<-----------+               |
|   (External      | (aggregation/TPS)|   /metrics                 |
|    Metrics API)  +------------------+                            |
|                                                                  |
+------------------------------------------------------------------+
```

1. The MindIE Motor Coordinator collects Prometheus metrics from all engine Pods, aggregates them by semantics, and exposes them through the `/metrics` endpoint.
2. The External Metrics Adaptor periodically pulls metrics from the Coordinator, converting them to the Kubernetes External Metrics API; or the Prometheus Adapter path (Coordinator -> Prometheus -> Prometheus Adapter -> External Metrics API), with both paths supported in parallel.
3. The HPA obtains the load data from the External Metrics API and compares it with the user-configured target thresholds.
4. When metrics continuously exceed the thresholds, the HPA notifies the Infer Operator to add replicas; below the thresholds, to remove replicas.

Design point: **metric aggregation and scaling decisions are decoupled**. Motor only collects, aggregates, and exposes the metrics; the scaling decisions are entirely done by the standard HPA mechanism, and Motor is unaware of the scaling process. This lets the automatic elastic scaling capability reuse the mature K8s ecosystem's HPA semantics (stability windows, cooldown, most-conservative multi-metric decisions, etc.), without a self-developed controller.

### 1.3 Metric Design

#### 1.3.1 Metric Aggregation Views

The Coordinator's `/metrics` endpoint provides multiple aggregation views, switched by the `type` parameter, meeting different scaling granularities:

| type value | Description | Applicable scenarios |
|---------|------|---------|
| `full` (default) | Global aggregation; all instance metrics aggregated to a single value | Prometheus scraping, HPA global scaling |
| `instance` | Instance-level metrics with `instance_id` and `role` labels injected | Single-instance troubleshooting |
| `role` | Aggregated by role (Prefill / Decode) | Independent scaling per role |

```bash
# View the globally aggregated metrics (default)
curl http://{coordinator-ip}:1027/metrics

# View metrics by role
curl http://{coordinator-ip}:1027/metrics?type=role&role=prefill
curl http://{coordinator-ip}:1027/metrics?type=role&role=decode
```

#### 1.3.2 Recommended Scaling Metrics

Prefill is compute-intensive and Decode is memory-access-intensive; configuring different scaling metrics per role to match their computation profiles is recommended.

**Recommended Prefill scaling metrics:**

| Metric name | Type | Description | Recommended threshold |
|--------|------|------|-------------|
| `vllm:num_requests_waiting` | Gauge | Requests waiting for scheduling | > 5 triggers scale-out, < 2 triggers scale-in |
| `vllm:num_requests_running` | Gauge | Currently running requests | Depends on the NPU model and the model |
| `vllm:kv_cache_usage_perc` | Gauge | KV Cache usage (0-1) | > 0.8 triggers scale-out |
| `motor:prompt_tokens_per_second` | Gauge | Prompt token processing rate (Motor-computed) | Set per the SLA target |
| `vllm:time_to_first_token_seconds` | Histogram | Time to first token (TTFT) | Per the SLA target (e.g. p95 < 500ms) |

**Recommended Decode scaling metrics:**

| Metric name | Type | Description | Recommended threshold |
|--------|------|------|-------------|
| `vllm:num_requests_waiting` | Gauge | Requests waiting for scheduling | > 5 triggers scale-out |
| `vllm:num_requests_running` | Gauge | Currently running requests | Depends on the NPU model and the model |
| `motor:generation_tokens_per_second` | Gauge | Generation token rate (Motor-computed) | Set per the SLA target |
| `vllm:e2e_request_latency_seconds` | Histogram | End-to-end request latency | Per the SLA target (e.g. p95 < 2s) |
| `vllm:time_per_output_token_seconds` | Histogram | Time per output token (TPOT) | Per the SLA target (e.g. p95 < 50ms) |

> [!NOTE] Note
>
> - `motor:prompt_tokens_per_second` and `motor:generation_tokens_per_second` are service-level metrics computed by the MindIE Motor Coordinator from vLLM raw counters as delta rates, more accurately reflecting real-time throughput.
> - Histogram metrics (such as `vllm:e2e_request_latency_seconds`) need the Adaptor side to compute quantiles (p50/p95/p99) and expose them as separate metrics.
> - Gauge metrics directly reflect the current load level and are preferred; Counter metrics (such as total tokens) are not reset by `/metrics` requests, and directly comparing values cannot reflect rate changes — not recommended as a scaling basis.

#### 1.3.3 Multi-Metric Combination Strategy

The HPA supports configuring multiple metrics in the same policy and chooses the **most conservative scaling decision** (the metric whose current replica count is closest to triggering a scale-out or scale-in) — ensuring that any metric reaching a threshold is not "masked" by other metrics:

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
          name: num_requests_waiting
        target:
          type: AverageValue
          averageValue: "5"
    - type: External
      external:
        metric:
          name: kv_cache_usage_perc
        target:
          type: AverageValue
          averageValue: "0.8"
```

#### 1.3.4 HPA Contract Metrics and PD Ratio Signals

In addition to the raw engine metrics, the Motor Coordinator exposes a set of **contract metrics** for the HPA on `/metrics`: capacity-planning utilization (`motor:prefill_utilization` / `motor:decode_utilization`, demand rate / (current instance count x per-instance capacity estimate), > 1 means undersupplied, and the HPA target is the target utilization rho), the capacity-planning-derived required instance counts (`motor:prefill_replicas_required` / `motor:decode_replicas_required`), the entry request rate (`motor:request_rate`), the Prefill latency quantiles (`vllm:request_prefill_time_seconds` p50/p95/p99), and the PD ratio signals (`motor:pd_ratio_current` / `motor:pd_ratio_suggested`). The contract metrics are also exposed at the output rendering layer as colon-free aliases (`:` -> `_`, e.g. `motor_prefill_utilization`), matching the K8s External Metrics naming conventions; the aliases are also generated by the Motor Coordinator, so the External Metrics Adaptor needs no name mapping or secondary computation (for the metric semantics, see [metrics interfaces](../../zh/user_guide/api/metrics_interfaces.md)).

The capacity-planning model behind the contract metrics also belongs to the Motor Coordinator: the demand side derives the arrival rate lambda and the average input/output lengths from the entry request statistics; the supply side calibrates the per-instance capacity online (`C_p` takes the EMA of the pure-Prefill processing throughput, `C_d` takes the single-instance generation TPS peak learning with a decayed floor), then derives the required instance counts as `N_p = ceil(lambda x L_in_bar / (C_p x rho))` and `N_d = max(throughput constraint, KV constraint)`. This ownership division is consistent with the decoupling principle above: demand derivation, capacity calibration, instance-count derivation, and ratio suggestions are "metric aggregation" owned by Motor; while threshold judgment, scaling execution, and ratio adjustment remain entirely on the HPA / external controller side. In particular, `motor:pd_ratio_suggested` is only a **suggestion signal** (exponentially smoothed and range-clamped) based on the ratio of required instance counts — Motor does not change any instance count or K8s resource based on it (for a reference execution method, see [automatic elastic scaling](../../zh/user_guide/features/scaling_deployment/auto_scaling.md)). The correctness of the capacity-planning algorithm is regression-guaranteed by the repository's synthetic closed-loop simulation tests (`tests/coordinator/core/`).

### 1.4 Scaling Policy Configuration

In `examples/deployer/yaml_template/infer_service_template.yaml`, add `scalingPolicy` under the Prefill and Decode role configuration blocks.

The following example corresponds to the External Metrics Adaptor path; `external.metric` needs no `selector`:

```yaml
roles:
  # ========== Prefill role ==========
  - name: prefill
    replicas: 4
    workload:
      apiVersion: apps/v1
      kind: StatefulSet
    scalingPolicy:            # New: elastic scaling policy
      type: HPA
      spec:
        minReplicas: 1
        maxReplicas: 4
        metrics:
        - type: External
          external:
            metric:
              name: vllm:num_requests_waiting
            target:
              type: AverageValue
              averageValue: "5"
    metadata:
      labels:
        infer.huawei.com/gang-schedule: 'true'
    spec:
      # ... other configuration unchanged ...

  # ========== Decode role ==========
  - name: decode
    replicas: 4
    workload:
      apiVersion: apps/v1
      kind: StatefulSet
    scalingPolicy:            # New: elastic scaling policy
      type: HPA
      spec:
        minReplicas: 1
        maxReplicas: 4
        metrics:
        - type: External
          external:
            metric:
              name: motor:generation_tokens_per_second
            target:
              type: AverageValue
              averageValue: "10"
    metadata:
      labels:
        infer.huawei.com/gang-schedule: 'true'
    spec:
      # ... other configuration unchanged ...
```

When using the Prometheus Adapter path, add `selector.matchLabels` under `external.metric`, scoping the metrics by the Adapter's exposed labels:

```yaml
metrics:
- type: External
  external:
    metric:
      name: vllm_total_requests
      selector:
        matchLabels:
          infer_huawei_com_inferservice_name: vllm-0
          kubernetes_namespace: mindie-motor
    target:
      type: AverageValue
      averageValue: "5"
```

The template's `kubernetes_namespace` and `infer_huawei_com_inferservice_name` are just placeholder values: when the deployer generates `infer_service.yaml`, it updates `kubernetes_namespace` to the `motor_deploy_config.job_id` in `user_config.json` and `infer_huawei_com_inferservice_name` to `<InferServiceSet name>-0`; the instance-count-only manual scaling path also backfills these two labels per the current `job_id`. They are not auto-injected when unconfigured.

**scalingPolicy parameter description:**

| Parameter | Description | Value |
|------|------|------|
| scalingPolicy.type | The elastic scaling policy type | Only `HPA` currently supported |
| scalingPolicy.spec.minReplicas | The scale-in floor; the instance count never goes below it | Positive integer |
| scalingPolicy.spec.maxReplicas | The scale-out ceiling; the instance count never exceeds it | Positive integer, >= minReplicas |
| scalingPolicy.spec.metrics[].type | The metric type | `External` (provided by the External Metrics Adaptor or Prometheus Adapter) |
| scalingPolicy.spec.metrics[].external.metric.name | The external metric name | Must match the name exposed by the chosen metric integration component |
| scalingPolicy.spec.metrics[].external.metric.selector | The metric selector | Needed for the Prometheus Adapter scenario only; not needed for the External Metrics Adaptor scenario |
| scalingPolicy.spec.metrics[].external.metric.selector.matchLabels.kubernetes_namespace | The metric's namespace | Prometheus Adapter scenario only. When the template contains this label, the deployer updates it to `motor_deploy_config.job_id` in the generated YAML |
| scalingPolicy.spec.metrics[].external.metric.selector.matchLabels.infer_huawei_com_inferservice_name | The metric's InferService | Prometheus Adapter scenario only. When the template contains this label, the deployer updates it to `<InferServiceSet name>-0` automatically; not injected when missing |
| scalingPolicy.spec.metrics[].external.target.type | The target value type | `AverageValue` (per-Pod average) |
| scalingPolicy.spec.metrics[].external.target.averageValue | The target average threshold | Set per the metric dimension |

> [!NOTE] Note
> `scalingPolicy.spec.metrics[].external.metric.name` must be the metric name exposed by the chosen metric integration component. Both the External Metrics Adaptor and the Prometheus Adapter may map or rename MindIE Motor's original Prometheus metric names (such as `vllm:num_requests_waiting`). After deployment, view the actually exposed metric list with:
>
> ```bash
> kubectl get --raw /apis/external.metrics.k8s.io/v1beta1 | grep -E "vllm:|motor:"
> ```
>
> If the Adaptor's exposed metric names differ from the examples here, the actual returned values prevail.
>
> This feature depends on MindCluster Infer Operator version >= 26.1.0. The user must manually add the `scalingPolicy` configuration in `infer_service_template.yaml` per the examples above.

### 1.5 Key Design Considerations

- **Scaling scope**: automatic elastic scaling applies only to Prefill and Decode instances; the Router does not participate.
- **Scale-in stability window**: scale-in has a stability window (HPA default 5 minutes), avoiding frequent scaling from brief load fluctuations.
- **New-instance performance warm-up**: scaled-out new instances have no KV Cache; the Prefix Cache feature gradually rebuilds the cache, so the new instances' inference performance may slightly degrade and recover after some time.
- **Dependency chain**: the External Metrics Adaptor must keep running with the Coordinator address correctly configured. If the Adaptor fails, the HPA cannot get metrics, potentially disabling scaling.
- **Scale-in floor**: setting `minReplicas` to at least 1 is recommended, to avoid scaling to 0 and making the service completely unavailable.
- **Role-independent scaling**: when using the `/metrics` endpoint without the `type` parameter (default `full`), the HPA gets the globally aggregated values. To scale Prefill/Decode independently, the Adaptor must request `/metrics?type=role&role=prefill` and `/metrics?type=role&role=decode` separately.

## 2. Manual Scaling Design

### 2.1 Design Goals and Applicable Scenarios

Manual scaling provides a **deterministic, manually controllable** means of adjusting the instance count: the user changes the instance count and executes one scaling operation; the cluster's instance count converges precisely to the target, with predictable change behavior.

Applicable scenarios:

- The cluster has no HPA / External Metrics Adaptor, lacking automatic elastic scaling conditions.
- Precisely predictable change behavior is needed (such as planned scale-out, temporary scale-in, drills).
- As a fallback when automatic elastic scaling is unavailable.

Boundary with automatic elastic scaling: manual scaling only adjusts the **Prefill / Decode instance count**; control-plane components like Controller and Coordinator are not in the scaling path.

### 2.2 Core Design Approach

Manual scaling's design centers on "**cluster baseline as anchor, incremental adjustment, convergence on success**", with the following key points:

**1. Cluster ConfigMap as the sole baseline (motor-config)**

Every deployment persists the user_config into the cluster's ConfigMap `motor-config`. Scaling compares the cluster baseline with the current input, not with local files — the cluster state is the truth, avoiding mis-scaling from multi-client/multi-machine local configuration drift. When no baseline exists in the cluster (never deployed), scaling is refused.

**2. Single-change-dimension constraint**

Scaling only allows changing the instance count fields (`p_instances_num`, `d_instances_num`, or `hybrid_instances_num`); all other configuration must exactly match the baseline. This constraint keeps the "scaling = only instance count changes" semantics clear and validatable, preventing configuration changes from mixing into instance changes. Other configuration changes go through the full redeployment path — separation of concerns.

**3. Incremental adjustment, no touching of existing instances**

- **Scale-out**: only creates the new instances (higher indexes); running instances are not re-pulled or rolled; existing traffic is unaffected.
- **Scale-in**: deletes in reverse order from the highest index, cleaning the corresponding deployment outputs. Instances are interchangeable (stateless), and reverse deletion leaves no index holes.

The incremental semantics keeps the operation's duration proportional to the change size, avoiding full rebuilds in large clusters.

**4. Deployment-mode adaptive**

The scaling path's deployment mode comes from the cluster baseline (not the local input), ensuring consistency with the actual cluster topology:

- **InferServiceSet mode**: directly updates the role replicas, sharing the same YAML form with automatic elastic scaling.
- **multi_deployment mode**: incrementally applies / deletes the corresponding instance YAMLs by engine type.

**5. Baseline refreshed on success**

Every successful scaling writes the user_config back to the ConfigMap, becoming the baseline for the next operation. The cluster state always converges on the last successful operation, with no "executed but not recorded in the cluster configuration" drift.

**6. Pre-validation first**

The integrality and range of the instance counts (positive, at most 16) are validated before touching the cluster, failing fast to avoid ineffective operations.

```mermaid
flowchart TD
    A[input user_config + scaling command] --> B[validate the instance count]
    B -->|invalid| X[fast fail]
    B -->|valid| C[read the cluster baseline motor-config]
    C -->|no baseline| X
    C -->|has baseline| D[validate only instance count changed]
    D -->|other changes| X
    D -->|passed| E[adjust instances incrementally per the deployment mode]
    E --> F[write back to the ConfigMap, refreshing the baseline]
```

### 2.3 Relationship with Automatic Elastic Scaling

The two approaches complement rather than exclude each other:

| Dimension | Automatic elastic scaling | Manual scaling |
|------|-----------|-----------|
| Decision maker | HPA (load-adaptive) | Human |
| Change granularity | Continuous adjustment within the min/max range | One-time precise instance count setting |
| Applicable scenarios | High load fluctuation, pursuing utilization | No automatic scaling environment, deterministic changes needed |
| Dependencies | Infer Operator + HPA + External Metrics Adaptor | Only the cluster ConfigMap baseline |

They can be combined: manual scaling sets the deployment-level instance count base, and automatic elastic scaling further dynamically adjusts the replica count within the HPA's min/max range.

## 3. Reference Documents

- [Configuring load-based elastic scaling](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/04_usage/10_infer_operator_best_practice/05_configuring_elastic_scaling.md) — Infer Operator elastic scaling policy configuration guide
- [Metrics observability indicator design document](./metrics.md) — MindIE Motor Metrics subsystem architecture and metric descriptions
- [Metrics interfaces](../../zh/user_guide/api/metrics_interfaces.md) — MindIE Motor `/metrics` endpoint usage
- [Manual scaling user manual](../../zh/user_guide/features/scaling_deployment/manual_scaling.md) — Manual scaling operation steps and FAQ
