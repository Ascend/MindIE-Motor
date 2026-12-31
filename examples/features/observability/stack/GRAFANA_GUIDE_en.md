# MindIE Motor Observability Stack - Grafana Usage Guide

This guide describes the Grafana page design, built-in dashboards, and data sources of the stack, and provides reproducible steps for "how to add other metrics to the dashboards".

> For service start/stop operations, see [SERVICE_GUIDE.md](SERVICE_GUIDE_en.md).

Prerequisite: the stack is up per [SERVICE_GUIDE.md](SERVICE_GUIDE_en.md) and `http://localhost:3000` is reachable.

## 1. Login and Access

| Item | Default | Description |
|----|--------|------|
| Address | `http://localhost:3000` | The port is controlled by `GRAFANA_PORT` in `.env` |
| Account | `motor` | `GF_SECURITY_ADMIN_USER` in `.env` |
| Password | `motor` | `GF_SECURITY_ADMIN_PASSWORD` in `.env` |

After logging in, open **Dashboards** to see the three built-in dashboards below.

## 2. Page Design Overview

### 2.1 Datasources

Docker mode presets the data sources automatically: minimal uses `datasources-minimal.yml` and full uses `datasources.yml`;
native mode generates only the Prometheus / Tempo data sources, without Loki.

| Data source | UID | In-Docker address | Purpose |
|--------|-----|---------------|------|
| **Prometheus** | `prometheus` | `http://prometheus:9090` | Metric queries (default data source) |
| **Tempo** | `tempo` | `http://tempo:3200` | Distributed tracing (Trace) |
| **Loki** | `loki` | `http://loki:3100` | Logs (included in both Docker minimal / full) |

Docker mode has configured the cross-linking jumps among them:

- **Trace -> Log** (Tempo `tracesToLogsV2`): correlated by `service.name` / `x_request_id`, with a time window of 5 minutes before and after.
- **Trace -> Metrics** (Tempo `tracesToMetrics`): correlates with Prometheus by `service.name`.
- **Log -> Trace** (Loki `derivedFields`): extracts `trace_id` / `x_request_id` from logs by regex and jumps to Tempo in one click.

### 2.2 Dashboards

The dashboard JSONs are in `grafana/dashboards/`, loaded automatically by `grafana/provisioning/dashboards/dashboard-providers.yml` (flat, no folder hierarchy, `foldersFromFilesStructure: false`, `updateIntervalSeconds: 30`). Only three are kept currently:

| Dashboard | UID | File | Content |
|------|-----|------|------|
| **MindIE Motor Metrics - Overview** | `motor-all-metrics` | `motor-all-metrics.json` | Cluster overview, PD role / instance grouping, throughput and latency |
| **KV Cache** | `motor-kv-cache` | `motor-kv-cache.json` | vLLM KV cache usage, prefix cache hit rate |
| **Engine Profiling** | `motor-vllm-profiling` | `motor-vllm-profiling.json` | `vllm_profiling_*` profiling (memory, forward/execute/scheduler latency, etc.) |

> The Grafana container mounts `grafana/dashboards` **read-only**, so temporary UI changes are not persisted; to keep changes long-term, write them back to the corresponding JSON file (see section 4).

### 2.3 Dashboard Variables (Template Variables)

Taking the "Overview" as an example, the top variables filter across clusters / roles / instances; all are of `query` type and generated dynamically from Prometheus labels:

| Variable | Label |
|------|-------|
| $cluster | Cluster |
| $motor_metric_scope | Metric Scope |
| $role | Role |
| $pd_role | PD Role |
| $dp_rank | DP Rank |
| $pod_ip | Pod IP |
| $instance_id | Instance ID |
| $model_name | Model |

The value queries (`label_values`) of each variable in Grafana:

- **$cluster**: `label_values({cluster!=""}, cluster)`
- **$motor_metric_scope**: `label_values({cluster=~"$cluster", motor_metric_scope!=""}, motor_metric_scope)`
- **$role**: `label_values({cluster=~"$cluster", role!=""}, role)`
- **$pd_role**: `label_values({cluster=~"$cluster", pd_role!=""}, pd_role)`
- **$dp_rank**: `label_values({cluster=~"$cluster", dp_rank!=""}, dp_rank)`
- **$pod_ip**: `label_values({cluster=~"$cluster", pod_ip!=""}, pod_ip)`
- **$instance_id**: `label_values({cluster=~"$cluster", instance_id!=""}, instance_id)`
- **$model_name**: `label_values(vllm:num_requests_running{cluster=~"$cluster"}, model_name)`

When adding panels, **reuse these variables** for label filtering, and set the variable `allValue` to `.*`, to avoid No Data caused by missing labels. The "Engine Profiling" dashboard has additional variables such as `$source`, `$job`, `$phase`, and `$dp`, with similar meanings.

## 3. Verify That the Metrics Are Collected

Before adding dashboard metrics, confirm that Prometheus has scraped the target metric, to avoid debugging repeatedly on the Grafana side.

```bash
# List all metric names (confirm the metric exists)
curl -s http://localhost:9090/api/v1/label/__name__/values | tr ',' '\n' | grep -i <keyword>

# Query the current value of a metric directly
curl -sG http://localhost:9090/api/v1/query --data-urlencode 'query=<metric_name>'

# Check whether the scrape targets are UP
curl -s http://localhost:9090/api/v1/targets
```

You can also select the Prometheus data source in Grafana's left-side **Explore** and enter PromQL directly to verify expressions.

## 4. Add Other Metrics to the Dashboards

There are two ways: **edit in the UI and write back the JSON** (recommended, versionable) or **edit the JSON file directly**.

### 4.1 Way 1: Edit the panel in the UI and write back the JSON

1. Open the target dashboard (such as "Overview") and click **Edit** in the upper right.
2. Click **Add -> Visualization** to add a panel and select the data source **Prometheus**.
3. Enter PromQL in **Query**, reusing the dashboard variables for filtering; for example, to add "waiting requests per instance":

   ```promql
   sum by (instance_id) (
     vllm:num_requests_waiting{cluster=~"$cluster", instance_id=~"$instance_id", pd_role=~"$pd_role"}
   )
   ```

4. Select the visualization type (Time series / Stat / Bar gauge / Pie chart, etc.) and set the title, unit, and thresholds.
5. **Apply** to return to the dashboard, and adjust the panel position and size.
6. Write back the source file to keep the changes long-term: open the dashboard settings (gear) -> **JSON Model**, copy the complete JSON, and overwrite the corresponding file, for example:
   - Overview -> `grafana/dashboards/motor-all-metrics.json`
   - KV cache -> `grafana/dashboards/motor-kv-cache.json`
   - Engine profiling -> `grafana/dashboards/motor-vllm-profiling.json`

   The provisioner reloads the mounted directory every 30s; refresh the page to see the effect (the container mounts read-only, so only writing back the file persists).

### 4.2 Way 2: Edit the dashboard JSON file directly

Append a panel object to the `panels` array of `grafana/dashboards/<dashboard>.json`. You can reference the minimal structure of the existing `stat` panels in the "Overview":

```json
{
  "id": 100,
  "type": "timeseries",
  "title": "Waiting Requests by instance_id",
  "gridPos": { "h": 8, "w": 12, "x": 0, "y": 56 },
  "datasource": { "type": "prometheus", "uid": "prometheus" },
  "targets": [
    {
      "expr": "sum by (instance_id) (vllm:num_requests_waiting{cluster=~\"$cluster\", instance_id=~\"$instance_id\"})",
      "refId": "A",
      "legendFormat": "{{instance_id}}"
    }
  ],
  "fieldConfig": { "defaults": { "unit": "short" } }
}
```

Key points:

- `id` is unique within the same dashboard; `gridPos`'s `x/y/w/h` determine the layout (the dashboard is 24 columns wide, `x` takes 0-23).
- `datasource.uid` is fixed as `prometheus` (or `tempo` / `loki`).
- `targets[].expr` is PromQL and **must carry the dashboard variable filters** (`{cluster=~"$cluster", ...}`), otherwise the panel does not follow variable switching.
- `legendFormat` renders the legend with `{{label}}`.

After saving the file, the provisioner reloads automatically (about 30s); just refresh the browser. For large JSON changes, run `docker compose restart grafana` to force a reload.

### 4.3 Adding Metrics That Require New Data Sources First

If the metric comes from a new component that is not scraped yet:

1. Add the corresponding scrape job to the generated / template `prometheus.yml` (the auto-discovery output is `generated/prometheus.yml`).
2. Rerun `./launch.sh` (or `curl -X POST http://localhost:9090/-/reload` to trigger a Prometheus hot reload, which requires the lifecycle to be enabled; this stack has `--web.enable-lifecycle` enabled).
3. Confirm the `targets` are UP and the metrics are queryable, then add the panel per 4.1 / 4.2.

### 4.4 Auto-Generation of the Profiling Dashboard (Optional)

`grafana/scripts/build-profiling-dashboard.py` can pull the `vllm_profiling_*` metric families from Prometheus and automatically generate `motor-vllm-profiling.json` (core panels always on, detail panels collapsed by default):

```bash
cd examples/features/observability/stack
python3 grafana/scripts/build-profiling-dashboard.py \
  --prometheus-url http://localhost:9090 \
  --output grafana/dashboards/motor-vllm-profiling.json
```

This is for refreshing the profiling dashboard in bulk after the Engine exposes new `vllm_profiling_*` metrics.

## 5. Trace and Profiling Data Integration (MindIE Motor Side)

To have data in the Tempo / profiling panels, enable the reporting on the MindIE Motor side; **for the MindIE Motor configuration checklist that must be completed before starting the stack, see [SERVICE_GUIDE.md §1.4](SERVICE_GUIDE_en.md)**. This section is a quick reference of the key operations.

> The basic metrics (Overview / KV cache) work without changing the MindIE Motor configuration; the current solution does not use the Controller metrics interface, and the related configuration can be ignored.

### 5.1 Tracing

Recommended MindIE Motor configuration (`<obs-host>` is the observation host; see `config/tracing.example.json`):

- Coordinator: `tracer_config.endpoint = http://<obs-host>:4318/v1/traces`
- Engine: `engine_config.otlp-traces-endpoint = http://<obs-host>:4318/v1/traces`
- Recommended `OTEL_SERVICE_NAME`: `mindie-motor-coordinator`, `vllm-server-p`, `vllm-server-d`

When selecting Tempo in Grafana **Explore**, if the default Query type is TraceQL, switch to **Search**, or enter `{}` in TraceQL and run the search.

### 5.2 Profiling

Install [`ms_service_metric`](https://gitcode.com/Ascend/msserviceprofiler/tree/master/ms_service_metric) on the Engine side (`pip install ms_service_metric`; requires Python >= 3.10, pyyaml, prometheus-client, posix_ipc). For the detailed steps, see [SERVICE_GUIDE.md §1.4.2](SERVICE_GUIDE_en.md).

Before the Engine starts:

```bash
export PROMETHEUS_MULTIPROC_DIR=/dev/shm/vllm_metrics && mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
# Optional: rm -rf $PROMETHEUS_MULTIPROC_DIR/*
```

After the Engine is ready, enable metric collection:

```bash
ms-service-metric on      # Enable
ms-service-metric off     # Disable
ms-service-metric restart # Restart (reload the configuration)
ms-service-metric status  # View the status
```

The `vllm_profiling_*` metrics are then scraped by Prometheus, and the "Engine Profiling" dashboard shows data.

## 6. FAQ

| Symptom | Suggested handling |
|------|----------|
| Dashboard variable dropdowns are empty | The corresponding label is not exposed by any metric; first confirm that Prometheus has scraped a metric carrying that label (section 3). |
| New panel shows No Data | Check whether the PromQL carries the dashboard variable filters; whether the variable `allValue` is `.*`; and whether the metric name contains a colon (such as `vllm:*`; this stack has `--enable-feature=utf8-names` enabled). |
| UI changes are lost after refresh | The container mounts `grafana/dashboards` read-only; write the JSON Model back to the source file (section 4). |
| Dashboard reports 500 / 504 | The Grafana container reaches `prometheus` / `tempo` through an internet proxy and times out; confirm the in-container `HTTP_PROXY` is empty (see section 6 of [SERVICE_GUIDE.md](SERVICE_GUIDE_en.md)). |
| Loki data source unavailable | Docker minimal / full both include Loki; native mode does not provide Loki. Under Docker, check the `pymotor-loki` container and `http://localhost:3100/ready`. |
