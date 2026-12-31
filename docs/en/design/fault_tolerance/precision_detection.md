# Precision Detection

## Overview

Motor integrates the anomaly counting of the vLLM-Ascend Runtime Guard and passes the new results from the Decode side through as precision anomaly alarms. Whether the detector hits is decided by the engine. Motor reads the counts on `/metrics` and reports `alarm_id=0xFC001009` after confirming an increase.

> [!WARNING]
> The current precision anomaly detection may have false positives and false negatives, and the results serve only as troubleshooting clues: an alarm does not mean a confirmed precision anomaly, and no alarm does not mean the absence of one. Therefore, enabling the Controller's precision anomaly auto recovery is not recommended currently; keep `motor_controller_config.precision_auto_recovery_enabled=false`, confirm manually with the business output and logs before acting, to avoid a false positive automatically terminating a normal Decode instance.

| Item | Description |
|----|------|
| User guide | [Precision detection feature](../../../zh/user_guide/features/maintenance_testing_security/precision_detection.md) |
| Counting source | vLLM-Ascend Runtime Guard; `incident_type` distinguishes `token_repeat`, `logits_finite`, and `spec_acceptance` |
| Consumption and reporting | `motor/coordinator/metrics/runtime_guard_pipeline.py` |
| Alarm payload | `motor/common/alarm/precision_issue_alarm.py` |
| Active state | The precision alarm state on the Scheduler, keyed by `(None, decode_instance_id)` |
| Auto recovery | `motor/controller/core/recovery_service.py` |

## Pipeline

```text
Decode engine Runtime Guard
  -> endpoint /metrics counts
  -> MetricsCollector scrape
  -> RuntimeGuardPipeline confirms an increase
  -> reports the Precision Anomaly Alarm
  -> Controller decides whether to terminate that Decode per precision_auto_recovery_enabled
```

This processing is attached as soon as the observability process starts. The detector is off by default; without counts, no alarm is raised. This pipeline does not modify user requests, does not go through the software fault entry, and does not perform DP scale-in.

On an increase, the Coordinator probes that Decode endpoint once and writes the failure count into the alarm's additional information. The probe does not decide whether to report. The Prefill is chosen by the current scheduling and is not written into the alarm.

## Alarm and Clearing

**Alarm**

The alarm is attributed to the Decode instance. `p_instance_id` is empty. The additional information includes `abnormal_ports` after the existing counting fields.

Active alarms are not raised repeatedly. Currently, after each endpoint has no new counts for `precision_clear_threshold` (default 10) consecutive scrapes, the clear is reported with the original MOI. When a known endpoint disappears from the scrape list, the instance is not marked as normal.

`precision_auto_recovery_enabled` is off by default. Since the current detection may have false positives and false negatives, enabling it is not recommended; keep it `false` and confirm manually after receiving an alarm. If enabled, the Controller terminates the Decode instance in the alarm; a false positive may terminate a normal instance. On a successful termination, the alarm is cleared and the Coordinator is notified to delete the active state.

**Clear**

The clear record uses the same MOI as the raise: `service name=Coordinator, service ip=<POD_IP>, instanceId=<Decode instance ID>`.

| Path | Behavior |
|------|------|
| No new counts consecutively | The Coordinator reports CLEAR |
| Auto recovery succeeds | The Controller clears after terminating Decode and notifies the Coordinator |
| External precision recovery | Reuses the Controller's existing recovery interface; this alarm's Prefill is empty |
