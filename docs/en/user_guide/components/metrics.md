# Metrics O&M Guide

This document is intended for O&M personnel. It describes how to obtain MindIE Motor monitoring metrics (Metrics) and the daily O&M operations: preparing the environment → Prometheus scraping → Grafana dashboard viewing. For the design details of metric semantics and aggregation algorithms, see [Metrics Observability Design](../../../zh/design/metrics.md); for the complete definition of interface parameters, see [Metrics Interfaces](../api/metrics_interfaces.md).

## Position of Metrics in the System

The monitoring metrics of MindIE Motor are uniformly aggregated and provided externally by the **Obs (Observability) process of the Coordinator**:

```text
Engine instance /metrics ──> Coordinator MetricsCollector (background thread
                         that pulls and aggregates periodically by reuse_time)
                              │
                              └──> GET /metrics (the only recommended way to obtain metrics)
                                        │
                                        └──> Controller /observability/metrics
                                             (deprecated proxy: internally forwards the /metrics above;
                                              do not integrate with it)
```

- The Obs process is independent of the Mgmt / inference processes, so metric queries do not affect the inference chain.
- **The only recommended way to obtain metrics is `GET /metrics` on the Coordinator Obs port**; `/observability/metrics` on the Controller side is a deprecated forwarding proxy (internally calling the Coordinator `/metrics`), retained only for compatibility.
- **The current `/metrics` does not validate the API Key**; when the NodePort (default `31017`) is exposed outside the cluster, configure network access control (NetworkPolicy / security group), or enable TLS for the Obs port as needed (`mgmt_tls_config.enable_tls`).
- Default ports: within the K8s cluster, `coordinator_obs_port` (default `1027`) is used; outside the cluster, the `nodePort` of the Service `mindie-motor-coordinator-obs` (default `31017`) is used. The protocol is controlled by `mgmt_tls_config.enable_tls` (`true` means https).

## Request Parameter Quick Reference

`GET http(s)://{IP}:{Port}/metrics`

| Parameter Name | Type | Default Value | Description |
|--------|------|--------|------|
| `type` | string | `full` | Aggregation view, with values `full` / `instance` / `role` / `dp` / `node` / `motor` (on the `full` view output, only the Motor-native `motor:` metric families are kept). Invalid values fall back to `full`. |
| `role` | string | None | Takes effect only when `type=role`, with values `prefill` or `decode`; when omitted, all roles are returned. Instances in PD hybrid deployment participate in decode-side aggregation under the `union` / `both` / `hybrid` roles. |
| `format` | string | `prometheus` | Return format: `prometheus` (text) or `opentelemetry` (JSON). Invalid values return HTTP `400`. |

## Five Aggregation Views

The five views correspond to five aggregation granularities, with label injection and purposes as follows (for design details, see [Design Document · Five Metric Views](../../../zh/design/metrics.md)). The `motor` value in the parameter table is **not a sixth aggregation granularity but an output filter**: in implementation, the `full` view is generated first (with the same aggregation scope and label injection as `full`, i.e., service-level without extra label injection), and then the whole family is filtered by the `motor:` prefix, so the engine-side `vllm:` series are discarded; therefore, it is not counted among the following aggregation views:

| View | Request Example | Aggregation Scope | Injected Labels | Typical Purpose |
|------|----------|----------|----------|----------|
| `full` | `GET /metrics` | SERVICE (cluster-wide) | — | Prometheus scraping (the default job is this view) |
| `instance` | `GET /metrics?type=instance` | INSTANCE | `instance_id`, `role` | Single-instance troubleshooting: locating throughput anomalies of a specific instance |
| `role` | `GET /metrics?type=role&role=prefill` | ROLE | `role` | Comparing Prefill and Decode, ratio evaluation |
| `dp` | `GET /metrics?type=dp` | No aggregation (per-endpoint) | `dp_rank`, `role`, `instance_id`, `pod_ip` | Fine-grained troubleshooting at the data-parallel rank level |
| `node` | `GET /metrics?type=node` | NODE | `pod_ip`, `role` | Node-level monitoring: discovering hotspot nodes |

Usage examples:

```bash
# 1. full: fully aggregated metrics (default, identical to omitting the parameter)
curl -s "http://127.0.0.1:1027/metrics" | head

# 2. instance: instance-level metrics, with instance_id / role labels in the output
curl -s "http://127.0.0.1:1027/metrics?type=instance" | grep motor:generation_tokens_per_second

# 3. role: view only the Decode-side throughput
curl -s "http://127.0.0.1:1027/metrics?type=role&role=decode" | grep generation_tokens_per_second

# 4. dp: displayed per endpoint, with dp_rank / pod_ip
curl -s "http://127.0.0.1:1027/metrics?type=dp" | grep vllm:kv_cache_usage_perc

# 5. node: aggregated by node (pod_ip)
curl -s "http://127.0.0.1:1027/metrics?type=node" | head
```

>[!NOTE]NOTE
>
> - When `type=role` is used without the `role` parameter, the aggregated text of all roles is returned concatenated by role.
> - "Injected labels" apply to the samples aggregated in that view. The samples of each view consist of engine-collected metrics and collection-side derived rate families (such as `motor:generation_tokens_per_second`, derived by Motor from the `vllm:generation_tokens_total` counter delta and injected with endpoint samples at collection time); injecting labels such as `instance_id` does not mean the view outputs endpoint-level status families.
> - The Motor endpoint-level additional metric families (such as `motor:endpoint_state`) are output only in the `full` view (including the fallback for invalid `type`) and the `type=motor` view; the `instance` / `dp` / `node` views contain only the engine-collected metrics and the aggregation of the derived rate families above.
> - In addition to role aggregation, the `role` view also outputs the CapacityPlanner role utilization families `motor:prefill_utilization` / `motor:decode_utilization` (with the `role` label); service-level derived families such as `motor:active_prefill_workers` and `motor:pd_ratio_current` are output only in the `full` view.

## O&M Scenarios

### Scenario 1: Preparing the Environment

It is recommended to directly use the one-click observability stack (Prometheus + Grafana, etc.) in the repository, located at `examples/features/observability/stack/`:

1. **Prerequisites**: the runtime environment, business side readiness, configuration files, and image preparation; see §1~§2 of [SERVICE_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/SERVICE_GUIDE.md);
2. **One-click startup** (the minimal mode includes Prometheus + Grafana + Tempo + Loki + OTel Collector; node-exporter / cAdvisor belong to the `full` profile and are added with `--full`):

   ```bash
   cd examples/features/observability/stack
   MOTOR_NAMESPACE=<namespace> ./launch.sh --minimal
   ```

3. **Access Grafana**: <http://localhost:3000> (default account `motor` / `motor`);
4. **Stop**: `./stop.sh` (when switching namespaces, stop first and then restart to avoid reusing old discovery results).

When not using the one-click stack, you only need to ensure that the Coordinator Obs port (default `1027`) is network-reachable and Prometheus can access it.

### Scenario 2: Prometheus Scraping Configuration

For the scraping configuration conventions, see [`examples/features/observability/stack/prometheus/prometheus.yml`](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/prometheus/prometheus.yml). Key points:

- Coordinator metrics: `metrics_path: /metrics`, different views are distinguished by different jobs (`/metrics?type=instance`, `/metrics?type=role&role=prefill`, etc.), and the `motor_component` / `motor_metric_scope` labels are applied;
- Engine metrics: scrape the Engine `/metrics` directly, and **make sure to enable `honor_labels: true`**: the samples exposed by the Engine already carry application labels such as `model_name` and `engine`; when enabled, Prometheus keeps the application-side labels instead of renaming them (`exported_*`) on scrape conflicts; scrape target labels such as `instance_id` / `pd_role` are injected via `static_configs`;
- A scrape interval of `5s` is recommended (Motor computed metrics such as TPS depend on counter increments; an excessively large interval amplifies jitter).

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

  # Optional: scrape raw Engine metrics directly (coexisting with the Coordinator aggregated series; note PromQL deduplication)
  - job_name: motor-engine
    metrics_path: /metrics
    honor_labels: true
    static_configs:
      - targets: ["<engine-ip>:<engine-port>"]
        labels:
          motor_component: engine
```

You can verify on the Prometheus side whether scraping is working:

```bash
# Whether the scrape targets are UP
curl -s http://<prometheus>:9090/api/v1/targets | grep -o '"health":"[a-z]*"'

# Confirm that the metric names have been scraped
curl -s http://<prometheus>:9090/api/v1/label/__name__/values | tr ',' '\n' | grep motor:
```

### Scenario 3: Grafana Dashboard Viewing

The one-click stack has preset data sources and dashboards. For usage details, see [GRAFANA_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/GRAFANA_GUIDE.md):

1. **Data source**: the Prometheus data source is automatically injected when Grafana starts (Stack internal address);
2. **Dashboards**: the built-in dashboards cover service overview, engine metrics, and performance profiling; dashboard variables (such as `$cluster` / `$motor_metric_scope` / `$role` / `$pd_role`) are selected in the drop-down list, and their values are populated automatically by the dashboard query;
3. **Adding panels**: prefer editing in the UI and writing back the JSON (which can be committed to the version repository); for the steps, see §4 of GRAFANA_GUIDE.md.

## Common PromQL Examples

The following metric names are all real interface output (for the complete metric list, see [Metrics Interfaces · Main Metrics](../api/metrics_interfaces.md)). **Note**: when scraping both the Coordinator and the Engine according to [Scenario 2](#scenario-2-prometheus-scraping-configuration), the `vllm:*` metrics exist in both the Coordinator aggregated series and the Engine raw series, so a direct `sum()` would double-count — therefore, the following queries uniformly use `{job="motor-coordinator"}` to take only the aggregated series (if the deployment scrapes only the Coordinator, this filter can be removed):

```promql
# 1. Cluster Output TPS: rate the counter and then sum across the cluster (take only the Coordinator full-view aggregated series)
sum(rate(vllm:generation_tokens_total{job="motor-coordinator"}[1m]))

# 2. Prefill-side Prompt TPS (the job of the type=role view)
sum(rate(vllm:prompt_tokens_total{job="motor-coordinator-role-prefill"}[1m]))

# 3. Queue depth: total number of requests currently waiting in the queue (Coordinator aggregated series only)
sum(vllm:num_requests_waiting{job="motor-coordinator"})

# 4. Instance availability: number of UP Engine instances
#    (the up series counts by scrape job; motor-.* would also count Coordinator jobs such as full/role,
#     which counts scrape targets rather than instances, so only motor-engine is taken)
count(up{job="motor-engine"} == 1)

# 5. Average KV Cache usage rate (Coordinator aggregated series only)
avg(vllm:kv_cache_usage_perc{job="motor-coordinator"})

# 6. P99 end-to-end latency (time-window quantile, the same caliber as the official dashboard):
#    rate the cumulative histogram buckets first and then compute the quantile; using max(..._p99) directly yields
#    the process-lifetime cumulative quantile, which does not reflect the recent window. The two calibers differ — do not mix them
histogram_quantile(
  0.99,
  sum(rate(vllm:e2e_request_latency_seconds_bucket{job="motor-coordinator"}[5m])) by (le)
)
```

>[!IMPORTANT]IMPORTANT
>
>The `vllm:*_total` series are cumulative values since the Engine process started. Summing across instances has no direct meaning. To calculate rates, use `rate()` / `irate()`, and do not subtract the raw values.

## Cross References

| Document | Content |
|------|------|
| [Metrics Interfaces](../api/metrics_interfaces.md) | `GET /metrics` parameters, aggregation rules, and complete metric list |
| [Observability Interface](../api/observability_interface.md) | `/observability/inventory`, `/observability/alarms`, and the deprecated `/observability/metrics` |
| [Management Interface](../api/management_interfaces.md) | Management-plane interfaces such as `/startup` / `/liveness` / `/readiness` / `/health` / `/instances` |
| [Metrics Observability Design](../../../zh/design/metrics.md) | Four-layer architecture, five views, and Motor computed metric design |
| One-click observability stack (`examples/features/observability/stack/`) | [SERVICE_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/SERVICE_GUIDE.md) (startup and stop), [GRAFANA_GUIDE.md](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/features/observability/stack/GRAFANA_GUIDE.md) (data sources and dashboards) |
