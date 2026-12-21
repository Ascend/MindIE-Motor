# Dynamic Bucket Scheduling

## Feature Introduction

**Dynamic bucket scheduling dynamically selects the target bucket based on the real number of input tokens of a request and the load within the buckets, and supports independent configuration of Prefill / Union and Decode scheduling policies. In Decode scenarios, it can be used to optimize TPOT and output throughput for workloads with mixed long and short requests; the performance benefit for Prefill / Union needs to be verified separately.**

Dynamic bucket scheduling (`dynamic_bucket`) stably divides the **instances** of the selected role into multiple sequence-length buckets, and all endpoints under an instance follow the bucket to which that instance belongs. Buckets are defined by `dynamic_bucket_boundaries`, and the number of buckets equals the number of boundaries plus one. The default boundary is `[32768]`, that is, the two buckets `0-32K` and `32K+`. When multiple boundaries are configured, this can be extended to any number of buckets, for example `0-32K`, `32K-64K`, `64K-128K`, and `128K+`.

During scheduling, the target bucket is selected based on both the number of input tokens of the request and the real-time load of adjacent buckets, and finally the endpoint with the lowest load within the bucket is selected. This policy applies to scenarios with mixed long and short requests where different sequence lengths have an obvious impact on TPOT (Attention duration grows linearly with sequence length). Its goal is to retain the benefit of length isolation while allowing requests to be dynamically migrated to adjacent buckets when the load difference is large, avoiding hotspots caused by fixed bucketing. The algorithm is designed to reduce TPOT and improve Decode output throughput.

This policy does not depend on the KV Conductor:

- Prefill / Union is enabled through `prefill_scheduler_type=dynamic_bucket`; Decode is enabled independently through `decode_scheduler_type=dynamic_bucket`.
- Encode continues to use `prefill_scheduler_type` and falls back to `load_balance` when it is configured as `dynamic_bucket`.
- When the valid token count of a request cannot be computed, the policy falls back to `load_balance`; when load balancing cannot select an endpoint either, it falls back to round robin.

### How It Works

A single dynamic bucket scheduling decision executes the following steps in order:

1. Obtain the request length. The token IDs already present on the request are reused first; otherwise the model tokenizer processes `messages` or `prompt`, and the result is cached on the request.
2. Sort the instances by `instance_id` and assign the **entire instance** to a bucket according to the configuration. All endpoints under that instance follow the same bucket, preventing the same MoE/DP group from spanning long and short buckets.
3. Compute the average `active_tokens` of the endpoints in each bucket separately.
4. Obtain the initial bucket from the bucket boundaries, then decide whether to switch to an adjacent bucket based on the length factor and the load factor.
5. Select the endpoint with the smallest `active_tokens` in the target bucket; if the target bucket is empty, try the nearest bucket.
6. The Worker passes all candidate endpoints in the target bucket to the CAS allocation path. When the workload view changes, the CAS slow path re-selects within the same bucket using the latest load, avoiding hotspots caused by a stale snapshot.

After a successful allocation, the number of input tokens of the request is used as the `active_tokens` increment of the request; the actually committed workload is released when the request ends. `get_request_token_length` reuses the existing token IDs first and otherwise calls the tokenizer to obtain the token count, for use in bucket selection and accounting. Dynamic bucket scheduling measures the load of the selected role by the number of input tokens, which differs from the existing `load_balance` accounting by request body length `req_info.req_len`.

#### Prefill / Union Configuration and Call Chain

`SchedulerConfig` stores the policies for Prefill / Union and Decode separately, and `type_for_role` resolves the current role for the Worker. As long as dynamic bucket scheduling is enabled on either side, the configuration loader completes the model path from the engine configuration, and `TokenizerManager` loads the tokenizer at startup; enabling KV events or configuring the KV Conductor service is not required.

The request processing order is as follows: Router creates `RequestInfo` → `AsyncSchedulerClient` filters the available instances for the current role → `DynamicBucketPolicy` selects a bucket based on the real token count and load → shared-memory CAS commits the allocation → the workload is released when the request ends. Prefill / Union reuses the existing bucketing algorithm and CAS ledger, without adding mutable shared state across Workers; both sides share the bucketing parameters, and candidate endpoints and loads are obtained independently for the current role. Decode can keep `load_balance` or enable bucketing separately.

Encode continues to use load balancing and reuses the existing multimodal workload estimation and accounting. When the token count is unavailable, a warning is logged and the policy falls back to load balancing, after which it can still fall back to round robin; instance filtering, circuit breaker, same-bucket CAS conflict re-selection, and release on completion continue to follow the existing scheduling flow. This feature is not enabled by default.

#### Instance Bucketing Rules

Request lengths are divided into bucket intervals according to `dynamic_bucket_boundaries`; instances (rather than individual endpoints) are then assigned to these buckets:

- Boundaries must be strictly increasing positive integers that represent the **upper bound of the closed interval** of each bounded bucket. For example, `[32768, 65536, 131072]` is divided into four buckets: `[0, 32768]`, `(32768, 65536]`, `(65536, 131072]`, and `(131072, +∞)`; the last bucket has no upper bound. When only one element is configured (such as the default `[32768]`), there are two buckets.
- `dynamic_bucket_counts` corresponds to the buckets one-to-one, and its length must equal the number of buckets. When all elements are `0` or the parameter is not configured, instances are evenly distributed across the buckets, with the remainder assigned preferentially to later buckets (in the two-bucket case, the long bucket, preserving the original scheme of `short bucket = ⌊N/2⌋`); when the sum of the elements exactly equals the number of instances `N` and every element is greater than `0`, instances are allocated according to the exact counts; otherwise, a proportional quota is calculated from the total number of instances, rounded down, and the remaining instances are allocated in descending order of the decimal remainder (equal remainders are assigned preferentially to later buckets). The lower bound is filled from buckets that can give up instances only when an empty bucket occurs. When `N` is not less than the number of buckets, each bucket is guaranteed to have at least one instance; when `N` is less than the number of buckets, the first `N` buckets are filled in bucket order, the rest are empty, and nearest-bucket fallback is used. All endpoints of the same instance must be in the same bucket.
- `dynamic_bucket_medians` corresponds to the buckets one-to-one and holds the characteristic length of each bucket for the length factor (optional). When omitted, a bounded bucket uses the midpoint of its interval, and the last bucket uses `lower bound + 2 × previous bucket width`. With the default single boundary `[32768]`, the two characteristic lengths are `[16384, 98304]`, consistent with the original two-bucket scheme. Configured values must be greater than the lower bound of the corresponding bucket and strictly increasing.
- After instances are sorted by `instance_id`, they are split consecutively according to the resolved number of buckets. The unit of splitting is the instance rather than the endpoint, so the same set of instances always produces a stable bucketing result.

Sorting and bucketing do not depend on the request, so the same set of instances and configuration always produce a stable bucketing result.

#### Target Bucket Algorithm

Define:

- `i`: the initial bucket obtained from `dynamic_bucket_boundaries`.
- `B_i`: the lower bound of bucket `i`; the lower bound of the first bucket is `0`, and the rest are the previous boundary.
- `M_i`: the characteristic length of bucket `i` (`dynamic_bucket_medians` or a default derived value).
- `L`, `alpha_i`, `beta_j`: the request length, `dynamic_bucket_length_scales[i]` of bucket `i`, and `dynamic_bucket_load_scales[j]` of adjacent bucket `j`.
- `Q_i`: the average `active_tokens` of endpoints in bucket `i`; the bucket is considered unavailable when it is empty.

The length factor is determined only by the initial bucket; the closer the request length is to the upper bound within the bucket (or the more it exceeds the characteristic length), the lower the factor:

```text
length_factor = sigmoid_down(alpha_i × ((L - B_i) / (M_i - B_i) - 1))
```

Then only the two buckets adjacent to the initial bucket (`i - 1` and `i + 1`) are evaluated; no cross-bucket jump is made. For each non-empty adjacent bucket `j`:

```text
load_ratio   = Q_j / Q_i
load_factor  = sigmoid_down(beta_j × (load_ratio - 1 / beta_j))   # j is longer
load_factor  = sigmoid_down(beta_j × (load_ratio - 1))            # j is shorter
score        = length_factor + load_factor
```

`alpha_i` and `beta_j` are both selected according to the target bucket: the length factor uses the scaling coefficient of the initial bucket `i`, and the load factor uses that of the adjacent bucket `j`.

The adjacent bucket with the largest `score` is selected. Switching occurs only when `score > 1`; otherwise the initial bucket is kept. If the initial bucket is empty, the nearest non-empty bucket is selected by bucket distance; if an adjacent bucket is empty, it is not considered as a switching target.

Bucketing is a bidirectional soft isolation and does not reserve Prefill capacity for short requests. When switching to a shorter bucket, the load factor at equal load is `0.5`; if the request length is below the median of the initial bucket, the length factor is greater than `0.5`, so switching to a shorter bucket can occur even at equal load.

For example, with boundaries 32K / 96K, medians 16K / 64K / 144K, one instance per bucket, and a load of 96K on all buckets, a 48K request can enter the short bucket, and then a 4K request may also be queued on that instance. Instance isolation does not eliminate this contention for Prefill compute. If the service requires P95/P99 TTFT for short requests, a controlled comparison of bidirectional cross-bucket switching and policies that limit overflow to shorter buckets should be performed with the same image, same prefix-cache initial state, and same arrival sequence, while recording the actual bucket distribution, short-request tail latency, and overall throughput; this difference has not been quantified in the current experiments.

### Usage Scenarios

This applies to workloads with mixed long and short requests where sequence length has an obvious impact on latency. Decode focuses on TPOT and output throughput; Prefill / Union focuses on TTFT. Prefill has been compared with load balancing on a long/short mixed dataset with Atlas 800I A2, DeepSeek-V4-Flash, and 3P1D (see the experiment below); Decode has been verified for TPOT on a long-tail mixed workload with Atlas 800I A3, Qwen3.5-397B-A17B-W8A8, and CPU offload. Other models, workloads, and configurations should be confirmed through service-level stress tests.

| Scenario | Applicable Condition |
|------|----------|
| Mixed long and short requests | Request input lengths span a wide range, and short requests contend with long Prefills for the same set of instances |
| Obvious impact of sequence length on latency | Attention duration grows with sequence length; Prefill focuses on TTFT and Decode on TPOT |
| Prefill benefit already observed | Atlas 800I A2, DeepSeek-V4-Flash, instance-level three buckets (experiment below) |
| Decode models with expected benefit | Qwen3-MoE, Qwen3.5 |
| Decode models with no observed TPOT benefit | DeepSeek-V4, GLM-5.1 (compressed KV and Lightning Indexer reduce the I/O of reading KV in Attention) |

### Constraints and Limitations

| Dimension | Constraint Description |
|------|----------|
| Deployment scenario | Prefill / Union and Decode can enable dynamic bucket scheduling independently, and cross-node deployment is supported; Encode does not use bucketing for selection. |
| Feature mutual exclusion | Decode selects one scheduling policy through `decode_scheduler_type`; Prefill can be configured independently. Dynamic bucket scheduling itself does not depend on the KV Conductor, and the dependencies of other policies are enabled according to their configuration requirements. |
| Hardware | The Prefill comparison experiment was run on an Atlas 800I A2; the existing Decode verification environment is an Atlas 800I A3 super-node. The benefit on other hardware must be confirmed through stress tests of the target service. |
| Engine | Dynamic bucket scheduling is enabled for Prefill / Union and Decode roles; circuit breaker, engine type, and routing capability filtering occur before bucketing. |
| Software dependency | The Coordinator must be able to access the model directory and load a tokenizer consistent with the engine, and all nodes that may run the Coordinator must mount this directory; `kv-events-config` does not need to be enabled and the KV Conductor does not need to be deployed. |
| Solution constraints | Bucket selection and accounting use the real number of input tokens of the request. **The isolation granularity is the number of instances of the role, not the number of cards or DP ranks**: all endpoints under an instance enter the same bucket. When the number of instances is not less than the number of buckets, each bucket is guaranteed to be non-empty; when it is less, buckets are filled in bucket order and nearest-bucket fallback is used. A single instance with multiple endpoints (such as 1P1D or Decode DP16) cannot form multi-bucket isolation. The actual benefit must be verified against the request length distribution, concurrency, and bucketing parameters. |
| Other limitations | <ul><li>When valid token IDs cannot be reused, and the tokenizer is not loaded, the model directory is inaccessible, or tokenization fails, the policy falls back to `load_balance`.</li><li>When the target bucket has no available endpoint, the nearest non-empty bucket is selected by bucket distance.</li><li>When no bucket has an available endpoint, the policy falls back to `load_balance` and then round robin.</li><li>Circuit breaker, engine type, and routing capability filtering occur before bucketing.</li><li>Bucketing is performed again after the instance set changes.</li><li>When the number of instances `N` is less than the number of buckets, the first `N` buckets are filled in bucket order, and the rest are empty with nearest-bucket fallback.</li></ul> |

## Feature Usage

### Usage Examples

1. In `user_config.json`, set `motor_coordinator_config.scheduler_config.decode_scheduler_type` to `dynamic_bucket` to enable dynamic bucket scheduling for Decode, and configure the following bucketing parameters. For the Prefill / Union scenario, set `prefill_scheduler_type=dynamic_bucket` at the same level instead; the two can be enabled separately or simultaneously and share the same set of bucketing parameters.

   Adjust the sibling `dynamic_bucket_*` parameters as needed; the bucket boundaries, characteristic lengths, and scaling parameters can use the default values first, and the number of buckets is set according to the cluster capacity. Set `motor_engine_prefill_config.engine_config.model` to the actual model directory, and keep the remaining deployment configurations unchanged.

   The following example uses a single boundary `[32768]` to divide the requests into a short bucket and a long bucket, and allocates them at a ratio of `2:6` through `dynamic_bucket_counts`; when the role has 8 instances in total, the short bucket and the long bucket contain 2 and 6 instances respectively (all endpoints of each instance follow its bucket):

   ```json
   {
     "motor_coordinator_config": {
       "scheduler_config": {
         "prefill_scheduler_type": "load_balance",
         "decode_scheduler_type": "dynamic_bucket",
         "dynamic_bucket_boundaries": [32768],
         "dynamic_bucket_medians": [16384, 98304],
         "dynamic_bucket_counts": [2, 6],
         "dynamic_bucket_length_scales": [1.0, 1.0],
         "dynamic_bucket_load_scales": [4.0, 4.0]
       }
     },
     "motor_engine_prefill_config": {
       "engine_config": {
         "model": "/mnt/weight/your-model"
       }
     }
   }
   ```

    All parameters reside in motor_coordinator_config.scheduler_config and are validated when the configuration is loaded. Boundaries, characteristic lengths, and bucket counts must be integers, and boolean values are not accepted; scaling factors must be floating-point lists of the same length as the number of buckets (the default value is broadcast when omitted), and boolean values, NaN, or infinity are not accepted.

    | Parameter | Type | Default Value | Mandatory | Value Range | Description |
    |------|------|--------|------|----------|------|
    | prefill_scheduler_type | string | `load_balance` | No | load_balance / round_robin / kv_cache_affinity / dynamic_bucket | When set to `dynamic_bucket`, bucketing is enabled for Prefill / Union and Encode falls back to `load_balance`. |
    | decode_scheduler_type | string | `load_balance` | No | load_balance / round_robin / kv_cache_affinity / dynamic_bucket | It must be explicitly set to `dynamic_bucket` to enable this feature. This field can be kept as `load_balance` when only Prefill / Union bucketing is enabled; when Decode is configured with `kv_cache_affinity`, `load_balance` is actually used. |
    | dynamic_bucket_length_scales | list[float] | `[]` | No | Omitted or empty: all values are `1.0`; otherwise, the length equals the number of buckets and each item is a finite value > 0 | Length factor scaling coefficients of the buckets. Item `i` controls the Sigmoid steepness of bucket `i`; a larger value makes the change near the characteristic length steeper. |
    | dynamic_bucket_load_scales | list[float] | `[]` | No | Omitted or empty: all values are `4.0`; otherwise, the length equals the number of buckets and each item is a finite value > 0 | Load factor scaling coefficients of the buckets. When switching to bucket `j`, item `j` is used, and the midpoint of the load ratio for switching to a longer bucket is `1 / dynamic_bucket_load_scales[j]`. |
    | dynamic_bucket_boundaries | list[int] | `[32768]` | No | Cannot be empty; a strictly increasing list of positive integers | Upper bounds of the buckets (token). The number of buckets is the length plus one; each boundary belongs to the smaller bucket, and the last bucket has no upper bound. The default `[32768]` indicates the two buckets `0-32K` and `32K+`. |
    | dynamic_bucket_medians | list[int] | `[]` | No | Length equals the number of buckets; each item is greater than the lower bound of the corresponding bucket and strictly increasing | Characteristic length of each bucket (token), used for the length factor. When omitted, a bounded bucket uses the midpoint of its interval and the last bucket uses `lower bound + 2 × previous bucket width`; with the default single boundary, the value is `[16384, 98304]`. |
    | dynamic_bucket_counts | list[int] | `[]` | No | Length equals the number of buckets; each item >= 0 | Number or proportional weight of instances in each bucket. When the sum equals the total number of instances, instances are allocated according to the exact counts; otherwise they are allocated proportionally. When all values are `0` or the parameter is omitted, instances are evenly distributed, with the remainder assigned preferentially to later buckets. All endpoints of an instance follow the bucket to which the instance belongs. |

   The old scalar fields (`dynamic_bucket_border`, `dynamic_bucket_short_median`, `dynamic_bucket_long_median`, `dynamic_bucket_length_scale`, `dynamic_bucket_load_scale`, `dynamic_bucket_short_bucket_count`, and `dynamic_bucket_long_bucket_count`) are **deprecated**; existing configurations can still be loaded: the Coordinator migrates them to the list fields in the table above when reading and prints a warning. When old and new fields are used together, the list fields take precedence and the old fields are ignored. For the mapping, see [Configuration Reference](../../configuration/config_reference.md#scheduler_config-legacy-dynamic-bucket-fields).

   The following multi-bucket example divides instances into four buckets: `0-32K`, `32K-64K`, `64K-128K`, and `128K+`, with 2 instances in each bucket when there are 8 instances. The example omits `dynamic_bucket_medians`, which are derived automatically when the configuration is loaded; to control the midpoint of the length factor of each bucket, you can explicitly configure four characteristic lengths.

   ```json
   {
     "motor_coordinator_config": {
       "scheduler_config": {
         "prefill_scheduler_type": "load_balance",
         "decode_scheduler_type": "dynamic_bucket",
         "dynamic_bucket_boundaries": [32768, 65536, 131072],
         "dynamic_bucket_counts": [2, 2, 2, 2],
         "dynamic_bucket_length_scales": [1.0, 1.0, 1.0, 1.0],
         "dynamic_bucket_load_scales": [4.0, 4.0, 4.0, 4.0]
       }
     },
     "motor_engine_prefill_config": {
       "engine_config": {
         "model": "/mnt/weight/your-model"
       }
     }
   }
   ```

2. Deploy the service.

   Deployment requirements:

   - The Coordinator must be able to access the model directory pointed to by `engine_config.model` in order to load a tokenizer consistent with the engine.
   - The model directory must be mounted to the Coordinator during deployment, and all nodes that may run the Coordinator must be able to read this directory.
   - `kv-events-config` does not need to be enabled and the KV Conductor does not need to be deployed.

   K8s deployment example:

   ```bash
   cd examples/deployer

   # PD disaggregation
   python deploy.py --config_dir ../../infer_engines/vllm
   ```

   If the command reports that the Inference TLS or API Key security precheck fails, see [Deployment Security Precheck](../../deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when the existing configuration needs to be retained in an isolated test environment can you append `--skip-check` to the end of the original command.

   When the deployment command is executed, the logs show `all deploy end.` and `Deploy complete.`.

### Verifying the Feature

You can check the request length, target bucket, selected endpoint, and candidate loads in the dynamic bucket selection log output by the Coordinator; when a request cannot obtain a valid token count, the policy falls back to load balancing.

Set `motor_coordinator_config.logging_config.log_level` to `DEBUG` and make the configuration take effect. The dynamic bucket selection log is at the DEBUG level and is not output at the default INFO level.

After deployment is complete, send inference requests to the service. The `<ip>`, `<port>`, and `model` values in the following example must be replaced with the actual service address, port, and model name:

```bash
curl -X POST "http://<ip>:<port>/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen3.5",
    "messages": [
      {"role": "system", "content": "You are a helpful assistant."},
      {"role": "user", "content": "who are you?"}
    ],
    "max_tokens": 100,
    "stream": true
  }'
```

Verify whether dynamic bucket scheduling takes effect by checking the Coordinator logs:

```bash
kubectl logs <coordinator-pod> | grep "Dynamic bucket selected"
```

Expected output:

```output
Dynamic bucket selected req_length=... target_bucket=... selected=...-... loads=...
```

## Tuning Suggestions

It is recommended to first use the default bucket boundaries and scaling parameters and set only the number of buckets according to the cluster capacity; after obtaining the real request length distribution and bucket load data, adjust `dynamic_bucket_boundaries`, `dynamic_bucket_medians`, `dynamic_bucket_counts`,
`dynamic_bucket_length_scales`, and `dynamic_bucket_load_scales`.

The granularity of long/short isolation is the **number of instances** of the role, not the number of cards or DP ranks. For the short, medium, and long buckets to be non-empty at the same time, the number of instances of the corresponding role must be no less than the number of buckets; when a single instance has multiple endpoints (such as 1P1D or Decode DP16), all endpoints of that instance enter the same bucket, and `dynamic_bucket_counts` cannot split the same MoE/DP group into different buckets.

A multi-bucket layout should start from the two to four main quantile intervals of the service request length distribution. First configure `dynamic_bucket_boundaries` and `dynamic_bucket_counts` so that each bucket has at least one instance; after running, observe the load and fallback logs of each bucket, and then decide whether to increase the number of buckets, adjust boundaries, or explicitly configure `dynamic_bucket_medians`. The more buckets there are, the fewer instances are available in each bucket and the weaker the cross-bucket load balancing capability, so this should be verified against the cluster scale and target concurrency.

The following is a three-round closed-loop comparison on the same dataset with Atlas 800I A2, DeepSeek-V4-Flash, and 3P1D. It represents tuning conclusions only for this model, topology, and data distribution and is not a general default for other environments. The two-bucket round was split at the then-current **endpoint** granularity; the three-bucket round was split at the current **instance** granularity (3 Prefill instances each occupying one bucket). Do not copy the endpoint counts of the two-bucket round into the current implementation.

### Dataset Length Distribution

The comparison uses a self-built long/short mixed workload: 3 prefix warmup requests plus 2000 service requests, with a shared prefix. The histogram and percentiles are calculated from the `prompt_tokens` of the service requests (excluding warmup), and the client reads this workload in a closed loop until the wall-clock time ends.

| Statistic | prompt_tokens | uncached_prompt_tokens |
|------|--------------:|-----------------------:|
| Count | 2000 | 2000 |
| min | 81 | 28 |
| p50 | 44847 | 2889 |
| p90 | 122410 | 38541 |
| p99 | 196691 | 139049 |
| max | 199592 | 196691 |
| Mean | 51731 | 12704 |
| Total | 1.035×10⁸ | 2.541×10⁷ |

Number of requests and token volume divided by the three-bucket boundaries `[32768, 98304]`:

| Interval | Count | Count % | Total Tokens | Token % |
|------|-----:|---------:|-----------:|-----------:|
| `(0, 32768]` | 856 | 42.80% | 6.19×10⁶ | 5.98% |
| `(32768, 98304]` | 795 | 39.75% | 5.13×10⁷ | 49.54% |
| `(98304, +∞)` | 349 | 17.45% | 4.60×10⁷ | 44.48% |

The number of short requests is not small, but the token volume is concentrated in the medium and long buckets: if the short-bucket upper bound is tightened to 4096, the short bucket accounts for only **0.59%** of the prompt tokens (563 requests / 28.15% of requests), and almost all the rest floods into the long bucket.

`prompt_tokens` histogram (2000 service requests; the number of `#` is linearly scaled from the count in each interval relative to the largest bar, 407 requests):

```text
Range                   Count    Count %    Token %
(0, 1024]            356    17.80%     0.17%  #####################
(1024, 2048]         113     5.65%     0.16%  #######
(2048, 4096]          94     4.70%     0.26%  ######
(4096, 8192]          32     1.60%     0.20%  ##
(8192, 16384]         74     3.70%     0.90%  ####
(16384, 32768]       187     9.35%     4.30%  ###########
(32768, 49152]       199     9.95%     7.88%  ############
(49152, 65536]       189     9.45%    10.46%  ###########
(65536, 98304]       407    20.35%    31.20%  ########################
(98304, 131072]      180     9.00%    19.47%  ###########
(131072, 196608]     140     7.00%    19.49%  ########
(196608, +∞)          29     1.45%     5.52%  ##
```

### Experimental Environment

- Hardware: Atlas 800I A2, 4 nodes.
- Model: DeepSeek-V4-Flash-W4A8.
- Topology: 3P1D; each Prefill / Decode instance has 1 Pod and 8 NPUs (Decode uses DP8 / TP1).
- Workload: the self-built long/short mixed requests described above (see the table above).
- Client: closed loop with `concurrency=8`, `duration=7200` seconds, a `max_tokens` limit of 64, and the `/v1/completions` endpoint.
- TTFT: the time at which the client receives the first SSE `data:`, in seconds. Percentiles follow the stress test script: `sorted[round(p/100*(N-1))]`, without interpolation.
- Prefill token/s: the sum of `prompt_tokens` of successful requests divided by the wall-clock seconds (input-side throughput, not Decode output throughput).

| Round | Scheduling | Bucketing Granularity | Wall Clock (s) | Successful Requests |
|------|------|----------|----------:|---------:|
| Load balancing | Both Prefill and Decode use `load_balance` | — | 7225 | 5772 |
| Two buckets | Prefill `dynamic_bucket`, Decode `load_balance` | endpoint (old implementation) | 7214 | 5063 |
| Three buckets | Prefill `dynamic_bucket`, Decode `load_balance` | instance (current implementation) | 7212 | 8955 |

The three-bucket wall-clock time is the interval from the creation of the result directory to the writing of `records.jsonl` (about 2 hours, consistent with the client's 7200-second window).

### Two-Bucket (Endpoint) Configuration

Old two-bucket scalar fields; 1 Prefill endpoint enters the short bucket and 2 enter the long bucket. `4096` is the short-bucket **median**, not a boundary. The boundary is 48K, so ≤4K is only a segment further forward within the short bucket.

```json
{
  "prefill_scheduler_type": "dynamic_bucket",
  "decode_scheduler_type": "load_balance",
  "dynamic_bucket_border": 49152,
  "dynamic_bucket_short_median": 4096,
  "dynamic_bucket_long_median": 51200,
  "dynamic_bucket_length_scale": 2.0,
  "dynamic_bucket_load_scale": 4.0,
  "dynamic_bucket_short_bucket_count": 1,
  "dynamic_bucket_long_bucket_count": 2
}
```

### Three-Bucket (Instance) Configuration

3 Prefill instances each enter one bucket according to `counts=[1, 1, 1]`. All endpoints of the same instance follow that instance.

```json
{
  "prefill_scheduler_type": "dynamic_bucket",
  "decode_scheduler_type": "load_balance",
  "dynamic_bucket_boundaries": [32768, 98304],
  "dynamic_bucket_medians": [16384, 65536, 147456],
  "dynamic_bucket_counts": [1, 1, 1],
  "dynamic_bucket_length_scales": [2.0, 1.0, 1.0],
  "dynamic_bucket_load_scales": [2.0, 4.0, 4.0]
}
```

### Overall Results

Relative changes are with respect to load balancing: throughput / QPS uses `new / LB - 1`, and latency uses `1 - new / LB` (a positive value means faster).

| Metric | Load Balancing | Two-Bucket Endpoint | Relative to LB | Three-Bucket Instance | Relative to LB |
|------|--------:|-------------:|--------:|--------:|--------:|
| QPS | 0.799 | 0.702 | Reduced by 12.1% | 1.242 | **Increased by 55.4%** |
| Prefill token/s | 41446 | 36584 | Reduced by 11.7% | 64605 | **Increased by 55.9%** |
| TTFT mean (s) | 8.277 | 9.672 | Increased by 16.9% | 5.401 | **Reduced by 34.7%** |
| TTFT p50 (s) | 5.188 | 5.297 | Increased by 2.1% | 3.515 | **Reduced by 32.2%** |
| TTFT p90 (s) | 19.249 | 21.779 | Increased by 13.1% | 11.873 | **Reduced by 38.3%** |
| TTFT p99 (s) | 41.958 | 53.541 | Increased by 27.6% | 25.869 | **Reduced by 38.3%** |
| e2e p50 (s) | 6.957 | 7.085 | Increased by 1.8% | 4.554 | **Reduced by 34.5%** |

### TTFT by Input Length

Groups are based on the request `prompt_tokens`. `≤4K` corresponds to the short-request isolation target of the two-bucket round; the other three rows align with the three-bucket boundaries.

| Length | Load Balancing mean / p50 / p90 | Two-Bucket Endpoint mean / p50 / p90 | Three-Bucket Instance mean / p50 / p90 |
|------|---------------------------|--------------------------------|---------------------------|
| All | 8.277 / 5.188 / 19.249 | 9.672 / 5.297 / 21.779 | 5.401 / 3.515 / 11.873 |
| `≤4096` | 5.136 / 2.629 / 12.744 | 3.229 / 1.779 / 7.345 | 3.120 / 2.004 / 7.288 |
| `(0, 32768]` | 5.686 / 3.353 / 13.219 | 4.093 / 2.818 / 8.494 | **3.668 / 2.643 / 8.166** |
| `(32768, 98304]` | 8.712 / 5.975 / 18.170 | 10.968 / 6.954 / 22.447 | **5.110 / 3.695 / 10.408** |
| `(98304, +∞)` | 13.631 / 8.233 / 30.107 | 20.231 / 13.037 / 37.165 | **10.257 / 6.529 / 22.344** |

### Reading the Results

- **Two buckets, short median = 4096, endpoint splitting**: the TTFT mean / p50 / p90 of `≤4K` requests are reduced by 37.1% / 32.3% / 42.4% respectively relative to load balancing, so short-request isolation is effective. The initial boundary of this round is 48K; by initial selection based on input length, the short bucket covers 1055 / 2000 requests (52.75%), accounting for about 13.9% of the input tokens. The 0.59% corresponds only to the `≤4K` subset, not the entire short bucket. The TTFT of the medium and long groups and the overall QPS are both worse than load balancing (the overall mean increases by 16.9% and QPS decreases by 12.1%); without actual bucketing statistics, the post-switch bucket load or the reason for the throughput drop cannot be inferred from the initial distribution.
- **Three buckets, boundaries 32K / 96K, instance splitting**: after the 3 Prefill instances are assigned to the short, medium, and long buckets by length, the TTFT mean and p90 of **each length group** in this round are lower than those of load balancing, and QPS and Prefill token/s increase by about 55%. The p50 of `≤4K` (2.004 s) is slightly higher than that of the two-bucket round (1.779 s), because the short-bucket upper bound is set to 32K and extremely short requests still share a bucket with the longest 32K Prefills.
- The three rounds were run sequentially with different images and bucketing granularities (the two-bucket round uses the old endpoint implementation and the three-bucket round the current instance implementation), and the prefix-cache initial state is not guaranteed to be the same, so the differences in the table cannot be attributed entirely to the scheduling policy. Retesting is required after changing the model, concurrency, or number of P instances.

Under the current implementation, reproducing the three-bucket isolation requires at least 3 Prefill instances; 1P with multiple DP ranks does not split the same instance into multiple buckets. The `short_bucket_count=1 / long_bucket_count=2` of the two-bucket round are endpoint counts and cannot be used as the current `dynamic_bucket_counts`.
