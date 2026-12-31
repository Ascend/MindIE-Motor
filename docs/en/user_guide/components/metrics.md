# Metrics O&M Guide

This document is intended for O&M personnel and describes how to obtain MindIE Motor monitoring metrics (Metrics) and the daily O&M operations: prepare the environment → Prometheus scraping → Grafana dashboard viewing. For the design details of metric semantics and aggregation algorithms, see [Metrics Observability Design](../../../zh/design/metrics.md); for the complete definitions of interface parameters, see [Metrics Interfaces](../../../zh/user_guide/api/metrics_interfaces.md).

## Position of Metrics in the System

The monitoring metrics of MindIE Motor are uniformly aggregated and provided externally by the **Obs (Observability) process of the Coordinator**:

```text
Engine instances /metrics ──> Coordinator MetricsCollector (background thread,
                          pulls and aggregates at the reuse_time interval)
                               │
                               └──> GET /metrics (the only recommended acquisition path)
                                         │
                                         └──> Controller /observability/metrics
                                              (deprecated proxy: internally forwards the preceding /metrics;
                                               do not newly connect to it)
```

- The Obs process is independent of the Mgmt / inference processes, and metric queries do not affect the inference link.
- **The only recommended acquisition path is `GET /metrics` on the Coordinator Obs port**; `/observability/metrics` on the Controller side is a deprecated forwarding proxy (which internally calls the Coordinator `/metrics`) retained only for compatibility.
- **Currently `/metrics` does not verify the API Key**; when the NodePort (default `31017`) is exposed outside the cluster, ensure proper network access control (NetworkPolicy / security group), or enable TLS for the Obs port as needed (`mgmt_tls_config.enable_tls`).
- Default ports: inside the K8s cluster, `coordinator_obs_port` (default `1027`) is used; outside the cluster, the `nodePort` (default `31017`) of the Service `mindie-motor-coordinator-obs`. The protocol is controlled by `mgmt_tls_config.enable_tls` (`true` means HTTPS).

## Request Parameter Quick Reference

`GET http(s)://{IP}:{Port}/metrics`

| Parameter | Type | Default Value | Description |
|--------|------|--------|------|
| `type` | string | `full` | Aggregation view. Values: `full` / `instance` / `role` / `dp` / `node` / `motor` (the `motor` value keeps only the `motor:` metric family self-produced by Motor in the `full` view output). Invalid values fall back to `full`. |
| `role` | string | None | Takes effect only when `type=role`. Values: `prefill` or `decode`; when not passed, all roles are returned. In PD hybrid deployment, instances participate in Decode-side aggregation as `union` / `both` / `hybrid` roles. |
| `format` | string | `prometheus` | Return format: `prometheus` (text) or `opentelemetry` (JSON). Invalid values return HTTP `400`. |

## Five Aggregation Views

The five views correspond to five aggregation granularities. Label injection and purposes are as follows (for design details, see [Design Document · Five Metric Views](../../../zh/design/metrics.md#五种聚合视图)). The `motor` value in the parameter table is **not a sixth aggregation granularity, but an output filter**: in the implementation, the `full` view is generated first (the aggregation scope and label injection are the same as `full`, that is, service level, without additional label injection), and then the entire family is filtered by the `motor:` prefix, and the `vllm:` series on the engine side is discarded. Therefore, it is not counted in the following aggregation views:

| View | Request Example | Aggregation Scope | Injected Labels | Typical Use |
|------|----------|----------|----------|----------|
| `full` | `GET /metrics` | SERVICE (cluster level) | — | Prometheus scraping (the default job is this view) |
| `instance` | `GET /metrics?type=instance` | INSTANCE | `instance_id`, `role` | Single-instance troubleshooting: locating abnormal throughput of a specific instance |
| `role` | `GET /metrics?type=role&role=prefill` | ROLE | `role` | Prefill and Decode comparison, ratio evaluation |
| `dp` | `GET /metrics?type=dp` | No aggregation (per-endpoint) | `dp_rank`, `role`, `instance_id`, `pod_ip` | Fine-grained troubleshooting at the data parallel rank level |
| `node` | `GET /metrics?type=node` | NODE | `pod_ip`, `role` | Node-level monitoring: hot node discovery |

Usage examples:

```bash
# 1. full: fully aggregated metrics (default, same as without parameters)
curl -s "http://127.0.0.1:1027/metrics" | head

# 2. instance: instance-level metrics, with instance_id / role labels in the output
curl -s "http://127.0.0.1:1027/metrics?type=instance" | grep motor:generation_tokens_per_second

# 3. role: view only the Decode-side throughput
curl -s "http://127.0.0.1:1027/metrics?type=role&role=decode" | grep generation_tokens_per_second

# 4. dp: displayed by endpoint, with dp_rank / pod_ip
curl -s "http://127.0.0.1:1027/metrics?type=dp" | grep vllm:kv_cache_usage_perc

# 5. node: aggregated by node (pod_ip)
curl -s "http://127.0.0.1:1027/metrics?type=node" | head
```

>[!NOTE] Note
>
> - When `type=role` is used without the `role` parameter, the aggregated text of all roles is returned concatenated by role.
> - The "injected labels" act on the samples aggregated by that view. The samples of each view consist of the metrics collected by the engine and the collection-side derived rate families (such as `motor:generation_tokens_per_second`, derived by Motor from the `vllm:generation_tokens_total` counter difference, with endpoint samples injected at collection time); injecting labels such as `instance_id` does not mean that the view outputs endpoint-level status families.
> - The Motor endpoint-level additional metric families (such as `motor:endpoint_state`) are output only in the `full` view (including the invalid `type` fallback) and the `type=motor` view; the `instance` / `dp` / `node` views contain only the aggregation of the metrics collected by the engine and the derived rate families above.
> - In addition to role aggregation, the `role` view additionally outputs the role utilization families of CapacityPlanner, `motor:prefill_utilization` / `motor:decode_utilization` (with the `role` label); service-level derived families such as `motor:active_prefill_workers` and `motor:pd_ratio_current` are output only in the `full` view.

## O&M Scenarios

### Scenario 1: Preparing the Environment

You are advised to directly use the one-click observability stack in the repository (Prometheus, Grafana, and so on), located in `examples/features/observability/stack/`.

1. **Prerequisites**: the running environment, service side, configuration files, and images are ready. See [SERVICE_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/SERVICE_GUIDE.md) §1-§2.
2. **One-click startup** (the minimal mode includes Prometheus + Grafana + Tempo + Loki + OTel Collector; node-exporter / cAdvisor belong to the `full` profile, appended with `--full`).

   ```bash
   cd examples/features/observability/stack
   MOTOR_NAMESPACE=<namespace> ./launch.sh --minimal
   ```

3. **Access Grafana**: <http://localhost:3000> (default account `motor` / `motor`).
4. **Stop**: `./stop.sh` (when switching namespaces, stop first and then start again, to avoid reusing old discovery results).

When the one-click stack is not used, just ensure: the Coordinator Obs port (default `1027`) is reachable over the network, and Prometheus can access that port.

### Scenario 2: Prometheus Scrape Configuration

The scrape configuration convention is in [`examples/features/observability/stack/prometheus/prometheus.yml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/prometheus/prometheus.yml). Key points:

- Coordinator metrics: `metrics_path: /metrics`, with different views distinguished by different jobs (`/metrics?type=instance`, `/metrics?type=role&role=prefill`, and so on), and labeled with `motor_component` / `motor_metric_scope`.
- Engine metrics: scrape the Engine's `/metrics` directly, and **be sure to enable `honor_labels: true`**: the samples exposed by the Engine carry application labels such as `model_name` and `engine`. When enabled, Prometheus retains the application-side labels instead of renaming them (`exported_*`) in case of scraping conflicts; scrape-target labels such as `instance_id` / `pd_role` are injected by `static_configs`.
- The scrape interval is recommended to be `5s` (Motor-computed metrics such as TPS depend on counter increments; too large an interval amplifies jitter).

For manual integration, add the following to the Prometheus configuration:

```yaml
scrape_configs:
  - job_name: motor-coordinator
    metrics_path: /metrics
    static_configs:
      - targets: ["<coordinator-ip>:1027"]
        labels:
          motor_component: coordinator
          motor_metric_scope: full

  - job_name: motor-coordinator-role-prefill
    metrics_path: /metrics?type=role&role=prefill
    static_configs:
      - targets: ["<coordinator-ip>:1027"]
        labels:
          motor_component: coordinator
          motor_metric_scope: role
          role: prefill

  - job_name: motor-coordinator-role-decode
    metrics_path: /metrics?type=role&role=decode
    static_configs:
      - targets: ["<coordinator-ip>:1027"]
        labels:
          motor_component: coordinator
          motor_metric_scope: role
          role: decode

  # Optional: scrape the raw Engine metrics directly (coexisting with the Coordinator aggregated series; note PromQL deduplication)
  - job_name: motor-engine
    metrics_path: /metrics
    honor_labels: true
    static_configs:
      - targets: ["<engine-ip>:<engine-port>"]
        labels:
          motor_component: engine
```

To verify whether scraping is normal, check on the Prometheus side:

```bash
# Whether the scrape targets are UP
curl -s http://<prometheus>:9090/api/v1/targets | grep -o '"health":"[a-z]*"'

# Confirm that the metric names have been collected
curl -s http://<prometheus>:9090/api/v1/label/__name__/values | tr ',' '\n' | grep motor:
```

### Scenario 3: Grafana Dashboard Viewing

The one-click stack has preset data sources and dashboards. For usage details, see [GRAFANA_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/GRAFANA_GUIDE.md):

1. **Data sources**: the Prometheus data source (internal address of the Stack) is automatically injected when Grafana starts.
2. **Dashboards**: the built-in dashboards cover the service overview, engine metrics, and performance profiling; dashboard variables (`$cluster` / `$motor_metric_scope` / `$role` / `$pd_role` / and so on) are selected in the drop-down boxes, and the variable values are automatically populated by dashboard queries.
3. **Adding panels**: prefer editing in the UI and then writing back to JSON (which can be included in the version repository); see GRAFANA_GUIDE.md §4 for the steps.

## Common PromQL Examples

The following metric names are all actual interface outputs (for the complete metric list, see [Metrics Interfaces · Main Metrics](../../../zh/user_guide/api/metrics_interfaces.md)). **Note**: when both the Coordinator and the Engine are scraped at the same time as in [Scenario 2](#scenario-2-prometheus-scrape-configuration), the `vllm:*` metrics exist simultaneously in the Coordinator aggregated series and the Engine raw series, and a direct `sum()` counts them twice — therefore, the following queries uniformly use `{job="motor-coordinator"}` to take only the aggregated series (if the deployment is "scraping only the Coordinator", this filter can be removed):

```promql
# 1. Cluster Output TPS: compute the rate over the counters and then sum over the cluster (taking only the Coordinator full-view aggregated series)
sum(rate(vllm:generation_tokens_total{job="motor-coordinator"}[1m]))

# 2. Prefill-side Prompt TPS (job of the type=role view)
sum(rate(vllm:prompt_tokens_total{job="motor-coordinator-role-prefill"}[1m]))

# 3. Queue depth: total number of requests currently queued (Coordinator aggregated series only)
sum(vllm:num_requests_waiting{job="motor-coordinator"})

# 4. Instance availability: number of Engine instances that are UP
#    (the up series is counted by scrape job; motor-.* also counts the full/role Coordinator jobs,
#      which counts scrape targets rather than instances, so only motor-engine is taken)
count(up{job="motor-engine"} == 1)

# 5. Average KV Cache usage (Coordinator aggregated series only)
avg(vllm:kv_cache_usage_perc{job="motor-coordinator"})

# 6. P99 end-to-end latency (time-window quantile, the same definition as the official dashboard):
#    rate the cumulative histogram buckets first and then take the quantile; directly using max(..._p99) gives
#    the process-lifetime cumulative quantile, which does not reflect the recent window; the two definitions differ and must not be mixed
histogram_quantile(
  0.99,
  sum(rate(vllm:e2e_request_latency_seconds_bucket{job="motor-coordinator"}[5m])) by (le)
)
```

>[!IMPORTANT] Note
>
>The `vllm:*_total` series are cumulative values since the Engine process started; summing across instances has no direct meaning. Use `rate()` / `irate()` to compute rates, and do not subtract raw values.

## Cross Links

| Document | Content |
|------|------|
| [Metrics Interfaces](../../../zh/user_guide/api/metrics_interfaces.md) | `GET /metrics` parameters, aggregation rules, and the complete metric list |
| [Service Running Status Observability Interface](../../../zh/user_guide/api/observability_interface.md) | `/observability/inventory`, `/observability/alarms`, and the deprecated `/observability/metrics` |
| [Management Interfaces](../../../zh/user_guide/api/management_interfaces.md) | Management-plane interfaces such as `/startup` / `/liveness` / `/readiness` / `/health` / `/instances` |
| [Metrics Observability Design](../../../zh/design/metrics.md) | Four-layer architecture, five views, and Motor-computed metric design |
| One-click observability stack (`examples/features/observability/stack/`) | [SERVICE_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/SERVICE_GUIDE.md) (startup and stop), [GRAFANA_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/GRAFANA_GUIDE.md) (data sources and dashboards) |
