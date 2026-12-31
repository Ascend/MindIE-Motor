# MindIE Motor Rate Limiting Configuration Example

This example shows two rate limiting methods for the Coordinator's inference interfaces: **simple** (a global token bucket) and **olc** (per-path quota/concurrency control), with a configuration self-check script.

## Comparison of the Two Methods

| Dimension | simple | olc |
|------|--------|-----|
| Granularity | Global (`scope=global`), with **one token bucket per inference worker process** (each constructs its own `SimpleRateLimiter` inside `run_inference_worker_proc`) | Per path/tag dimension separately |
| Rate limiting semantics | Token bucket: `max_requests` / `window_size`; **the total service throughput is about `max_requests x num_workers`** (`num_workers` defaults to 4, consistent with the official document `docs/en/user_guide/features/fault_tolerance/rate_limiting.md`); do not estimate by a single bucket's value in capacity planning | `quota` (time-window quota) + `concurrent` (concurrency cap) |
| Configuration location | The `rate_limit_config` section of `user_config.json` | A standalone rule directory (`olc_config_path` points to a **directory** that must contain `overload-config.properties` and the rule JSON it specifies) |
| Extra dependency | None | Requires the `olc` package (falls back to simple automatically when not installed) |
| Applicable scenarios | Simple overall overload protection | Different interfaces need different rate limiting policies (for example, completions and /v1/models separated) |

## simple: Global Rate Limiting

`config/simple_user_config.json`:

```json
{
  "motor_coordinator_config": {
    "rate_limit_config": {
      "enable_rate_limit": true,
      "provider": "simple",
      "max_requests": 1000,
      "window_size": 60,
      ...
    }
  }
}
```

**Parameter description:**

| Parameter | Description | Default |
|------|------|--------|
| `enable_rate_limit` | The master rate limiting switch | `false` |
| `provider` | `simple` or `olc` | `simple` |
| `max_requests` | The maximum number of requests in the time window (the bucket capacity); **one bucket per worker, total throughput about `max_requests x num_workers`** | `1000` |
| `window_size` | The time window size in seconds; the refill rate = `max_requests / window_size` | `60` |
| `scope` | The rate limiting scope (the current implementation is `global`) | `global` |
| `skip_paths` | Paths not subject to rate limiting, **prefix matching**; explicit configuration replaces the default list wholesale (keep the probe paths yourself) | `/liveness`, `/readiness`, `/metrics`, etc. |
| `error_message` | The `message` field of the rejection response JSON when rate limiting triggers | `too many requests, please try again later` |
| `error_status_code` | The HTTP status code when rate limiting triggers; the startup validation range is `[100, 599]` (usually 429) | `429` |
| `max_request_body_size` | The request body size cap (MB); `<=0` means unlimited | `0` |
| `priority_reserve_ratio` | The ratio of bucket capacity reserved for high-priority requests (Agent Hint `priority >= priority_admission_level`), in `[0, 0.9]` (consistent with the startup validation; `> 0.9` is rejected by `CoordinatorConfig.validate_config()`); `0` means no reservation | `0.0` |

## olc: Per-Path Rate Limiting

`config/olc/` contains two files:

- `overload-config.properties` — the OLC middleware initialization entry: `olc.sdk.domain=coordinator`, `olc.sdk.switch=on`, `olc.stub.jsonfile.name=olc.json` (OLC loads only the rule file specified by the properties, **not all `.json` in the directory**);
- `olc.json` — three rules: completions/chat quota (1000 requests/60 seconds), completions/chat concurrency cap (50), and models/responses quota (200 requests/60 seconds).

> [!NOTE] Note
> `/v1/metaserver` is provided by the separate metaserver app (`create_metaserver_app()`); the rate limiting middleware is mounted only on the inference app and **does not apply to the metaserver paths**, so the example rules use real inference-plane paths (`/v1/models`, `/v1/responses`).

Point `user_config.json` to the **directory containing the rule files**:

```json
{
  "version": "v2.0",
  "motor_coordinator_config": {
    "rate_limit_config": {
      "enable_rate_limit": true,
      "provider": "olc",
      "olc_config_path": "examples/features/rate_limiting/config/olc"
    }
  }
}
```

> [!NOTE] Note
>
> - `olc_config_path` must be an existing **directory** containing `overload-config.properties` and the rule JSON specified by its `olc.stub.jsonfile.name`; OLC initialization fails and falls back to simple when either is missing (the three path rules will not take effect).
> - `olc_config_path` resolves relative paths against the service's **startup directory**; absolute paths are recommended, or start from the repository root.
> - When `provider` is `olc` but `olc_config_path` is empty or nonexistent, the configuration validation errors directly (see the validation logic in `motor/config/coordinator.py`).
> - When the `olc` dependency package is missing, the service falls back to simple rate limiting automatically and logs a warning.
> - Rules match requests by `group.tags` (labels such as `URL`/`Method`/`IP`); `flowControlMode` supports `quota` (needs `timeUnit`/`timeInterval`), `concurrent`, `qps`, and `response_quota`.
> - When the same URL hits multiple rules (as in the example, where completions/chat has both `quota` and `concurrent` rules), how the rules arbitrate is determined by the `olc` package itself. This repository only hands the rule files to `olc`, **contains no `olc` source, and cannot verify here whether they "stack" or "pick one"**; the example therefore sets the rules of the same URL to the **same `priority`**, avoiding the definite rule-loss case of "a lower priority is shadowed by a higher one". Before going live, use the rejection thresholds from actual load tests, and do not infer the multi-rule combination behavior from this document.

## Verify the Configuration

Without starting the service, do a static pre-check of the configuration (`--simple-json` checks the structure/values of the simple configuration and the token bucket derivation; `--olc-dir` checks the structure/values of the olc rule files; the latter does not parse the olc scenario's `user_config`):

```bash
python verify_config.py
# Or specify custom paths
python verify_config.py --simple-json /path/to/user_config.json --olc-dir /path/to/olc_dir
```

The script performs two kinds of checks:

1. **simple**: the JSON loads as a `RateLimitConfig`; the parameter ranges are legal (status code, priority reserve ratio, etc.); the token bucket parameters derive correctly (`capacity == max_requests`, `refill_rate == max_requests / window_size`); and the bare `TokenBucket` behavior is verified — rejections once the bucket budget is exhausted, and passes restored as it refills over time.
2. **olc**: `olc_config_path` is a directory containing `overload-config.properties`; the rule file pointed to by `olc.stub.jsonfile.name` exists; `olc.sdk.domain` matches the rule file's `domain`; each rule's group/flow structure, tags, `flowControlMode` values, and quota parameters are all legal; and the priorities are consistent across rules for the same URL. **These are static structural checks**, not equivalent to verifying the actual runtime arbitration of `olc`.

Both configuration paths can be replaced with `--simple-json` / `--olc-dir`, for re-checking your own configuration.

## Relationship with the overload_control Example

`examples/features/http/overload_control/` is the minimal sample of the olc method; this example adds the complete parameter description of the simple method, the comparison of both methods, and the configuration self-check script. The two share the same configuration format and can be cross-referenced.
