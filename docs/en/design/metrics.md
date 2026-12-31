# Metrics Observability Indicator Design Document

## Overview

MindIE Motor's Metrics subsystem collects raw Prometheus-format metrics from all vLLM engine Pods, aggregates them by semantic type, injects Motor's own computed metrics on the Coordinator side, and finally re-exposes them in multiple views to downstream monitoring systems (Prometheus / OpenTelemetry Collector).

Core design goals:

- **Semantic-aware aggregation**: instead of hard-coding aggregation by metric name, each metric is classified into a `MetricSemantic`, and the aggregation engine dispatches to the correct strategy (Sum / Max / Mean / Histogram Merge / Passthrough) by semantics.
- **Motor computed metric layer**: Motor's own computed metrics (such as TPS, worker counts) are registered uniformly in `MotorMetricComputer`, driven by declarative `ComputedMetricDef`, injected in two phases, without modifying `MetricsCollector`.
- **Engine-restart invariance**: DP-level counter rate metrics use `(job_name, dp_rank)` as the stable identity, inheriting the previous round's counter value through a baseline offset mechanism after an engine restart.
- **Multi-view output**: the same data supports the five aggregation views `full / instance / role / dp / node`.

## Architecture Overview

### Module Split

```text
motor/coordinator/metrics/
+-- metric_types.py        Metric / MetricType / AggregationScope / AggregationContext
+-- metric_registry.py     MetricSemantic / MetricSemanticConfig / MetricRegistry
+-- aggregation_engine.py  SemanticAggregationEngine (aggregation strategies + post-processing)
+-- metric_computer.py     ComputedMetricDef / MotorMetricComputer (Motor computed metrics)
+-- metrics_collector.py   Main orchestrator: collect -> parse -> compute -> aggregate -> cache -> format
```

### Four-Layer Architecture

```text
                        +----------------------------------+
                        |     metrics_collector.py         |
                        |  collect / parse / orchestrate / cache / format  |
                        +------+--------------+------------+
                               |              |
              +----------------+--------------+----------------+
              |                |              |                |
              v                v              v                v
    +--------------+  +--------------+  +--------------+  +--------------+
    | metric_types |  |metric_registry| |aggregation_  |  |   metric     |
    |  base types  |  |  semantic    |  |   engine     |  |  computer    |
    |              |  |  registry    |  |  aggregation  |  |  Motor       |
    |              |  |              |  |  engine       |  |  computed    |
    +--------------+  +--------------+  +--------------+  +--------------+
```

**Layer 1 — `metric_types.py` (base types)**

Defines the data structures used throughout the system:

| Type | Description |
|------|------|
| `Metric` | The generic metric representation: `name`, `help`, `type`, `label` (list), `value` (list) |
| `MetricType` | The Prometheus standard types: `GAUGE`, `COUNTER`, `HISTOGRAM`, `SUMMARY` |
| `AggregationScope` | Aggregation scopes: `INSTANCE`, `ROLE`, `NODE`, `SERVICE` |
| `AggregationContext` | The aggregation context: scope + instance_roles + deploy_mode + ins_ids |

**Layer 2 — `metric_registry.py` (semantic registry)**

Each known vLLM metric name maps to a `MetricSemantic`, driving the aggregation strategy:

| Semantic class | Aggregation | Typical metrics |
|---------|---------|---------|
| `COUNTER` | Sum | `request_success_total` |
| `THROUGHPUT_COUNTER` | Sum | `prompt_tokens_total`, `generation_tokens_total` |
| `STATE_GAUGE` | Sum | `num_requests_running`, `process_open_fds` |
| `QUEUE_GAUGE` | Sum | `num_requests_waiting` |
| `CACHE_METRIC` | Mean | `kv_cache_usage_perc` |
| `HOTSPOT_RESOURCE_GAUGE` | Max | `kv_cache_usage_perc_max` |
| `METADATA_GAUGE` | Passthrough | `process_max_fds`, all `motor:*` metrics |
| `HISTOGRAM_LATENCY` | Histogram Merge | `e2e_request_latency_seconds`, etc. |
| `SLA_METRIC` | Histogram Merge + quantiles | `time_to_first_token_seconds`, etc. |
| `RATIO_NUMERATOR` / `RATIO_DENOMINATOR` | Sum | `prefix_cache_hits_total` / `queries_total` |

Some metrics carry a `role_scope` (for example, TTFT scoped to `decode`), filtered by role at SERVICE-level aggregation.

**Layer 3 — `aggregation_engine.py` (aggregation engine)**

`SemanticAggregationEngine` processes in two phases:

1. **Aggregation phase** (`aggregate`): dispatches to the correct strategy by semantics:
   - Sum: `lambda a, b: a + b` (Counter, State Gauge, Queue Gauge, Throughput Counter)
   - Max: `lambda a, b: max(a, b)` (Hotspot Resource, Occupancy)
   - Mean: Sum -> divide by the source count (Cache Metric, Resource Utilization)
   - Passthrough: take the first value (Metadata Gauge)
   - Histogram Merge: merge buckets, accumulate `_count` / `_sum`, sorted by le
2. **Post-processing phase** (`post_process`):
   - Remove `_created` timestamps
   - Compute quantiles (p50 / p95 / p99) and mean from the merged histograms
   - Derive ratio metrics (such as `prefix_cache_hit_rate = hits / queries`)

**Layer 4 — `metrics_collector.py` (main orchestrator)**

A background Daemon thread periodically runs the collect -> aggregate -> serve pipeline:

```text
Each Engine /metrics endpoint (HTTP)
  -> _fetch_instance_metrics()        fetch the raw Prometheus text
  -> _parse_metric_text()             parse into list[Metric]
  -> _motor_computer.compute_pre_aggregation()
  |   +-- inject DP-level computed metrics (such as TPS) into the endpoint metrics list
  -> store into _last_collects

get_metrics("full")
  -> _aggregate_collects_by_instance()   INSTANCE-level aggregation
  -> _aggregate_metrics_all_instance()   SERVICE-level aggregation (with role filtering)
  -> post_process()                      histogram quantiles + ratio derivation
  -> _motor_computer.compute_post_aggregation()
  |   +-- append Service-level computed metrics (such as worker counts)
  -> _format_prometheus()              output the Prometheus text
```

### Five Aggregation Views

| View | `type=` parameter | Aggregation scope | Injected labels | Purpose |
|------|-------------|---------|---------|------|
| `full` | default | SERVICE (cluster-level) | — | Prometheus scraping |
| `instance` | `instance` | INSTANCE | `instance_id`, `role` | Single-instance troubleshooting |
| `role` | `role` | ROLE | `role` | Prefill vs Decode comparison |
| `dp` | `dp` | No aggregation (per-endpoint) | `dp_rank`, `role`, `instance_id`, `pod_ip` | Fine-grained troubleshooting |
| `node` | `node` | NODE | `pod_ip`, `role` | Node-level monitoring |

## Motor Computed Metric Design

### Design Motivation

`MetricsCollector` originally had two insertion points for Motor's own metrics:

1. `_append_coordinator_metrics()` — Service-level, appending worker counts after aggregation
2. A new need: DP-level counter rate metrics (TPS), injected before aggregation into the endpoint metrics list

To avoid scattered logic, a unified **Motor computed metric layer** (`MotorMetricComputer`) was abstracted, centrally managing the registration and computation of all Motor computed metrics.

### ComputedMetricDef — Computed Metric Definition

```python
@dataclass
class ComputedMetricDef:
    name: str                        # Metric name, e.g. "motor:generation_tokens_per_second"
    help: str                        # HELP text
    phase: str                       # "pre_aggregation" (DP-level) | "post_aggregation" (Service-level)
    compute_type: str                # "counter_rate" | "worker_count" | future extensions
    source_counters: list[str]       # Source vLLM counter names (required for counter_rate)
    role_filter: list[str] | None    # Optional: restrict roles, e.g. ["decode"] or None (all)
```

### MotorMetricComputer — Computation Engine

```python
class MotorMetricComputer:
    def __init__(self):
        self._dp_state: dict[tuple[str, int, str], dict] = {}  # DP-level counter rate state

    def compute_pre_aggregation(self, collects: dict) -> None:
        """DP-level metrics: injected into each endpoint's metrics list."""

    def compute_post_aggregation(self, aggregate: list[Metric],
                                  collects: dict, deploy_config) -> None:
        """Service-level metrics: appended to the aggregate list."""
```

Two-phase injection:

1. **`pre_aggregation`** (called after `_parse_metrics()` within `_collect_metrics()`): DP-level metrics are injected into each endpoint's `metrics` list, then naturally flow through the existing aggregation pipeline (DP -> Instance -> Service).
2. **`post_aggregation`** (called after aggregation within `_generate_full_metrics()`): Service-level metrics are appended directly to the final aggregate list.

### Built-in Computed Metric Registry

```python
_MOTOR_COMPUTED_METRICS: list[ComputedMetricDef] = [
    # -- DP-level: counter rate -> tokens-per-second --
    ComputedMetricDef(
        name="motor:prompt_tokens_per_second",
        help="Prompt tokens per second computed from vllm:prompt_tokens_total counter deltas",
        phase="pre_aggregation",
        compute_type="counter_rate",
        source_counters=["vllm:prompt_tokens_total"],
        role_filter=None,
    ),
    ComputedMetricDef(
        name="motor:generation_tokens_per_second",
        help="Generation tokens per second computed from vllm:generation_tokens_total counter deltas",
        phase="pre_aggregation",
        compute_type="counter_rate",
        source_counters=["vllm:generation_tokens_total"],
        role_filter=None,
    ),
    # -- Service-level: worker counts --
    ComputedMetricDef(
        name="motor:active_prefill_workers",
        phase="post_aggregation",
        compute_type="worker_count",
        role_filter=["prefill"],
    ),
    # ... others omitted, 6 in total
]
```

### Counter Rate Restart Tolerance Design

vLLM's Counter metrics (such as `generation_tokens_total`) are cumulative values since the engine process started and are not reset by `/metrics` requests. On an engine restart the Counter resets to zero; directly computing `delta(counter) / dt` yields a negative rate in the restart window.

Motor uses `(job_name, dp_rank)` as the stable identity (`job_name` survives restarts while `instance_id` changes after a restart), ensuring the effective counter's continuity through a baseline offset mechanism:

```text
Timeline:
  T0: job=decoder-0, dp_rank=0, ins_id=5, raw_counter=10000
      baseline=0, effective=10000, TPS=0 (first time, no history)

  T1: job=decoder-0, dp_rank=0, ins_id=5, raw_counter=11000
      effective=11000, dt=T1-T0, TPS=1000/dt OK

  [Engine restart]
  T2: job=decoder-0, dp_rank=0, ins_id=12, raw_counter=50
      restart detected (ins_id 12 != 5)
      baseline = 11000 (inherit the last effective)
      effective = 50 + 11000 = 11050
      dt = T2-T1, TPS = (11050-11000)/dt ~= 0 (no output during the restart gap) OK

  T3: job=decoder-0, dp_rank=0, ins_id=12, raw_counter=500
      effective = 500 + 11000 = 11500
      dt = T3-T2, TPS = (11500-11050)/dt = 450/dt OK
```

Restart detection has dual criteria:

- `instance_id` changed
- `raw_counter` significantly dropped (drop > 10%)

## How to Add a Custom Motor Computed Metric

### Scenario 1: Adding a DP-level counter rate metric

For example, adding a `motor:new_tokens_per_second` metric computing the rate from `vllm:new_tokens_total`.

**Step 1: Add the definition to the `_MOTOR_COMPUTED_METRICS` registry**

Edit `motor/coordinator/metrics/metric_computer.py`, adding to the `_MOTOR_COMPUTED_METRICS` list:

```python
ComputedMetricDef(
    name="motor:new_tokens_per_second",
    help="New tokens per second computed from vllm:new_tokens_total counter deltas",
    phase="pre_aggregation",
    compute_type="counter_rate",
    source_counters=["vllm:new_tokens_total"],
    role_filter=None,
),
```

**Step 2: Register the semantics in `metric_registry.py`**

Edit `motor/coordinator/metrics/metric_registry.py`, adding at the end of `_VLLM_METRIC_REGISTRY`:

```python
"motor:new_tokens_per_second": MetricSemanticConfig(
    semantic=MetricSemantic.METADATA_GAUGE,
),
```

**Done**. `compute_type="counter_rate"` is already implemented in `MotorMetricComputer._correct_cumulative_counters()`, with no extra code needed. The TPS metric is automatically injected into each endpoint's metrics list and output in all views through the aggregation pipeline.

Note: the source counter must also be added to `_CUMULATIVE_COUNTERS`, otherwise no restart compensation is done and the cumulative value regresses after an instance restart.

### Scenario 2: Adding a Service-level aggregated metric

For example, adding a `motor:decode_queue_depth` metric summing the total queued requests of decode instances.

**Step 1: Add the definition to the `_MOTOR_COMPUTED_METRICS` registry**

```python
ComputedMetricDef(
    name="motor:decode_queue_depth",
    help="Total requests waiting in decode queue",
    phase="post_aggregation",
    compute_type="gauge_sum_by_role",
    source_counters=["vllm:num_requests_waiting"],
    role_filter=["decode"],
),
```

**Step 2: Add the computation method in `MotorMetricComputer`**

Edit `motor/coordinator/metrics/metric_computer.py`, adding to the `MotorMetricComputer` class:

```python
def _compute_gauge_sum_by_role(
    self,
    aggregate: list[Metric],
    collects: dict[int, dict[str, Any]],
    defn: ComputedMetricDef,
) -> None:
    """Sums the specified gauge metric after role filtering."""
    total = 0.0
    for ins_data in collects.values():
        role = ins_data.get("role", "")
        if defn.role_filter and role not in defn.role_filter:
            continue
        for pod_info in ins_data.get("endpoints", {}).values():
            for m in pod_info.get("metrics", []):
                if m.name in defn.source_counters:
                    total += sum(m.value)
    aggregate.append(Metric(
        name=defn.name,
        help=defn.help,
        type=MetricType.GAUGE,
        label=[defn.name],
        value=[total],
    ))
```

**Step 3: Register the new compute_type in `compute_post_aggregation`**

```python
def compute_post_aggregation(self, aggregate, collects, deploy_config):
    for defn in _get_defs_by_phase("post_aggregation"):
        if defn.compute_type == "worker_count":
            self._compute_worker_counts(aggregate, collects, deploy_config)
        elif defn.compute_type == "gauge_sum_by_role":       # new
            self._compute_gauge_sum_by_role(aggregate, collects, defn)
```

**Step 4: Register the semantics** (same as Scenario 1 Step 2).

### Scenario 3: Adding a brand-new compute_type

If the existing `compute_type` values (`counter_rate` / `worker_count`) do not meet the need, add a completely new computation type:

1. Define a new `ComputedMetricDef` in `_MOTOR_COMPUTED_METRICS` with the new `compute_type` value.
2. Implement the corresponding `_compute_xxx()` method in `MotorMetricComputer`.
3. Add the dispatch for the new `compute_type` in `compute_pre_aggregation` or `compute_post_aggregation`.
4. Register the semantics in `metric_registry.py`.

**Core principle**: all changes are concentrated in `metric_computer.py` and `metric_registry.py`; `MetricsCollector` itself needs no modification.

## vLLM Metrics Reference

The vLLM engine exposes Prometheus-compatible metrics through the `/metrics` endpoint, using the `vllm:` prefix. The metrics fall into two major categories:

### Service-Level Metrics (Gauge / Counter)

| Metric | Type | Description |
|------|------|------|
| `vllm:num_requests_running` | Gauge | Currently running requests |
| `vllm:num_requests_waiting` | Gauge | Requests waiting for scheduling |
| `vllm:kv_cache_usage_perc` | Gauge | KV cache usage (0-1) |
| `vllm:gpu_cache_usage_perc` | Gauge | GPU cache usage |
| `vllm:prefix_cache_queries_total` | Counter | Prefix cache queries (cumulative) |
| `vllm:prefix_cache_hits_total` | Counter | Prefix cache hits (cumulative) |
| `vllm:prompt_tokens_total` | Counter | Total prompt tokens (cumulative) |
| `vllm:generation_tokens_total` | Counter | Total generated tokens (cumulative) |
| `vllm:request_success_total` | Counter | Completed requests (by `finished_reason` label) |

### Request-Level Metrics (Histogram)

| Metric | Description |
|------|------|
| `vllm:time_to_first_token_seconds` | Time to first token (TTFT) |
| `vllm:time_per_output_token_seconds` | Time per output token (TPOT) |
| `vllm:e2e_request_latency_seconds` | End-to-end request latency |
| `vllm:request_prefill_time_seconds` | Prefill duration |
| `vllm:request_decode_time_seconds` | Decode duration |
| `vllm:request_queue_time_seconds` | Queue wait time |
| `vllm:request_prompt_tokens` | Input token count distribution |
| `vllm:request_generation_tokens` | Generated token count distribution |

### Key Notes

- **All Counter metrics are cumulative values since the engine process started** and are not reset by `/metrics` requests. The only time a Counter resets to zero is an engine process restart.
- MindIE Motor **does no delta / rate computation** (except for Motor computed metrics); raw cumulative values are passed through. Rate computation should be done by downstream Prometheus through `rate()` PromQL.
- vLLM design document: `https://github.com/vllm-project/vllm/blob/main/docs/design/metrics.md`
- vLLM user documentation: `https://docs.vllm.ai/en/latest/usage/metrics/`

## Overall Data Flow Diagram

```text
                      +------------------------------+
                      |        Prometheus            |
                      |    scrape /metrics:1027      |
                      +--------------+---------------+
                                     |
                      +--------------v---------------+
                      |   ObservabilityServer        |
                      |   GET /metrics?type=full|... |
                      +--------------+---------------+
                                     |
                      +--------------v---------------+
                      |     MetricsCollector         |
                      |  +-------------------------+ |
                      |  |  _update_metrics_thread | |
                      |  |  (daemon, per reuse_time)| |
                      |  +-----------+-------------+ |
                      |              |               |
                      |  _collect_metrics()          |
                      |  +-- _fetch_instance_metrics  |--> Engine /metrics (HTTP)
                      |  +-- _parse_metrics           |
                      |  +-- computer.pre_aggregation |--> inject DP-level TPS
                      |              |               |
                      |  get_metrics("full")         |
                      |  +-- INSTANCE agg (sum)      |
                      |  +-- SERVICE agg (role filter)|
                      |  +-- post_process (quantiles) |
                      |  +-- computer.post_aggregation|--> append Worker counts
                      +------------------------------+
```
