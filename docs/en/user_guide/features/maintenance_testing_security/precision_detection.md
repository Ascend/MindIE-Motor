# Precision Detection Feature

## Feature Introduction

Precision detection detects runtime anomalies during Decode inference and reports the results as precision anomaly alarms. Detection is performed by vLLM-Ascend Runtime Guard. Motor neither implements the detection algorithm nor modifies user requests. The Coordinator reads the Decode endpoint's `/metrics`; when the count increases, it forwards and reports a `Precision Anomaly Alarm`, whose alarm ID is `0xFC001009`.

> [!WARNING]
> Current precision anomaly detection may produce false positives and false negatives, and the detection result serves only as a troubleshooting clue: an alarm does not mean a precision anomaly has been confirmed, and the absence of an alarm does not mean there is no precision anomaly. Therefore, enabling Controller precision anomaly automatic recovery is currently not recommended; keep `motor_controller_config.precision_auto_recovery_enabled=false` and handle the issue only after manually confirming it against business output and logs, so that false positives do not cause normal Decode instances to be automatically terminated.

This feature has no separate master switch. All three detectors are disabled by default and must be enabled by name in the Decode engine configuration. At startup, the Coordinator reads the same configuration and processes Runtime Guard metrics only when at least one Decode detector is enabled; when all are disabled or none are configured, it does not process them. Normal metric collection is unaffected.

### Working Principle

1. The Decode engine runs the enabled detectors according to `additional_config.runtime_config.detector.<name>`. On a hit, the engine writes the anomaly count for the corresponding `incident_type` to `/metrics`.
2. The Coordinator observability process scrapes the Decode endpoint at the metric collection interval. After 10 consecutive readable scrapes, it performs a window evaluation. An increase in the count relative to the last confirmed value is treated as a new increment; seeing a positive value for the first time also counts as a new increment.
3. When a new increment occurs, the Coordinator performs a probe against the Decode endpoint and writes the number of failures into the alarm's additional information. The probe does not determine whether an alarm is reported.
4. The Coordinator reports the precision anomaly alarm. The alarm belongs to that Decode instance, and `p_instance_id` is empty. `abnormal_ports` in the additional information lists the service ports with new increments in this round, and `precision_issue_count` is the count increment for this round.
5. The alarm is not reported again while it is already active. When all endpoints have had no new increments for `precision_clear_threshold` consecutive rounds, a clear is reported.
6. When `precision_auto_recovery_enabled` is `true`, the Controller terminates the Decode instance in the alarm. This switch defaults to `false`; when disabled, only the alarm is retained.

Prefill can carry the same detector configuration. This feature only consumes Decode counts.

### Constraints and Limitations

| Constraint dimension | Requirement |
|----------|------|
| Hardware | <ul><li>Atlas 800I A2</li><li>Atlas 800I A3 super-node server</li><li>Ascend 950PR products</li></ul> |
| Deployment scenario | Decode instances managed by the Coordinator. Directly connected engines do not go through this feature. |
| Engine | vLLM, with vLLM-Ascend including Runtime Guard installed. The detector configuration is written in `motor_engine_decode_config.engine_config.additional_config`; after modification, restart Decode and Coordinator for it to take effect. |
| Alarm granularity | Decode instance. Ports are written only in the additional information, to locate the endpoint. |
| Recovery | Current detection may produce false positives and false negatives, so enabling Controller precision anomaly automatic recovery is not recommended; keep `precision_auto_recovery_enabled=false`. When enabled, only the Decode instance in the alarm is terminated: Prefill is not terminated, a single DP is not scaled down, and the software fault path is not used. |
| Other limitations | <ul><li>When a scrape fails, the text cannot be parsed, or the count is invalid, that attempt is not counted toward the 10-round window, and the existing baseline is retained.</li><li>When a page contains no Runtime Guard counts at all, it cannot be treated as normal; the baseline is cleared.</li><li>An endpoint that was seen before but has disappeared in this round blocks clearing.</li><li>After changing the detector configuration, restart the corresponding Decode and Coordinator. After changing `precision_clear_threshold` or `probe_timeout_seconds`, restart the Coordinator.</li></ul> |

## Feature Usage

### Usage Scenarios

| Dimension | Description |
|------|------|
| Deployment form | PD disaggregation and other deployments in which the Coordinator scrapes Decode `/metrics`. |
| Detection target | Runtime Guard anomaly counts exported by the Decode engine. |
| Detection granularity | Decode instance. New increments from multiple endpoints on the same instance are written into `abnormal_ports` of the same alarm. |
| Anomaly types | `token_repeat`, `logits_finite`, `spec_acceptance`. Only detectors with `enabled=true` in the configuration are enabled. |
| Handling method | The Coordinator reports the alarm, and the issue is handled only after manual confirmation against business output and logs. Enabling Controller precision anomaly automatic recovery is currently not recommended. |

### Environment Preparation

- The inference service is deployed by Motor, Decode uses vLLM, and the vLLM-Ascend in the image or environment includes Runtime Guard.
- The Coordinator uses the same configuration file that contains the Decode detector configuration, and the observability process has been started and can access the Decode endpoint's `/metrics`.
- Controller precision anomaly automatic recovery should be kept disabled (`precision_auto_recovery_enabled=false`), and alarms should be confirmed manually when received.

### Usage Examples

Detectors are written in the Decode engine configuration, not in `precision_detection_config`. The three detectors are independent of each other, and detectors that are not specified remain disabled. After modification, restart Decode and Coordinator.

```json
{
  "motor_engine_decode_config": {
    "engine_config": {
      "additional_config": {
        "runtime_config": {
          "detector": {
            "token_repeat": { "enabled": true },
            "logits_finite": { "enabled": false },
            "spec_acceptance": { "enabled": false }
          }
        }
      }
    }
  }
}
```

When only one of them is enabled, you can specify only that detector. When the other fields are omitted, the default values in the following tables are used.

#### token_repeat

Checks whether output tokens repeatedly appear within a sliding window. The `incident_type` is `token_repeat`.

| Parameter | Type | Default value | Description |
|--------|------|--------|------|
| enabled | bool | false | Whether to enable this detector. |
| window | int | 32 | Sliding window length, minimum 1. |
| repeat_sum_threshold | int | 64 | When the sum of repeat scores within the window exceeds this value, it is recorded as one limit breach; minimum 0. |
| min_tokens | int | 32 | Alarms are allowed only after at least this many content tokens have accumulated. `0` means no such warm-up period. |
| consecutive_hits | int | 1 | Number of consecutive limit breaches required before reporting, minimum 1. |
| ignore_token_ids | int array | `[]` | These token IDs are not counted in the window. |

#### logits_finite

Checks whether NaN or Inf appears in the logits before sampling. The `incident_type` is `logits_finite`.

| Parameter | Type | Default value | Description |
|--------|------|--------|------|
| enabled | bool | false | Whether to enable this detector. |
| item_sync | bool | false | `false`: read the finiteness result asynchronously. `true`: read it synchronously before sampling, so the result corresponds to the logits before grammar processing, at a higher synchronization overhead. |

#### spec_acceptance

Checks whether the acceptance rate and acceptance length of speculative decoding deviate from the configured ranges. When speculative decoding is not enabled, enabling this detector will not produce valid counts. The `incident_type` is `spec_acceptance`.

| Parameter | Type | Default value | Description |
|--------|------|--------|------|
| enabled | bool | false | Whether to enable this detector. |
| window | int | 10 | Sliding window length, minimum 1. |
| low_threshold | float | 0.3 | Lower bound of the acceptance rate, in the range 0 to 1. |
| len_low_threshold | float | 1.4 | Length ratio used when the acceptance rate is low, minimum 0. |
| high_threshold | float | 0.96 | Upper bound of the acceptance rate, in the range 0 to 1. |
| len_high_threshold | float | 2.8 | Length ratio used when the acceptance rate is high, minimum 0. |

When all three detectors are enabled at the same time and the default thresholds are changed, the configuration can be written as follows:

```json
{
  "motor_engine_decode_config": {
    "engine_config": {
      "additional_config": {
        "runtime_config": {
          "detector": {
            "token_repeat": {
              "enabled": true,
              "window": 32,
              "repeat_sum_threshold": 64,
              "min_tokens": 32,
              "consecutive_hits": 1,
              "ignore_token_ids": []
            },
            "logits_finite": {
              "enabled": true,
              "item_sync": false
            },
            "spec_acceptance": {
              "enabled": true,
              "window": 10,
              "low_threshold": 0.3,
              "len_low_threshold": 1.4,
              "high_threshold": 0.96,
              "len_high_threshold": 2.8
            }
          }
        }
      }
    }
  }
}
```

The Coordinator side retains only the clear threshold and the probe timeout. When omitted, 10 rounds and 600 seconds are used respectively. `precision_check_enabled` does not control this feature.

```json
{
  "motor_coordinator_config": {
    "precision_detection_config": {
      "precision_clear_threshold": 10,
      "probe_timeout_seconds": 600.0
    }
  }
}
```

| Parameter | Type | Default value | Description |
|--------|------|--------|------|
| precision_clear_threshold | int | 10 | While an alarm is active, a clear is reported after all endpoints have had no new increments for this many consecutive rounds. |
| probe_timeout_seconds | float | 600.0 | Timeout for a single probe, in seconds. A probe always makes exactly one attempt. |

Because current detection may produce false positives and false negatives, enabling Controller precision anomaly automatic recovery is not recommended. Keep `precision_auto_recovery_enabled=false` as in the following example; when the field is omitted, the default is also `false`, and the Controller does not automatically terminate the Decode instance upon receiving a precision alarm.

```json
{
  "motor_controller_config": {
    "precision_auto_recovery_enabled": false
  }
}
```

| Parameter | Type | Default value | Description |
|--------|------|--------|------|
| precision_auto_recovery_enabled | bool | false | Whether to terminate the Decode instance in the alarm upon receiving `0xFC001009`. Because current detection may produce false positives and false negatives, enabling this is not recommended; keep it `false`. |

>[!NOTE] Note
>The detector switches are in the engine configuration, alarm clearing is in the Coordinator, and automatic termination is in the Controller. The three are independent. When only detectors are enabled, an increase in the count triggers an alarm; the Controller terminates Decode only when automatic recovery is also enabled.

### Viewing Alarms

The alarm name is `Precision Anomaly Alarm`. Use `instanceId` to locate the Decode instance and `abnormal_ports` in the additional information to locate the endpoint.

Clear records use the same MOI as the raise. The MOI has the form `service name=Coordinator, service ip=<POD_IP>, instanceId=<Decode instance ID>`.

### Verifying the Feature

There is no need to inspect Decode startup parameters or directly access the Decode `/metrics`. After confirming that the configuration has been written to `user_config.json` and the corresponding restarts have been completed, simply check the INFO logs of the Coordinator observability process and the precision anomaly alarms.

The log prefix is `[PrecisionDetection]`. Seeing only `schedule` or `ingest` indicates only that the Coordinator is consuming the scrape results for that Decode; it does not indicate that the detectors are enabled.

| Log | Meaning |
|------|------|
| `[PrecisionDetection] schedule instance=%s endpoints=%d missing=%d` | The metrics thread has handed this round of scrapes for the Decode to detection. `missing` greater than 0 indicates that text was not scraped for some endpoint. |
| `[PrecisionDetection] ingest instance=%s model=%s endpoints=%d missing=%d` | Detection processing has started. |
| `[PrecisionDetection] collecting instance=%s endpoint=%s port=%s progress=%d/%d` | Fewer than 10 readable scrapes have been collected, so no window evaluation has been performed yet. |
| `[PrecisionDetection] window instance=%s endpoint=%s port=%s no runtime guard series` | The text is readable, but there are no detector counts. The detectors in the configuration are not enabled, or the engine is not exporting counts. |
| `[PrecisionDetection] window instance=%s endpoint=%s port=%s delta=%s samples=%s generation_reset=%s` | This window has been evaluated. `delta=0` means no new increment; `delta` greater than 0 means there is a new increment. `samples` takes the form `token_repeat=1` to identify which detector was involved. |
| `[PrecisionDetection] raise reported instance=%s ok=%s auto_recovery_cleared=%s` | The alarm has been submitted. `ok=True` means the peer returned success, or reporting was skipped this time according to the configuration. |

When the detectors are enabled and there is no new increment in this window, you should see a `window` log with `delta=0`. If `no runtime guard series` persists, go back to `user_config.json` to check the `enabled` setting of the corresponding detector and confirm that Decode was restarted with this configuration.

## Tuning Recommendations

Detection thresholds are adjusted per detector on the engine side. The Coordinator cannot change the detection rules through `precision_detection_config`.

| Key parameter | Recommendation | Description |
|----------|------|------|
| Which detectors to enable | Start by enabling only the one needed for business confirmation | All three detectors feed into the same alarm. When several are enabled at once, the alarm's additional information does not distinguish their types; check which name appears in `samples` in the Coordinator's `window` log. |
| token_repeat | Start with the default window of 32, threshold of 64, and `min_tokens` of 32 | Increasing `repeat_sum_threshold` or `min_tokens` reduces hits on short outputs; lowering them makes counts accumulate faster. `ignore_token_ids` excludes only tokens that are explicitly not meant to be judged. |
| logits_finite | Start by keeping `item_sync=false` | Change it to `true` only when the result needs to correspond to the logits before grammar processing. The synchronous read occurs before sampling. |
| spec_acceptance | Enable only when speculative decoding is already enabled | Start with the default acceptance rate range of 0.3 to 0.96. Without speculative decoding, there are no valid samples. |
| precision_clear_threshold | Start with the default 10 | Lowering it clears active alarms faster. Scrape failures or disappearing endpoints do not advance clearing. |
| probe_timeout_seconds | Start with the default 600 seconds | This is the probe timeout, not the user request timeout. If it is lower than the model's normal generation time, the probe is counted as a failure, and the alarm is still reported. |

The metric collection interval is determined by `prometheus_metrics_config.reuse_time`, defaulting to 3 seconds. The window is fixed at 10 readable scrapes and is not part of the precision detection configuration.

## FAQs

### No Precision Alarm After Enabling the Configuration

**Problem Description**

The detector configuration has been written to Decode and business requests are normal, but no `0xFC001009` is received.

**Cause Analysis**

The corresponding detector in `user_config.json` is still `enabled=false`, or the engine is not exporting detection counts. Motor does not report an alarm when there are no counts, nor when the count has not increased.

**Solution Steps**

Check the Coordinator logs. If `no runtime guard series` appears, check the detector's `enabled` setting in `user_config.json` and confirm that Decode was restarted with this configuration. If `window` appears with `delta=0`, the pipeline is already active and there is simply no new increment in this window.

### Logs Stuck at collecting

**Problem Description**

The Coordinator log repeatedly shows `[PrecisionDetection] collecting`, with no `window`.

**Cause Analysis**

Fewer than 10 readable scrapes have been collected for that endpoint. Scrapes that are empty or whose text cannot be parsed do not count toward the progress.

**Solution Steps**

Check the `progress` in the same log. If `scrape empty` also appears, or if `missing` in `schedule` or `ingest` is greater than 0, the Coordinator has not scraped the metric text for that endpoint; restore metric collection first rather than inspecting startup parameters on Decode.

### Alarm Reported but Instance Not Terminated

**Problem Description**

A precision alarm has been seen, but the Decode instance is still running.

**Cause Analysis**

`precision_auto_recovery_enabled` is `false` or not configured. When disabled, the Controller only retains the alarm.

**Solution Steps**

With `precision_auto_recovery_enabled=false`, this is expected behavior. Because current detection may produce false positives and false negatives, enabling automatic recovery for this is not recommended; confirm the anomaly manually against business output and logs before handling it.

### Automatic Recovery Did Not Terminate Prefill

**Problem Description**

After enabling automatic recovery, only Decode is seen being terminated.

**Cause Analysis**

The `p_instance_id` of this alarm is empty. Automatic recovery terminates only Decode, according to the alarm content.

**Solution Steps**

This is the current behavior. Prefill is not terminated due to this precision alarm.

### No Counts from Speculative Decoding Detection

**Problem Description**

`spec_acceptance.enabled` is set to `true` in `user_config.json`, but no increase in `spec_acceptance` counts appears in the Coordinator's `window` log.

**Cause Analysis**

This detector relies on acceptance rate samples produced by speculative decoding. Without speculative decoding, there are no valid samples. If the log shows `no runtime guard series`, the detector configuration has not taken effect.

**Solution Steps**

In `user_config.json`, confirm that Decode has speculative decoding enabled and has been restarted with this configuration. Do not enable this item when speculative decoding is not in use. Do not verify through Decode startup parameters.
