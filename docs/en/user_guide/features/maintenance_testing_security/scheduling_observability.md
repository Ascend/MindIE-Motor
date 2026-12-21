# Scheduling and KV Conductor Observability

This document describes how to view the query, stage duration, index, and event sequence number metrics of the KV Conductor, as well as the scheduling selection, cache miss attribution, and native request full-lifecycle reconciliation metrics of the Coordinator. The deployment steps for enabling affinity scheduling follow [KV Cache Affinity Scheduling](../inference_scheduling/kvcache_affinity.md), and for the general metrics interface description, see [Metrics Interfaces](../../api/metrics_interfaces.md).

This feature requires no additional configuration switches to be enabled; the metrics take effect automatically after the service is brought up.

## Metric Entry Points and Source Classification

Monitoring metrics are distributed across two endpoints: the KV Conductor and the Coordinator:

| Component | Interface Path | Default Port | Access Method |
| --- | --- | --- | --- |
| KV Conductor | `GET /metrics` | `13333` (`kv_conductor_config.http_server_port`) | Access `<kv_conductor_pod_ip>:13333` or `kv-conductor:13333` within the K8s cluster |
| Coordinator | `GET /metrics` (default `type=full`) | `1027` in the container / K8s NodePort default `31017` | Access `<node_ip>:<coordinator_obs_node_port>` outside the cluster, and `<coordinator_pod_ip>:1027` within the cluster |

The component sources involved in the metric data are classified as follows:

| Source Identifier | Role and Data Provision Method |
| --- | --- |
| `kv_conductor` | Native statistics of the KV Conductor process (query requests, per-stage timing, in-memory prefix tree and multi-level index snapshots) |
| `motor` | Native statistics of the Coordinator process (ASGI entry interception, scheduling selection, CAS resource allocation, route retry, shared-memory cross-Worker aggregation) |
| `vllm` | The inference engine (vLLM and so on) publishes HBM KV block events through ZMQ (`zmq_engine` / `replay`), and returns the number of tokens actually reused in `usage.prompt_tokens_details.cached_tokens` of the inference response |
| `mooncake` / `memcache` | The KV pooling storage components publish CPU/Disk pooling confirmation and eviction events through ZMQ (`zmq_pool`), and report error signals from the engine side when cache loading fails |

## Meaning, Calculation, and Source of the Newly Added Metrics

### 1. KV Conductor Metrics (:13333/metrics)

| Raw Metric Name | Name | Meaning | Calculation | Source |
| --- | --- | --- | --- | --- |
| `kv_conductor_queries_total{endpoint,result}` | Total query requests | The cumulative number of queries classified by interface (`query` / `query_by_hash`) and result (`hit` / `miss` / `empty` / `bad_request` / `no_indexer` / `error`), used to observe query traffic and the overall hit situation | Each time a query request is received and returns from the corresponding branch, the corresponding `(endpoint, result)` atomic counter is incremented by `1`; among them, a hit block count `> 0` on any storage tier is recorded as `hit`, a non-empty index with a hit of `0` is recorded as `miss`, and an empty index is recorded as `empty` | `kv_conductor` |
| `kv_conductor_query_errors_total{endpoint,reason}` | Total query errors | The cumulative number of failed queries classified by interface and error reason (`bad_request` / `no_indexer` / `internal`) | The corresponding atomic counter is incremented by `1` when request parameter deserialization fails, the target model has no registered indexer, or an internal execution exception occurs | `kv_conductor` |
| `kv_conductor_query_duration_seconds{endpoint}` | End-to-end query duration | The total duration distribution (histogram) of a single query from entering the HTTP handler function to returning the response | `t_end - t_start` (in seconds), falling into the fixed buckets `[0.0001, 0.00025, ..., 1.0, +Inf]` and accumulating `_sum` and `_count` | `kv_conductor` |
| `kv_conductor_query_stage_duration_seconds{endpoint,stage}` | Per-stage query duration | The duration histogram of a single query split into seven stages — hashing (`hash`), index matching (`match`), result construction (`build`), HBM traversal (`hbm`), local CPU lookup (`cpu_local`), local Disk lookup (`disk_local`), and pooled global lookup (`global`) — used to locate query bottlenecks | Each stage is timed independently as `Δt_stage` (in seconds): `hash` is the duration of computing block hashes from tokens; `match` is the duration of full matching, which **includes** the four sub-stages `hbm`/`cpu_local`/`disk_local`/`global`, and must not be double-counted with other sub-stages when summing by stage; `build` is the duration of assembling the returned structure | `kv_conductor` |
| `kv_conductor_registered_workers` | Number of registered Workers | The current total number of inference instance DP endpoints and storage pool endpoints in the KV Conductor registration table | Reads the registration table snapshot `workers.len()` when scraping `/metrics` | `kv_conductor` (registered by `motor`) |
| `kv_conductor_effective_workers` | Number of effective Workers | The current number of Workers that actually hold usable KV blocks in the index tree or are in an active state | Traverses each model index snapshot and counts the distinct `worker_id`s that currently hold valid index blocks | `kv_conductor`, `vllm`, `mooncake` / `memcache` |
| `kv_conductor_index_entries` | Number of index instance entries | The current total number of independent `(model, tenant)` indexer instances being maintained | Counts the entries in the active indexer mapping table when scraping `/metrics` | `kv_conductor` |
| `kv_conductor_index_blocks{tier}` | Tiered index block count | The number of KV blocks currently maintained in the index for each storage tier (`hbm` / `cpu` / `disk` / `total`) | Aggregates the index block counts of each tier in `spawn_blocking` when scraping `/metrics`; `total = hbm + cpu + disk` | `kv_conductor` (events originate from `vllm`, `mooncake` / `memcache`) |
| `kv_conductor_index_offload_cache_entries{kind}` | Two-stage pooling cache entry count | The number of entries in the CPU/Disk two-stage matching cache; `kind` takes the values `offload` (the engine has offloaded and is awaiting confirmation), `content` (content mapping), and `pending_pool` (the pool side has arrived and is awaiting association) | Directly reads the current length of the three types of two-stage cache containers when scraping `/metrics` | `kv_conductor`, `vllm`, `mooncake` / `memcache` |
| `kv_conductor_index_valid` | Index validity flag | Indicates whether the current KV Conductor holds at least one non-empty valid index (`1` valid, `0` empty or not ready) | `1` when `kv_conductor_index_entries > 0` and `kv_conductor_index_blocks{tier="total"} > 0`, otherwise `0` | `kv_conductor` |
| `kv_conductor_events_total{source,status}` | Total KV events processed | The cumulative number of events from each event source (`http` / `zmq_engine` / `zmq_pool` / `replay`) in different processing states (`received` / `applied` / `parse_error` / `apply_error` / `dropped`) | Atomically accumulated by `(source, status)` when an event arrives, is parsed, is written into the index, or is dropped due to a block size mismatch | Counted in `kv_conductor`; event sources: `vllm` (`zmq_engine`/`replay`), `mooncake`/`memcache` (`zmq_pool`) |
| `kv_conductor_event_batches_total{source,status}` | Total KV event batches | The cumulative number of event batches processed by each event source, with `status` being `applied` or `error` | The corresponding counter is incremented by `1` each time a frame of ZMQ messages or one HTTP `/events` batch report is processed | `kv_conductor`, `vllm`, `mooncake` / `memcache` |
| `kv_conductor_zmq_reconnects_total{source}` | Total ZMQ subscription reconnects | The cumulative number of disconnect-and-reconnect occurrences when the KV Conductor subscribes to the engine (`zmq_engine`) or storage pool (`zmq_pool`) event stream | Incremented by `1` when the ZMQ Subscriber captures a connection drop or a receive exception and re-establishes the connection | `kv_conductor`, `vllm`, `mooncake` / `memcache` |
| `kv_conductor_event_seq_anomalies_total{source,kind}` | Total event sequence number anomalies | The number of gap (`gap`), duplicate (`duplicate`), and out-of-order (`out_of_order`) anomalies from event sources that carry sequence numbers (`zmq_engine` / `zmq_pool` / `replay`) | Compares the current message sequence number `seq` with the previous sequence number `last_seq` from the same publisher: `seq > last_seq + 1` is recorded as `gap`; `seq == last_seq` is recorded as `duplicate`; `seq < last_seq` is recorded as `out_of_order` | `kv_conductor` (validating the `vllm`, `mooncake` / `memcache` event streams) |
| `kv_conductor_event_seq_gap_messages_total{source}` | Number of missing messages in sequence number gaps | The cumulative number of lost event messages estimated from the magnitude of sequence number jumps | Each time a `gap` is detected (`seq > last_seq + 1`), accumulates `seq - last_seq - 1` | `kv_conductor`, `vllm`, `mooncake` / `memcache` |
| `kv_conductor_tier_queries_total{tier,result}` | Tiered query hit/miss count | The cumulative number of queries that hit (`hit`) or miss (`miss`) on each storage tier (`hbm` / `cpu` / `disk` / `any`) | In a single query, if the matched block count of the candidate nodes on that tier is `> 0`, `result="hit"` of that tier is incremented by `1`, otherwise `result="miss"` is incremented by `1`; a hit on any tier records `tier="any"` as `hit` | `kv_conductor` |
| `kv_conductor_tier_hit_rate{tier}` | Tiered query hit rate | The cumulative query hit rate of each storage tier (`hbm` / `cpu` / `disk` / `any`) since startup, in the range `[0, 1]` | `hit_total(tier) / (hit_total(tier) + miss_total(tier))`; outputs `0` when the denominator is `0` | `kv_conductor` |
| `kv_conductor_predicted_hit_blocks_total{tier}` | Total predicted hit blocks by tier | The cumulative predicted maximum reusable prefix block count of queries on each storage tier (`hbm` / `cpu` / `disk` / `any`) | For a single query, accumulates the matched block count `best_blocks(tier)` of the best candidate node on each tier into the corresponding tier counter | `kv_conductor` |
| `kv_conductor_predicted_hit_tokens_total{tier}` | Total predicted hit tokens by tier | The cumulative number of tokens predicted to be reusable on each storage tier by queries | For a single query, computes the predicted hit token count as `best_blocks(tier) × block_size` and accumulates it | `kv_conductor` |
| `kv_conductor_query_tokens_total` | Total query prompt tokens | The cumulative total number of Prompt tokens passed in by all valid query requests | Each `/query` accumulates by the request `token_ids.len()`, and `/query_by_hash` accumulates by `block_hashes.len() × block_size` | `kv_conductor` (requests are passed in by `motor`) |
| `kv_conductor_predicted_token_coverage_ratio` | Cumulative predicted token coverage ratio | The ratio of tokens predicted to be covered by the KV cache to the total query tokens across all queries, in the range `[0, 1]` | `kv_conductor_predicted_hit_tokens_total{tier="any"} / kv_conductor_query_tokens_total` | `kv_conductor` |
| `kv_conductor_predicted_token_coverage_ratio_dist` | Per-query predicted coverage distribution | The histogram distribution of the predicted hit token coverage ratio of a single query | For a single query, computes `min(1.0, predicted_any_tokens / query_tokens)`, falling into the `[0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0, +Inf]` buckets | `kv_conductor` |

### 2. Coordinator Scheduling and Cache Hit Attribution Metrics (:31017/metrics)

| Raw Metric Name | Name | Meaning | Calculation | Source |
| --- | --- | --- | --- | --- |
| `motor:scheduler_select_total{role,policy,result}` | Total scheduling selections | The number of selections classified by role (`prefill`/`decode`/`hybrid`/`encode`), policy (`kv_cache_affinity`/`load_balance`/`round_robin`/`session_affinity`), and result (`ok`/`empty`/`error`) | Each time a selection completes, it is written into the current Worker's shared memory slot, and the Observability process sums over all Workers | `motor` |
| `motor:scheduler_select_duration_seconds{role}` | Scheduling selection duration | The duration histogram of one selection (including querying the KV Conductor and scoring/sorting) performed by each role | `t_select_end - t_select_start` (in seconds), merging histogram buckets, `_sum`, and `_count` across all Inference Workers | `motor` |
| `motor:scheduler_allocate_total{role,result}` | Total resource allocations | The cumulative number of load CAS allocations performed after selection, with `result` taking the values `ok` (succeeded in one attempt), `retry` (retried reselection due to a concurrency conflict), and `failed` (allocation failed) | Accumulated by role and result each time a CAS allocation returns or throws an exception, summed across Workers | `motor` |
| `motor:scheduler_allocate_duration_seconds{role}` | Resource allocation duration | The duration histogram of workload allocation performed by each role | `t_alloc_end - t_alloc_start` (in seconds), merging histogram buckets across Workers | `motor` |
| `motor:scheduler_degradation_total{role,reason}` | Total scheduling degradations | The cumulative number of times the scheduler falls back from the preferred policy or topology to a secondary option (`kv_conductor_unavailable`, `kv_hit_rate_below_threshold`, `load_balance_to_round_robin`, `plugin_fallback`, `session_affinity_fallback`, `pd_to_hybrid`, `pd_to_decode_colocation`) | The `(role, reason)` counter is incremented by `1` when a degradation branch is triggered, summed across Workers | `motor` |
| `motor:scheduler_degradation_duration_seconds{role}` | Scheduling degradation duration | The total duration histogram of selection processes that undergo scheduling degradation | A selection request that degrades records its selection duration `Δt` (in seconds), merging histogram buckets across Workers | `motor` |
| `motor:kv_cache_miss_attribution_total{reason}` | Total KV cache hit and miss attributions | Whether each affinity scheduling request ultimately uses the cache and its root-cause classification: `lb_abandoned` (actively abandoned by load balancing), `index_stale` (index expired), `prediction_mismatch` (prediction inaccurate), `cache_load_failed` (cache load failed), `actual_recompute` (actual recomputation), `unknown` (unknown), `hit` (hit as expected) | A single request is judged idempotently once: ① the candidate with the highest hit `best_matched > selected_matched` and the hit is not complete $\rightarrow$ `lb_abandoned`; ② forwarding/streaming errors match the cache load failure signal $\rightarrow$ `cache_load_failed`; ③ the engine response has no `usage.prompt_tokens_details.cached_tokens` $\rightarrow$ `unknown`; ④ `predicted > 0` and `actual == 0` $\rightarrow$ `index_stale`; ⑤ `predicted > 0` and `0 < actual < predicted` $\rightarrow$ `prediction_mismatch`; ⑥ `predicted == 0` and `prompt_tokens - actual > 0` $\rightarrow$ `actual_recompute`; ⑦ otherwise $\rightarrow$ `hit` | `motor` jointly with `kv_conductor` (predicted values), `vllm` (actual `cached_tokens`), `mooncake` / `memcache` (load failure signal) |
| `motor:kv_cache_predicted_cached_tokens_total` | Total predicted cached hit tokens | The cumulative total number of KV cache tokens predicted to be reusable on the node finally selected by the Coordinator | Accumulates the `selected_matched_tokens` of the selected node each time an affinity selection result is adopted, summed across Workers | `motor`, `kv_conductor` |
| `motor:kv_cache_actual_cached_tokens_total` | Total actual cached hit tokens | The cumulative total number of Prefix/KV cache tokens actually reused by the inference engine | Extracts and accumulates from the engine response `usage.prompt_tokens_details.cached_tokens` (not accumulated when not returned), summed across Workers | `vllm` (aggregated by `motor`) |
| `motor:kv_cache_actual_recompute_tokens_total` | Total actually recomputed tokens | The cumulative total number of Prompt tokens on which the inference engine missed the cache and actually performed Prefill recomputation | When the engine returns `prompt_tokens` and `cached_tokens`, accumulates by `max(0, prompt_tokens - cached_tokens)`, summed across Workers | `vllm` (computed and aggregated by `motor`) |
| `motor:kv_conductor_query_timeouts_total` | Total KV Conductor query timeouts | The cumulative number of client-side timeouts (3 seconds by default) triggered when the Coordinator calls the KV Conductor `/query` | Incremented by `1` when `ConductorApiClient.query` catches `requests.exceptions.Timeout`, summed across Workers | `motor`, `kv_conductor` |

### 3. Coordinator Native Request Lifecycle and Reconciliation Metrics (:31017/metrics)

| Raw Metric Name | Name | Meaning | Calculation | Source |
| --- | --- | --- | --- | --- |
| `motor:coordinator_requests_received_total` | Total received requests | The cumulative total number of external HTTP inference requests received by the Coordinator inference entry | Incremented by `1` immediately when a request enters the outermost `RequestLifecycleMiddleware`, summed across Workers | `motor` |
| `motor:coordinator_requests_admitted_total` | Total admitted requests | The cumulative total number of requests that pass rate limiting, authentication, and request body validation and formally enter routing (`handle_request`) | Incremented by `1` via `mark_admitted()` when a request enters `handle_request`, summed across Workers | `motor` |
| `motor:coordinator_requests_rejected_total{reason}` | Total rejected requests | The cumulative number of requests rejected by the Coordinator before entering engine forwarding, classified by reason (`rate_limited`/`body_too_large`/`unauthorized`/`invalid_request`/`unavailable`/`other`) | When a request that is not marked `admitted` returns HTTP $\ge 400$, accumulated by status code (`429`$\rightarrow$`rate_limited`, `413`$\rightarrow$`body_too_large`, `401/403`$\rightarrow$`unauthorized`, `400/422`$\rightarrow$`invalid_request`, `503`$\rightarrow$`unavailable`, others$\rightarrow$`other`) | `motor` |
| `motor:coordinator_requests_completed_total` | Total completed (terminal) requests | The cumulative total number of external requests whose lifecycle has ended (regardless of success, failure, timeout, cancellation, or disconnection) | Incremented by `1` when `finish()` is idempotently executed once for a single request in the `finally` of the outermost middleware, always equal to the sum of the `terminal_total` values | `motor` |
| `motor:coordinator_requests_in_flight` | Current total in-flight requests | The current real-time number of requests being processed in the Coordinator that have not yet entered the terminal state | Incremented by `1` on entry and decremented by `1` on `finish()`; at any moment, `received_total = completed_total + in_flight` holds | `motor` |
| `motor:coordinator_requests_queued` | Current queued requests | The current real-time number of requests that have been admitted but have not yet sent the first forwarding to the backend inference engine | Incremented by `1` on `mark_admitted()`, and decremented by `1` on the first `mark_executing()` call or on directly entering `finish()` | `motor` |
| `motor:coordinator_requests_executing` | Current executing requests | The current real-time number of requests that have initiated forwarding to the backend inference engine and are waiting for a response or in streaming output | Incremented by `1` on the first `mark_executing()`, and decremented by `1` when the request enters `finish()` | `motor` |
| `motor:coordinator_request_receive_rate` | Request receive rate | The real-time rate at which the Coordinator receives external requests per second (requests/s) | Computes `max(0, (received_now - received_prev) / (t_now - t_prev))` between two adjacent `/metrics` samples | `motor` |
| `motor:coordinator_request_admit_rate` | Request admit rate | The real-time rate at which the Coordinator admits requests into routing per second (requests/s) | Computes `max(0, (admitted_now - admitted_prev) / (t_now - t_prev))` between two adjacent samples | `motor` |
| `motor:coordinator_request_reject_rate` | Request reject rate | The real-time rate at which the Coordinator rejects external requests per second (requests/s) | Sums over all rejection reasons and computes `max(0, (rejected_now - rejected_prev) / (t_now - t_prev))` between two adjacent samples | `motor` |
| `motor:coordinator_request_complete_rate` | Request complete rate | The real-time rate at which requests enter the terminal state per second (requests/s) | Computes `max(0, (completed_now - completed_prev) / (t_now - t_prev))` between two adjacent samples | `motor` |
| `motor:coordinator_requests_terminal_total{outcome}` | Total requests by terminal classification | The cumulative number of completed requests classified by final outcome: `success` (successful), `failed` (failed), `timeout` (timed out), `cancelled` (cancelled), `client_disconnect` (client disconnected) | Judged and recorded once in `finish()` based on the routing terminal flags and the HTTP status code; the sum over all `outcome`s always equals `motor:coordinator_requests_completed_total` | `motor` |
| `motor:coordinator_request_queue_duration_seconds` | Request queue duration | The queueing and selection duration histogram from when a request is admitted by the Coordinator (`admitted`) to the first forwarding to the engine (`executing`) | `t_first_dispatch - t_admitted` (in seconds), merging histogram buckets across Workers | `motor` |
| `motor:coordinator_request_duration_seconds` | Request end-to-end duration | The full-lifecycle duration histogram from when a request enters the Coordinator to when it enters the terminal state (including streaming output completion) | `t_finish - t_ingress` (in seconds), merging histogram buckets across Workers | `motor` |
| `motor:coordinator_request_attempts_total{router}` | Total internal forwarding attempts | The cumulative number of Attempt attempts initiated by the routers (`unified_pd` / `pd_hybrid`) to the engine (including first attempts and retry attempts) | The corresponding `router` counter is incremented by `1` each time the routing attempt loop is entered, summed across Workers | `motor` |
| `motor:coordinator_request_retries_total{router,reason}` | Total internal retries | The cumulative number of internal retries initiated after the first attempt of a request fails, classified by router and reason (`timeout`/`cancelled`/`upstream_error`/`hybrid_fallback`/`other`) | Accumulated by `(router, reason)` when a retry branch is triggered (`attempt > 0` or PD disaggregation falls back to aggregation) | `motor` |
| `motor:coordinator_request_retry_recovered_total{router}` | Total retry recoveries | The cumulative number of requests that ultimately complete inference successfully after at least one internal retry | The corresponding `router` counter is incremented by `1` when a request has triggered a retry (`retry_count > 0`) and ultimately returns successfully | `motor` |
| `motor:coordinator_request_retry_duration_seconds{router}` | Internal retry duration | The duration histogram from the first retry trigger to the end of the retry (recovered successfully or exhausted and failed) | `t_retry_done - t_retry_start` (in seconds), merging histogram buckets across Workers | `motor` |
| `motor:coordinator_resource_release_total{role,result}` | Total resource releases | The cumulative number of times workload (Token / connection slots) is released to the scheduler when a request ends or is cleaned up abnormally, classified by role and result (`success`/`failed`/`timeout`) | Accumulated by the returned result or exception type each time `update_workload` is called to release resources or perform residual reclamation | `motor` |
| `motor:coordinator_resource_release_retries_total{role}` | Total resource release retries | The cumulative number of times a regular release is incomplete and enters the asynchronous queue for retry or residual-ledger fallback reclamation (reclaim) | Incremented by `1` per role when a release is enqueued into the asynchronous retry queue or `_reclaim_residual_workloads` is triggered | `motor` |
| `motor:coordinator_resource_release_duration_seconds{role}` | Resource release duration | The duration histogram of a single resource release RPC call | `t_release_end - t_release_start` (in seconds), merging histogram buckets across Workers | `motor` |

## Viewing and Verification Steps

The following commands are executed on the K8s management node. It is assumed that the service is deployed in the `mindie-kvconductor` namespace, the inference NodePort is `30501`, and the Coordinator observability NodePort is `30502`.

1. Query the Pod IP of the KV Conductor, and pull `:13333/metrics`.

    ```bash
    CONDUCTOR_IP=$(kubectl get pod -n mindie-kvconductor -l app=mindie-motor-kv-conductor -o jsonpath='{.items[0].status.podIP}')
    curl -fsS "http://${CONDUCTOR_IP}:13333/metrics"
    ```

2. Send two consecutive inference requests with the same long prefix (the number of tokens is not less than one `block_size`, `128` by default) to verify that the KV Conductor hit count increases.

    ```bash
    curl -fsS "http://${CONDUCTOR_IP}:13333/metrics" | grep -E 'kv_conductor_(queries_total|tier_queries_total|predicted_hit_tokens_total)'
    ```

   The first request establishes the cache index, and for the second request with the same prefix, `kv_conductor_queries_total{endpoint="query",result="hit"}`, `kv_conductor_tier_queries_total{tier="hbm",result="hit"}`, and `kv_conductor_predicted_hit_tokens_total{tier="hbm"}` increase accordingly.

3. Pull `/metrics` of the Coordinator observability port to view the selection, allocation, degradation, and cache hit attribution metrics.

    ```bash
    curl -fsS "http://<node_ip>:30502/metrics" | grep -E '^motor:(scheduler_|kv_cache_|kv_conductor_)'
    ```

4. Pull `/metrics` of the Coordinator observability port to view the request lifecycle metrics and verify the in-flight reconciliation identity.

    ```bash
    curl -fsS "http://<node_ip>:30502/metrics" | grep -E '^motor:coordinator_(requests_|request_|resource_release_)'
    ```

   Within the same statistics window, the following holds:

    ```text
    motor:coordinator_requests_received_total
      = motor:coordinator_requests_completed_total + motor:coordinator_requests_in_flight
    ```

   After all requests are processed, `motor:coordinator_requests_in_flight`, `motor:coordinator_requests_queued`, and `motor:coordinator_requests_executing` all fall back to `0`.

## Result Example

The following screenshots come from one deployment in the `mindie-kvconductor` namespace. All five types of Pods are in `1/1 Running`, and the Pod IP of `mindie-motor-kv-conductor` is `10.244.233.224`.

![KV Conductor Pod running status](../../../imgs/kv_conductor_metrics_pods.png)

Access `curl http://10.244.233.224:13333/metrics` on the management node, which returns the query count, error count, and duration histogram of the KV Conductor:

![KV Conductor metrics response example](../../../imgs/kv_conductor_metrics_curl.png)

After sending two consecutive requests with the same long prefix (`prompt_tokens=1537`, `block_size=128`), the verification results of the KV Conductor hit counts and the Coordinator observability port metrics are as follows:

```output
before  query_hit=0  hbm_hit=0  predicted_hbm_tokens=0
HTTP 200 in 9.214187s (scene=kv_conductor, model=qwen, port=30501)
HTTP 200 in 3.630435s (scene=kv_conductor, model=qwen, port=30501)
after   query_hit=1  hbm_hit=1  predicted_hbm_tokens=1536  empty=9  error=0
PASS query hit 0 -> 1
PASS hbm hit 0 -> 1
PASS predicted hbm tokens 0 -> 1536
PASS motor:scheduler_select_total
PASS motor:scheduler_select_duration_seconds
PASS motor:scheduler_allocate_total
PASS motor:scheduler_allocate_duration_seconds
PASS motor:scheduler_degradation_total
PASS motor:kv_cache_miss_attribution_total
PASS motor:kv_cache_predicted_cached_tokens_total
PASS motor:kv_conductor_query_timeouts_total
```

## Usage Limitations

- The default type of the `kv-conductor` Service is `ClusterIP`, which does not allocate a northbound NodePort; `:13333/metrics` must be accessed through the Pod IP or Service domain name within the Kubernetes cluster.
- When `kv_cache_affinity` is not enabled, the KV Conductor is not deployed; in this case, only the Coordinator observability port (default NodePort `31017`) provides the scheduling and request lifecycle metrics externally.
- The `motor:scheduler_*`, `motor:kv_cache_*`, `motor:kv_conductor_query_timeouts_total`, and `motor:coordinator_*` metrics newly added by the Coordinator are returned only in the `type=full` (default) and `type=motor` views; the `instance`, `role`, `dp`, and `node` views do not contain these global series.
- Cache miss attribution depends on the engine returning the actual number of cached hit tokens in `usage.prompt_tokens_details.cached_tokens` of the response; if the engine or interface in use does not return this field, the attribution counter is always recorded as `reason="unknown"` without estimation.
