# K8s Metrics Collection and HPA Integration Examples

The Coordinator Observability process exposes the Prometheus-format `/metrics` on port **1027** (in K8s, through the obs Service
`mindie-motor-coordinator-obs-<infer_service_set_name>-0-coordinator`, default NodePort 31017).
In the RBG deployment form, the obs Service is named `mindie-motor-coordinator-obs-{logical_service_name}-0-coordinator`,
with the same naming rule; its Service metadata keeps `app: mindie-motor-coordinator` for the existing ServiceMonitor selection.
You can append `rbg.workloads.x-k8s.io/group-name: <rbg_name>` in `spec.selector.matchLabels`,
with the value being the actual RBG name; when `rbg_config.name` is omitted, it follows `logical_service_name`, whose default is `vllm`.
The namespace matches `job_id`.
This directory provides the collection integration artifacts for K8s environments; for the docker-compose local reference stack, see the parent directory `stack/`.

## Form 1: Prometheus Operator (ServiceMonitor)

Before applying `servicemonitor.yaml`, verify the namespace, Service label selector, and the Prometheus CR's
`serviceMonitorSelector` per the file header comments. Metric names with colons (`vllm:`/`motor:`) require Prometheus >= 3.0
and `metricNameValidationScheme: UTF8` on the Prometheus CR; the colon-free aliases of the HPA contract metrics are unaffected.

## Form 2: Bare Prometheus (scrape annotations)

Without the Prometheus Operator, add scrape annotations to the obs Service (equivalent to the ServiceMonitor above),
and make sure the Prometheus `kubernetes_sd_configs` enables `role: endpoints` (or `role: service`) scraping:

```yaml
metadata:
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "1027"
    prometheus.io/path: "/metrics"
```

The equivalent static scrape configuration can reference the `motor-coordinator*` jobs in `../stack/prometheus/prometheus.yml`
(`metrics_path: /metrics`, supporting `?type=role&role=prefill|decode` for per-role views).
Bare Prometheus likewise needs `metric_name_validation_scheme: utf8` to scrape metric names with colons.

## External Metrics Adaptor Integration (HPA Contract Metrics)

The HPA consumes the Coordinator `/metrics` through the External Metrics Adaptor; for the Adaptor deployment and HPA configuration, see
`docs/en/user_guide/features/scaling_deployment/auto_scaling.md`. Motor exposes **colon-free aliases** (`:` -> `_`) for the following contract metrics in `/metrics`,
as the stable External Metrics contract:

| Alias metric | Semantics | Purpose |
|---------|------|------|
| `motor_prefill_utilization` | Prefill demand/supply utilization | HPA target (rho, default 0.8) |
| `motor_decode_utilization` | Decode demand/supply utilization | HPA target (rho, default 0.8) |
| `motor_prefill_replicas_required` | Required Prefill instance count | External controller reads the target instance count |
| `motor_decode_replicas_required` | Required Decode instance count (max of dual constraints) | External controller reads the target instance count |
| `motor_request_rate` | Coordinator entry RPS | Scaling by request rate |
| `motor_pd_ratio_current` | Current active P/D instance ratio | PD ratio observation |
| `motor_pd_ratio_suggested` | Suggested P/D ratio (ratio of required instance counts, smoothed) | External controller converges the PD ratio |
| `vllm_request_prefill_time_seconds` | Prefill latency quantiles and derived | Prefill-side SLA observation |

Integration guidance:

- On the Adaptor side, map the alias metrics to External Metrics (keeping the `[a-z0-9_]` naming convention; use the aliases directly);
  after deployment, verify with `kubectl get --raw /apis/external.metrics.k8s.io/v1beta1 | grep motor_`.
- The Coordinator metrics refresh at the collection period (default 3s) and fluctuate; smooth them with Prometheus recording rules
  (such as `avg_over_time(motor_prefill_utilization[1m])`) before the Adaptor/HPA consumes them,
  to avoid HPA jitter.
- `motor_pd_ratio_suggested` is only a suggestion signal; the execution (changing each role's replicas in the InferServiceSet) is done by an external controller,
  with an execution period >= 5min and a cooldown constraint recommended; multi_deployment mode has no Infer Operator and does not support the HPA path.
- In the RBG deployment form, the HPA's `scaleTargetRef` is `RoleBasedGroupScalingAdapter/{rbg_name}-{role}`; the external metric
  selector must carry `kubernetes_namespace={job_id}` and
  `infer_huawei_com_inferservice_name={logical_service_name}-0`, and the metric labels in Prometheus/Adaptor must match them.
  The HPA adjusts the full instance count; close the corresponding HPA/Adapter before manual scaling. For the enabling, keeping, and disabling steps, see
  the [RBG scaling description](../../../deployer/lib/rbg/README_en.md#scaling).
