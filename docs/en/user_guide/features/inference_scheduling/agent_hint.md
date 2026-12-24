# Agent Hint Session Affinity and Scheduling

## Feature Introduction

The Agent Hint feature enables the Coordinator to recognize session hints delivered by an Agent framework through the `X-Agent-Hint` request header, pinning the inference requests of the same session (and its derived child sessions) to the same instance to reuse the KV Cache, placing concurrent new sessions with load balancing, providing admission reservation for high-priority requests, and releasing the affinity binding and cache retention declaration when the session ends (finalize).

**Benefits**:

- In multi-turn dialogue and multi-Agent collaboration scenarios, the same session or parent/child sessions reuse the KV Cache of the same instance, reducing repeated prefill and lowering TTFT.
- Concurrent bursts of new sessions are spread evenly by "number of pinned sessions + in-flight load + monotonic counter", avoiding requests clustering on a few instances and being amplified by pinning.
- When the service is overloaded, high-priority requests can still bypass the rate-limit reservation and be exempted from the soft load threshold, safeguarding critical paths.
- The session lifecycle (running/tool/pause/suspend/finalize) can be reported and drive the release of affinity pins, so long-connection scenarios no longer rely on LRU as a fallback.

This feature has the following characteristics:

- Disabled by default: all new behaviors are gated by environment variables/configurations, and when not enabled, the baseline scheduling behavior remains unchanged.
- Client dependency: the corresponding agent-hint plugin must be installed and enabled on the Agent framework (harness) side to send `X-Agent-Hint`; the Motor side does not actively probe.
- Compatibility: a malformed hint is only logged as WARN and discarded, and an inference request is usually not interrupted by a hint parsing failure.
- No additional dependencies, and it can coexist with other features; hints are not delivered to the engine side, and this feature acts only on Coordinator scheduling.

### Working Principle

```mermaid
flowchart LR
    REQ["Inference request"] --> MW["fastapi_middleware<br/>rate limiting: priority reservation / strict bypass"]
    MW --> IS["inference_server<br/>decode X-Agent-Hint"]
    IS --> SC["scheduler_client"]
    SC --> PIN["resolve_session_pin<br/>affinity own→parent (within role pool)"]
    SC --> BAL["balanced placement<br/>fresh/stale/epoch balanced placement"]
    SC --> GATE["soft load threshold<br/>filter overloaded instances for normal requests"]
    SC --> CD["cache_declaration + keeper<br/>explicit TTL accounting / keep-alive / release on expiry"]
    FIN["finalize event"] --> MGMT["Mgmt dispatcher"]
    MGMT -->|"PUB agent_status"| W["all workers release session pin"]
```

1. **Entry decoding**: The Coordinator decodes session, priority, status, and other hints from `X-Agent-Hint` (base64url JSON); this header is the only legitimate channel for spec fields.
2. **Affinity resolution**: The affinity table is queried by `(role, session_id)`, and on a hit the request returns to the original instance; when there is no pin of its own, the parent session pin within the role pool is propagated; an epoch change (context rewrite) invalidates the old pin.
3. **New placement**: The `fresh/stale/epoch` decision can choose balanced placement, selecting an instance by the triple of pinned session count, in-flight load, and in-process monotonic counter, and the pin is committed at decision time.
4. **Priority admission**: The rate limiter reserves quota by `priority_reserve_ratio`; the lower bound of quota consumed by normal requests is the reserved value, and high-priority requests can bypass it; on the scheduling side, `priority_load_threshold` filters overloaded instances, and when no instance remains after filtering, it falls back to the original instance list without affecting normal request scheduling.
5. **Lifecycle**: Out-of-band `/agent-status` events drive the session state machine; `finalize` releases the session pin of all workers through local release + PUB broadcast; an explicit `cache_control.ttl_s` declaration releases the pin on expiry and touches the keep-alive.

Common fields of the `X-Agent-Hint` request header (base64url-encoded JSON, padding can be omitted):

| Field | Description |
| --- | --- |
| session.session_id | The (stable) session identifier, used for affinity and parent session propagation. |
| session.parent_session_id | The parent session identifier; a child Agent reuses the parent session instance. |
| session.epoch | The context version (incremented on rewrite/compression); a change invalidates the old pin. |
| priority.level / priority.reason | The soft priority level and reason, which go into the `prio=` / `reason=` audit log. |
| strict_priority.level | The hard priority; it takes effect only after `X-Strict-Priority-Token` verification passes. |
| cache_control.ttl_s | The explicit retention declaration (in seconds, clamped to [60, 3600]), which enters the affinity lifecycle. |
| agent_status.state | The session state: `running`/`tool`/`pause`/`suspend`/`finalize`. |

### Core Functions

| Function | Description |
| --- | --- |
| Session affinity | The key is `(role, session_id)`, and PD role pools are isolated from each other; epoch invalidation is sensed (a pin is invalidated only when both the stored and requested epochs exist and are inconsistent; clients without an epoch are unaffected); parent session pin propagation avoids repeated prefill for child sessions. |
| Balanced placement | The `fresh/stale/epoch` decision selects an instance in lexicographic order by (pinned session count, in-flight load, monotonic counter); enabled by `MOTOR_SESSION_AFFINITY_PLACEMENT=balanced`. |
| Shared affinity table | When `MOTOR_SESSION_AFFINITY_SHARED=1`, the affinity table is stored in `/dev/shm`, and remains visible across multiple worker processes and after restart. |
| Priority admission | Rate-limit reservation `rate_limit_config.priority_reserve_ratio` + scheduling soft load threshold `scheduler_config.priority_load_threshold`, with `priority_admission_level` as the dividing level. |
| strict trust gate | The request is trusted only when `X-Strict-Priority-Token` matches `strict_priority_config.tokens`; trusted requests globally bypass rate limiting and are fully exempted from the soft load threshold. |
| agent_status channel | `POST /agent-status` reports and `GET /agent-status?session_id=` queries; finalize releases the session affinity pin. |
| cache_control lifecycle | Only explicit TTL declarations are recorded; release on expiry, touch keep-alive when not expired; coordinated with `finalize` to avoid a second release. |

### Constraints and Limitations

| Dimension | Description |
| --- | --- |
| Hardware | No additional hardware restrictions; the following products have been verified: <ul><li>Atlas 800I A2</li><li>Atlas 800I A3</li><li>Ascend 950PR&950DT Series Products</li></ul> |
| Deployment Scenario | Acts on the Coordinator inference plane; usable in PD disaggregation, PD aggregation, and Coordinator standalone deployment. |
| Engine | At this stage, hints affect only scheduling and affinity; they are not delivered to the engine and do not change the engine KV eviction policy. |
| Feature Mutual Exclusion | None; it can be enabled incrementally on the existing baseline. |
| Software Dependency | No additional dependencies. `MOTOR_SESSION_AFFINITY_SHARED=1` depends on `/dev/shm` in the container being writable. |
| Client Dependency | The corresponding agent-hint plugin must be installed and enabled on the Agent framework (harness) side (DSH/LangChain/Hermes/Pi/Dify; see [Integrating with Agent Frameworks](#integrating-with-agent-frameworks-harness-plugins)). |
| Other Restrictions | <ul><li>Environment variables are read when the Coordinator process starts, and a Coordinator restart is required for changes to take effect.</li><li>`X-Agent-Hint` supports only the request header channel (the request-body `agent_hint` is a frozen legacy channel, and spec fields do not go into the body).</li><li>What the `cache_control` lifecycle delivers is **affinity TTL** (the routing table and pin lifecycle), not a guarantee of engine KV residency: while a pin exists, the KV may still be evicted by the engine, and after the pin is removed, the KV may still remain resident.</li><li>ZMQ PUB events are not queued, so a finalize may be missed when a worker is not ready; residual pins are handled by epoch/stale/LRU as a fallback.</li><li>A malformed hint / malformed `/agent-status` field is only logged as WARN and discarded (HTTP 200 + `applied=false`), and does not fail the request.</li></ul> |

## Feature Usage

### Environment Preparation

- The basic inference service has been deployed using MindIE Motor and is running normally; see [Service Deployment](../../deployment/README.md).
- All switches are configured through the Coordinator environment variables and `user_config.json`. In K8s/Helm scenarios, write the environment variables into `motor_coordinator_env` of `env.json` (within the ConfigMap `user-config` or Helm `envConfig`); in Docker scenarios, write them into `env.json` and have the deployer inject them.
- A Coordinator restart is required after modifying environment variables; the newly added configuration sections in `user_config.json` all have default values, and the hot-update behavior is described in each subsection.
- When using the shared affinity table (`MOTOR_SESSION_AFFINITY_SHARED=1`), confirm that `/dev/shm` in the Coordinator container is writable (available by default).
- The corresponding agent-hint plugin has been installed and enabled on the Agent framework (harness) side (see [Integrating with Agent Frameworks](#integrating-with-agent-frameworks-harness-plugins)); otherwise requests will not carry `X-Agent-Hint` and the session state signal.

### Integrating with Agent Frameworks (Harness Plugins)

The Motor side only provides the consumer capability: parsing the `X-Agent-Hint` request header and receiving out-of-band `/agent-status` events. **The hint signal is produced by the agent-hint plugin on the Agent framework (harness) side** — the plugin injects `X-Agent-Hint` (base64url-encoded JSON containing the session identifier, priority, cache retention declaration, and so on) into mainline model requests on a per-request basis, and optionally reports session lifecycle events to `/agent-status` through an out-of-band channel. The plugin only adds one HTTP request header, and does not modify the request body or system prompt (it does not change the model-visible payload), nor does it modify the harness source code.

When no plugin is installed, requests carry no hint, and Motor processes them with baseline scheduling (`aff=none`, no priority or cache declaration), consistent with the default configuration. The plugins corresponding to each harness are as follows:

| Agent Framework | Plugin Repository | Description |
| --- | --- | --- |
| DSH (DeepSeek Harness) | <https://github.com/evan7ang/dsh-agent-hints> | Registers an independent provider route `deepseek-hint` without modifying the harness source code |
| LangChain | <https://github.com/evan7ang/langchain-agent-hints> | `AgentMiddleware` middleware (including status event reporting), installable from PyPI |
| Hermes | <https://github.com/dachaimahogany/hermes-agent-hint> | `llm_request` middleware, disabled by default; requires Hermes ≥ 0.21.6 |
| Pi | <https://github.com/Eric1481/pi-agenthint> | `pi install npm:pi-agenthint`; requires Node.js ≥ 22.19 and Pi 1.1.0 |
| Dify | <https://github.com/tree-zby/agent-hints> | An OpenAI-compatible model provider plugin for the Dify platform |

>[!NOTE] Note
>Do not enable multiple agent-hint producers for the same harness at the same time: they compete for the same `X-Agent-Hint` header, and some plugins (such as Pi) refuse to override when coexisting with a built-in implementation. The above are community/harness-side plugins, not official Ascend components.

### Usage Scenarios

- **Multi-turn / multi-Agent session stickiness**: multiple invocations of the same session and parent-child Agent collaboration, expecting to reuse the instance-side KV Cache and reduce repeated prefill.
- **Concurrent bursts of new sessions**: a large number of new sessions arrive within a short time, and the regular strategy has no memory, causing skewed placement; the expectation is to spread them evenly across instances.
- **Priority admission under overload**: when the service is close to its capacity limit, the expectation is that critical requests can bypass the reserved quota and avoid overloaded instances.
- **Session lifecycle management**: the Agent framework wants cache affinity to be released immediately when the session ends, instead of waiting for natural LRU eviction.

### Usage Example

The following switches can be enabled independently and combined as needed. The newly added sections in `user_config.json` are all optional with default values, and remain off when not configured.

1. Enable session affinity (the default placement strategy).

   Add the following to `motor_coordinator_env` in `env.json`:

   ```json
   {
     "motor_coordinator_env": {
       "MOTOR_SESSION_AFFINITY": "1"
     }
   }
   ```

   Environment variable description:

   | Environment Variable | Meaning | Default |
   | --- | --- | --- |
   | `MOTOR_SESSION_AFFINITY` | The master switch of session affinity. | Off |
   | `MOTOR_SESSION_AFFINITY_MAX` | The affinity table capacity (LRU upper bound). | 65536 |
   | `MOTOR_SESSION_AFFINITY_SHARED` | Stores the affinity table in `/dev/shm` (visible across workers/restarts). | Off |
   | `MOTOR_SESSION_AFFINITY_SHM_KEY` | The shared table key (distinguishes multiple Coordinators sharing the same `/dev/shm`). | `default` |
   | `MOTOR_SESSION_AFFINITY_PLACEMENT` | The fresh placement strategy: `policy` (default) or `balanced`. | `policy` |

   Restart the Coordinator to make the configuration take effect. The two methods are as follows:

   - K8s deployment scenario: delete the Coordinator Pod to trigger re-creation.

     ```bash
     kubectl delete pod <coordinator-pod> -n <namespace>
     ```

     - `coordinator-pod`: the name of the Coordinator Pod.
     - `namespace`: the namespace where the Coordinator Pod resides.

   - Docker deployment scenario: restart the Coordinator container.

     ```bash
     docker restart <coordinator-container>
     ```

     - `coordinator-container`: the name or ID of the Coordinator container.

2. Enable balanced placement and the shared table (recommended).

   For multi-worker-process deployment, it is recommended to also enable the shared table; otherwise each worker can only see the pins it records itself:

   ```json
   {
     "motor_coordinator_env": {
       "MOTOR_SESSION_AFFINITY": "1",
       "MOTOR_SESSION_AFFINITY_SHARED": "1",
       "MOTOR_SESSION_AFFINITY_PLACEMENT": "balanced"
     }
   }
   ```

3. Enable priority admission (soft priority).

   "Soft priority" refers to the advisory priority (no authentication required) declared by the client through `priority.level` of `X-Agent-Hint`, used to bypass the rate-limit reserved quota and be exempted from the scheduling soft load threshold.

   Configure the rate-limit reservation and the scheduling soft load threshold in `motor_coordinator_config` of `user_config.json`:

   ```json
   {
     "motor_coordinator_config": {
       "rate_limit_config": {
         "enable_rate_limit": true,
         "max_requests": 1000,
         "window_size": 60,
         "priority_reserve_ratio": 0.2
       },
       "scheduler_config": {
         "priority_load_threshold": 8192,
         "priority_admission_level": 3
       }
     }
   }
   ```

   | Configuration Item | Type | Default Value | Description |
   | --- | --- | --- | --- |
   | rate_limit_config.priority_reserve_ratio | float | 0.0 | The reservation ratio, in the range [0, 0.9]; a value of 0 means disabled; the lower bound consumed by normal requests is the reserved quota, and requests with priority >= priority_admission_level can bypass it. |
   | scheduler_config.priority_load_threshold | int | 0 | The endpoint load score threshold; a value of 0 means disabled; normal requests filter out instances with "score ≥ threshold", and when the result is empty after filtering, the original list is used (requests are not rejected because of this). |
   | scheduler_config.priority_admission_level | int | 3 | The high-priority boundary, and the single configuration source shared by rate limiting and scheduling. |

   The client declares the level through `priority.level` of `X-Agent-Hint`. `priority_reserve_ratio` supports hot updates (`max_requests`/`window_size`/`priority_reserve_ratio` can all be reloaded at runtime).

    <a id="step2"></a>

4. Enable the strict_priority trust gate (hard priority).

   "Hard priority" refers to the trusted `strict_priority`: the request must carry `X-Strict-Priority-Token` that matches `strict_priority_config.tokens`; after verification passes, it globally bypasses rate limiting and is fully exempted from the soft load threshold.

   Configure the trust gate as follows:

   ```json
   {
     "motor_coordinator_config": {
       "strict_priority_config": {
         "enabled": true,
         "tokens": ["<your-control-plane-token>"]
       }
     }
   }
   ```

   | Configuration Item | Type | Default Value | Description |
   | --- | --- | --- | --- |
   | `strict_priority_config.enabled` | bool | `false` | The trust gate switch; when enabled, `tokens` must be non-empty, otherwise startup validation reports an error. |
   | `strict_priority_config.tokens` | list[str] | `[]` | The list of trusted tokens (bootstrap static credentials). |

   The client request carries both `X-Agent-Hint: {"strict_priority": {"level": 3}}` and `X-Strict-Priority-Token: <token>`. After verification passes, the request globally bypasses rate limiting (no tokens consumed, not rejected by rate limiting) and is fully exempted from the soft load threshold; if it does not pass, the entry strips `strict_priority` (set to empty + WARN), so there is no path where "unauthenticated but consumed" occurs.

5. Enable the agent_status out-of-band channel.

   ```json
   {
     "motor_coordinator_config": {
       "agent_status_config": {
         "enabled": true,
         "session_ttl_s": 3600,
         "max_sessions": 65536,
         "require_infer_auth": false
       }
     }
   }
   ```

   | Configuration Item | Type | Default Value | Description |
   | --- | --- | --- | --- |
   | `agent_status_config.enabled` | bool | `false` | Whether to register the `/agent-status` endpoint and enable the state machine (**takes effect at startup**, hot updates are not supported). |
   | `agent_status_config.session_ttl_s` | int | `3600` | The session record TTL (in seconds, > 0), hot-updatable. |
   | `agent_status_config.max_sessions` | int | `65536` | The bounded capacity of the state machine (> 0), hot-updatable. |
   | `agent_status_config.require_infer_auth` | bool | `false` | When `true`, `/agent-status` is removed from the API-key and rate-limit skip set, and inherits the dual gate of the inference plane. |

   After enabling, the inference plane adds:

   - `POST /agent-status`: reports a session state event `{"session": {"session_id": "s-1"}, "agent_status": {"state": "running"}}`.
   - `GET /agent-status?session_id=s-1`: queries the current state record.

   The `finalize` state releases the session's affinity pin (effective locally immediately + PUB broadcast to all workers).

6. Enable the cache_control declaration lifecycle.

   ```json
   {
     "motor_coordinator_env": {
       "MOTOR_CACHE_CONTROL_LIFECYCLE": "1",
       "MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S": "5"
     }
   }
   ```

   | Environment Variable | Meaning | Default |
   | --- | --- | --- |
   | `MOTOR_CACHE_CONTROL_LIFECYCLE` | The master switch of the declaration lifecycle. | Off |
   | `MOTOR_CACHE_CONTROL_MAX` | The declaration table capacity. | 65536 |
   | `MOTOR_CACHE_CONTROL_TTL_MAX_S` | The TTL upper-bound clamp (in seconds). | 3600 |
   | `MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S` | The keeper period (in seconds, minimum 1 second). | 5 |

   A declaration is recorded only when the client **explicitly** carries `cache_control.ttl_s` (or the legacy `ttl`); the declaration releases the pin on expiry, and the keeper touches it for keep-alive when not expired.

7. Client request example.

   `X-Agent-Hint` is a base64url-encoded JSON object (the `=` padding can be omitted). It can be generated with the following command:

   ```bash
   HINT=$(python3 - <<'PY'
   import base64, json
   payload = {
       "session": {"session_id": "s-1001", "parent_session_id": "s-1000", "epoch": 1},
       "priority": {"level": 3, "reason": "critical_path"},
       "cache_control": {"type": "ephemeral", "ttl_s": 600}
   }
   print(base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("="))
   PY
   )
   ```

   `cache_control.type` supports only `ephemeral`; the deprecated `pin` is discarded. **Note that this is a silent degradation**:
   When old clients continue to send `pin`, the request still returns normally (HTTP 200), but the `pin` semantics no longer take effect, the KV may be evicted early,
   and there is no error awareness on the client side. Before upgrading, it is recommended to first count the existing `pin` traffic:

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep -cE \
     "Invalid cache_control\.type=.*dropping cache_control|X-Agent-Hint cache_control\.type=.*not engine-representable"
   ```

   The hit count is the amount of requests that still need to be migrated; also check the deprecated `kvc_lifecycle_config.pin_ttl_s` in the configuration:

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep -c "kvc_lifecycle_config.pin_ttl_s is deprecated"
   ```

   Send inference with the hint:

   ```bash
   curl http://<coordinator_ip>:<port>/v1/chat/completions \
     -H "Content-Type: application/json" \
     -H "X-Agent-Hint: ${HINT}" \
     -d '{
         "model": "<model_name>",
         "messages": [{"role": "user", "content": "hello"}],
         "max_tokens": 64,
         "temperature": 0
     }'
   ```

   When using hard priority, append the request header:

   ```bash
   -H "X-Strict-Priority-Token: <your-control-plane-token>"
   ```

### Verifying the Feature

1. **Check scheduling logs**: session affinity and priority information is appended to the `scheduled` line:

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep "scheduled role="
   ```

   Pay attention to the newly added fields:

   ```output
   ... prio=<level> aff=<hit|parent|fresh|stale|epoch|none|-> reason=<...> sp=<level>
   ```

   - The second request with the same `session_id` should show `aff=hit` (a child session reusing the parent instance shows `aff=parent`).
   - A new session (`fresh`) under balanced placement should show the affinity INFO line `placement=balanced`.
   - Requests carrying a hint should show the `prio=` / `reason=` backfill; for trusted hard-priority requests, `sp=` is non-empty.

2. **Verify session stickiness**: send two consecutive requests with the same `session_id`; both should be scheduled to the same `instance=` (`aff=hit`).

3. **Verify finalize release**: first let the session hit `aff=hit`, then report finalize:

   ```bash
   curl http://<coordinator_ip>:<port>/agent-status \
     -H "Content-Type: application/json" \
     -d '{"session": {"session_id": "s-1001"}, "agent_status": {"state": "finalize"}}'
   ```

   The expected return is HTTP 200 with `applied=true`; a subsequent request with the same `session_id` should return to `aff=fresh`. Query the status:

   ```bash
   curl "http://<coordinator_ip>:<port>/agent-status?session_id=s-1001"
   ```

4. **Verify priority reservation**: after enabling reservation, drive normal traffic close to `max_requests`; normal requests start returning HTTP 429, while requests with `priority.level >= priority_admission_level` still return 200.

5. **Verify the shared table across workers**: after enabling `MOTOR_SESSION_AFFINITY_SHARED=1`, in a multi-worker deployment, hits for the same session on different workers should stay consistent (log `aff=hit`). If the affinity table is degraded to in-process, the log shows `shared session affinity table unavailable ... falling back to in-process table`.

## Tuning Suggestions

| Scenario | Key Parameters | Suggested Value | Description |
| --- | --- | --- | --- |
| Multi-turn session reuse first | MOTOR_SESSION_AFFINITY + MOTOR_SESSION_AFFINITY_SHARED | Both enabled | The shared table guarantees stickiness across multiple workers/restarts; otherwise hits can only occur within a single worker. |
| Many concurrent new sessions, avoiding skewed placement | MOTOR_SESSION_AFFINITY_PLACEMENT | balanced | Spread evenly by pinned session count + in-flight load; when `policy` is already in use, observe the `aff=fresh` distribution after switching. |
| Protecting critical paths under overload | priority_reserve_ratio + priority_admission_level | Reserve 0.1–0.3 | The larger the reservation, the smaller the quota available to normal requests; evaluate together with the total capacity. |
| Avoiding overloaded instances on the scheduling side | priority_load_threshold | Set according to the instance capacity (for example 8192) | Too small causes frequent filtering and fallback to the original list; too large makes the threshold ineffective. |
| Long-session cache keep-alive | cache_control.ttl_s + MOTOR_CACHE_CONTROL_SWEEP_INTERVAL_S | TTL by session activity interval, sweep 5s | The larger the TTL, the longer the pin is retained, occupying affinity table capacity. |
| Dense sessions with many state records | agent_status_config.max_sessions + session_ttl_s | Set by session concurrency and duration | Bounded LRU; the oldest records are evicted when the limit is exceeded. |

>[!NOTE] Note
>The above values are based on general experience; the actual optimal values depend on the model, instance scale, and traffic characteristics, and it is recommended to determine them through stress testing in a pre-production environment.

## FAQ

### Requests Do Not Carry X-Agent-Hint (Log aff=none, No Priority)

**Problem Description**

The Agent framework has been integrated, but in the `scheduled` log, `aff` is always `none` and `prio=` is empty, and no priority or cache declaration is visible.

**Cause Analysis**

The hint signal is produced by the agent-hint plugin on the Agent framework (harness) side; if the plugin is not installed or enabled, requests do not carry `X-Agent-Hint`, and Motor processes them with baseline scheduling.

**Resolution Steps**

1. Following [Integrating with Agent Frameworks](#integrating-with-agent-frameworks-harness-plugins), install and enable the agent-hint plugin (DSH/LangChain/Hermes/Pi/Dify) on the corresponding harness side.
2. Confirm that the plugin injects `X-Agent-Hint` only into mainline model requests (it is normal that auxiliary calls such as context compression and title generation are not injected).
3. View or capture packets to confirm that the request carries the `X-Agent-Hint` header; if multiple producers are enabled at the same time, disable the redundant plugins to avoid competing for the same request header.

### Affinity Does Not Take Effect at All After Enabling (No aff= Change in Logs)

**Problem Description**

After setting `MOTOR_SESSION_AFFINITY=1`, the `aff=` in the `scheduled` log still stays at `-` / `none`.

**Cause Analysis**

Environment variables are read when the Coordinator starts, and do not take effect without a restart; or the environment variable was written into the wrong section (it should be written into `motor_coordinator_env`).

**Resolution Steps**

1. Confirm that `motor_coordinator_env` in `env.json` contains `MOTOR_SESSION_AFFINITY`.
2. Restart the Coordinator (delete the Pod in K8s or trigger a rolling restart).
3. Confirm that the request carries `session_id` (`X-Agent-Hint` or the legacy `agent_hint`), otherwise `aff=none`.

### The Same Session Frequently Misses in a Multi-Worker Deployment

**Problem Description**

Only some requests with the same `session_id` hit, and `aff=hit` is unstable.

**Cause Analysis**

When the shared table is not enabled, each inference worker process holds its own in-process affinity table and can only see the pins it records itself.

**Resolution Steps**

1. Set `MOTOR_SESSION_AFFINITY_SHARED=1` and restart the Coordinator.
2. Confirm that `/dev/shm` in the container is writable; if the log shows `shared session affinity table unavailable ... falling back to in-process table`, check the mount and permissions of `/dev/shm`.

### Falls Back to the In-Process Table After Starting with MOTOR_SESSION_AFFINITY_SHARED=1

**Problem Description**

The log shows `session affinity shm reset ...` or `shared session affinity table unavailable`.

**Cause Analysis**

`/dev/shm` is not writable, the layout file left over from an old version is judged as stale, or importing the shared table module fails.

**Resolution Steps**

1. Check whether `/dev/shm` is writable: `ls -ld /dev/shm`.
2. `session affinity shm reset` is a normal warning for layout upgrade/residual cleanup, and the new table is rebuilt; if it keeps occurring, check whether multiple instances share the same `MOTOR_SESSION_AFFINITY_SHM_KEY`.

### priority_reserve_ratio Is Configured but High-Priority Requests Still Get 429

**Problem Description**

After reservation is enabled, high-priority requests are still rejected by rate limiting.

**Cause Analysis**

The request's `priority.level` does not reach `scheduler_config.priority_admission_level`; or the `priority` carried in the request body is not recognized (priority is parsed only from the `X-Agent-Hint` header; the request body is not read).

**Resolution Steps**

1. Confirm that `priority.level` in `X-Agent-Hint` is ≥ `priority_admission_level`.
2. When unconditional bypass is needed, use the strict trust gate ([step 4](#step2)) and carry the correct `X-Strict-Priority-Token`.
3. Confirm that `rate_limit_config.enable_rate_limit=true` and that the reservation ratio has taken effect via hot update (observe the `priority_reserve=` log).

### Hard Priority Is Stripped

**Problem Description**

The log shows `strict_priority` being set to empty / WARN, and the request does not take the bypass path.

**Cause Analysis**

`strict_priority_config.enabled=false`, `tokens` is empty, or `X-Strict-Priority-Token` does not match.

**Resolution Steps**

1. Confirm that `strict_priority_config.enabled=true` and `tokens` is non-empty (otherwise startup validation reports an error).
2. Confirm that the `X-Strict-Priority-Token` request header exactly matches the configuration (case and whitespace).
3. After rotating tokens via hot update, old tokens become invalid immediately, and the client must be updated accordingly.

### /agent-status Returns 404 or 400

**Problem Description**

Calling `/agent-status` reports 404 or 400.

**Cause Analysis**

When `agent_status_config.enabled=false`, the endpoint is not registered (404); a missing `session_id` / `agent_status`, non-JSON, or non-UTF-8 body is a structural error (400).

**Resolution Steps**

1. Set `agent_status_config.enabled=true` and restart the Coordinator.
2. The request body must be a valid JSON object and contain both `session.session_id` and `agent_status`.
3. Field-level malformation (such as an invalid `state`) returns HTTP 200 + `applied=false` + WARN, which is expected behavior and does not fail.

### cache_control.type=pin of Old Clients Silently Fails After Upgrade

**Problem Description**

After the upgrade, requests still return HTTP 200, but the session's KV retention/affinity is not as effective as before the upgrade, and the client has no error at all.

**Cause Analysis**

`cache_control.type` has been converged to support only `ephemeral`, and `pin` has been removed. When an old client sends `pin`, it does not fail; instead, the entire `cache_control` is discarded (body channel) or the declaration is ignored (`X-Agent-Hint` channel), which is a **silent degradation**: the pin semantics are lost, the KV may be evicted early, and the client is unaware.

**Resolution Steps**

1. Before upgrading, count the existing `pin` traffic using logs.

   ```bash
   kubectl logs -n <namespace> <coordinator-pod> | grep -cE \
     "Invalid cache_control\.type=.*dropping cache_control|X-Agent-Hint cache_control\.type=.*not engine-representable"
   ```

2. Change the client's `cache_control.type` to `ephemeral`; for longer retention, explicitly carry `ttl_s` ([60, 3600]).
3. If `kvc_lifecycle_config.pin_ttl_s` remains in the configuration, it is ignored and a `deprecated and ignored` warning is printed; it can be cleaned up as well.

### cache_control Declarations Do Not Keep Alive / Are Released Early

**Problem Description**

`ttl_s` is set, but the pin is still evicted by LRU, or the affinity disappears after the declaration expires.

**Cause Analysis**

What this feature delivers is **affinity TTL**, which only maintains the routing table LRU and the pin lifecycle, and does not change the engine-side KV eviction policy; `ttl_s` is explicitly clamped to [60, 3600], and values outside this range are taken as the boundary values.

**Resolution Steps**

1. Confirm that the client explicitly carries `cache_control.ttl_s` (if not carried, it is not recorded, and the default LRU behavior applies).
2. Set the TTL within [60, 3600]; if a larger value is needed, adjust `MOTOR_CACHE_CONTROL_TTL_MAX_S`.
3. When real KV residency/replacement control is needed, wait for the engine-side block-level retain/offload/prefetch capability (currently a future capability).
