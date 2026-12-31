# Coordinator Self-Circuit-Breaking Requirements Design Document

## 1. Requirement Background and Purpose

### 1.1 Background

MindIE Motor's Coordinator handles request routing, forwarding inference requests to the backend inference instances (P/D/U). In production, inference instances may fail due to process crashes, OOM, network partitions, and so on.

The traditional approach relies on the Controller perceiving the fault and pushing instance change events (SET/DEL), after which the Coordinator stops routing to the faulty instance. This chain has the following problems:

- **Depends on Controller availability**: if the Controller itself fails, the Coordinator cannot receive fault notifications and keeps routing to the bad instance.
- **PD-disaggregated request loss**: in a 1P1D deployment, once a request has chosen the PD-disaggregated route and a D-instance fault leaves no available D instance, the request cannot complete inference and is lost directly. After the Controller removes the D instance, new requests can take other routes, but the in-flight requests cannot be recovered.

### 1.2 Purpose

Introduce a **self-circuit-breaking mechanism** inside the Coordinator so that it can proactively isolate faulty instances based on request success/failure and active liveness probing, and downgrade requests to a single P or U instance to complete inference when the D pool is exhausted. Specific goals:

- **Fast isolation**: break the circuit immediately after consecutive failures reach the threshold, routing no more to the faulty instance.
- **Automatic recovery**: automatically retry recovery after the circuit timeout; lift the breaking once the instance returns to normal.
- **Controller independence**: during a Controller outage, the Coordinator can still correctly avoid bad instances.
- **PD-disaggregated downgrade preserves requests**: when all D instances are broken, automatically downgrade to a single P or U instance to complete inference, avoiding request loss and guaranteeing business availability.

## 2. Architecture Design

### 2.1 Overall Architecture

![Circuit breaking overall architecture](../../zh/imgs/circuit_breaker_arch.png)

> Process ownership: the circuit-breaking hub is in the `AsyncSchedulerServer` of the **Mgmt process** (no separate Scheduler subprocess). For the state machine and ZMQ PUB semantics, see the [scheduling hot path Rust refactor](coordinator_scheduler_rust.md). The final gate of the hot path is the `flags.BLOCKED` of the schema-4 SHM slot: Worker allocate CAS rejects when OPEN.

Circuit breaking involves two roles inside the Coordinator:

| Role | Component | Responsibility |
|---|---|---|
| Circuit-breaking control | `_SchedulerRequestDispatcher` | Updates the circuit state from business reports and probe results, writing to SHM and broadcasting over PUB |
| Instance liveness probing | `CircuitBreakerProber` | Manages periodic probing, recovery timers, and the HTTP clients, returning probe results to the circuit-breaking control module |
| Circuit-breaking executor | `InferenceWorker` (`SchedulerClient`) | Reports request success/failure, caches the circuit state locally, skips broken instances when routing; re-validates BLOCKED via CAS |

The **Controller** pushes instance changes through `POST /instances/refresh`. SET only clears the circuit state of removed instances in the snapshot.

**Inference Instances** are the inference instances that finally receive requests (P instances handle Prefill, D instances handle Decode, and P or U instances handle full inference during downgrades).

### 2.2 Circuit State Machine

Each inference instance has an independent circuit state machine with the following transitions:

```text
Normal (CLOSED)
    |
    |  Consecutive failures reach the threshold (default 3) or active probing confirms failure
    v
Broken (OPEN)---- recovery probe succeeds ----> Normal (CLOSED)
    |                                            ^
    |  Business success meeting early recovery    |
    +--------------------------------------------+
```

- **Triggering the break**: consecutive failure reports reach the threshold, immediately entering OPEN.
- **Active probing**: Mgmt periodically checks the CLOSED instances in the available pool. Recent business success does not skip probing, and no duplicate probe task starts for an instance that already has one.
- **Recovery probing**: OPEN instances wait `probe_interval_s` before probing. The break is lifted only when all endpoints return 200; a failure waits the same interval and retries. For the configuration, see the [parameter description](../../zh/user_guide/configuration/config_reference.md).
- **Early recovery**: only when the break was triggered by business failures, the recovery probe has not yet failed, and the instance is not paused can a business success report lift the break early.
- **Instance removal**: DEL, instances removed by SET, and the old instance replaced by an ADD with the same name all clear the circuit records.

### 2.3 State Synchronization Mechanism

The Mgmt control plane is the **authoritative source** of the circuit state; the `InferenceWorker` side maintains an **eventually consistent local cache**, and the SHM `BLOCKED` is the final gate of allocate:

- The `InferenceWorker` reports success/failure asynchronously, fire-and-forget, through `SchedulerClient`, without blocking the request path.
- After an Mgmt state change, it broadcasts `{instance_id, open/closed}` to all Workers over **ZMQ PUB/SUB** and mirrors it to the `BLOCKED` flag of the corresponding schema-4 SHM slot.
- On receiving the broadcast, the Worker updates the local `_cb_blocked_instances` set, which subsequent routing reads directly, without remote queries.

### 2.4 PD-Disaggregated Downgrade Design

In a 1P1D deployment, when all D instances are broken, the `UnifiedPDRouter` detects that the D pool has no available instance and downgrades the request to `PDHybridRouter`, where a single P or U instance completes the full inference.

The downgrade has three cases:

| Case | Trigger | Handling |
|---|---|---|
| Non-streaming downgrade | Non-streaming request, D pool exhausted | Resends the original prompt to a P/U instance and waits for the full response |
| Streaming restart | Streaming request, HTTP 200 not yet committed, client has received no token | Resends the original prompt to a P/U instance and restarts the streaming output |
| Streaming resume | Streaming request, some tokens already returned to the client | Builds a resume request from the generated tokens and continues the streaming output on a P/U instance, transparent to the client |

## 3. Sequence Descriptions

### 3.1 Basic Circuit-Breaking Sequence

![Basic circuit-breaking sequence](../../zh/imgs/circuit_base_seq.jpg)

**Flow:**

1. An external client sends an inference request; after the Worker selects an instance, the instance returns a fault.
2. The Worker reports the fault to the Mgmt control plane (the 1st time); the failure count +1, and the Worker retries.
3. After consecutive fault reports reach the threshold (the 3rd time), Mgmt triggers the break:
   - Marks the instance OPEN.
   - Schedules the recovery probe per `probe_interval_s`.
   - Broadcasts the **circuit opened** event over ZMQ PUB.
4. The Worker receives the broadcast, updates the local circuit state, and skips the instance in subsequent routing.
5. After all endpoints' recovery probes succeed, Mgmt lifts the break, broadcasting the **circuit closed** event and clearing the SHM `BLOCKED`.
6. The Worker updates the local state and resumes normal routing.

> After a business-failure-triggered break, an in-flight request's success report can lift it early, before the first recovery probe fails.

### 3.2 PD-Disaggregated Downgrade Colocation Sequence

![PD-disaggregated downgrade colocation sequence](../../zh/imgs/circuit_fallback_seq.jpg)

**Flow:**

1. An external client sends an inference request; the Worker selects the PD-disaggregated route and a D instance; the D instance returns a fault.
2. The Worker reports the D-instance fault x3 consecutively; Mgmt breaks that D instance, broadcasting the **circuit opened** event and setting the SHM `BLOCKED`.
3. The Worker updates the local circuit state and, on retry, finds no available instance in the D pool.
4. The Worker triggers the downgrade logic and selects the downgrade method per the current request state:
   - **Non-streaming**: resends the full prompt to a P instance and waits for the full response.
   - **Streaming with no token returned**: resends the full prompt to a P instance, outputting in streaming mode.
   - **Streaming with tokens returned**: builds a resume request from the generated tokens and continues the streaming output on a P instance.
5. The Worker selects a P instance, completes the inference, and returns the result to the external client.

## 4. Key Design Decisions

### 4.1 Centralized Circuit-State Management, Local Cache Consumption

The circuit state is maintained centrally by Mgmt, ensuring a consistent view across Workers. The Worker maintains only a shadow cache locally; routing decisions incur no extra RPC. The final gate of allocate is the SHM CAS seeing `BLOCKED`.

### 4.2 Asynchronous Fire-and-Forget Reporting

The Worker's success/failure reporting runs asynchronously through `asyncio.create_task`, in parallel with request handling, introducing no extra latency.

### 4.3 Active Probing and Fault Confirmation

When an EngineCore hangs, requests may wait indefinitely and the Worker temporarily has no failure to report. Within the first 5 seconds of each cycle, Mgmt probes instances staggered (pro-rated within the period when it is under 5 seconds), probing an instance's endpoints concurrently, with re-verification only for ordinary anomalies. The request parameter `timeout_s` of vLLM generation probes is taken from `circuit_config.probe_timeout_s`. The HTTP read timeout adds 5 seconds on top, for the engine to return the timeout reason.

SGLang uses `GET /health`. vLLM uses `GET /health_generate`; when an endpoint first returns 404 or 405, that round switches to `GET /health`, which is used thereafter. Circuit breaking, lifting, and probe pausing (`recovery_paused`) all keep the cache, re-identifying only after the instance is deleted, re-registered, or its endpoint set changes.

If the Coordinator cannot initialize the probe client, it warns and skips this round, keeping the circuit state and counts. OPEN instances retry after `probe_interval_s`.

**Active probing of CLOSED instances**

| Endpoint result | Handling |
|---|---|
| 200 | The endpoint is normal; no re-verification needed |
| 503 with `reason` being `engine_dead`, `sleeping`, or `scaling` (with no valid `reason`, `currently scaling` in `error` is classified as `scaling`) | Break immediately, no re-verification |
| 503 with `reason` being `probe_timeout`, or the wait for response headers times out | Break immediately, no re-verification |
| HTTP responses other than the above, connection failures, or other anomalies | Re-verify every 1 second, at most twice |

With multiple endpoints in the same round, any endpoint meeting an immediate-break condition breaks the whole instance; only ordinary anomalies need re-verification. During re-verification, if all endpoints' final results are 200, stop; if an immediate-break result appears, break directly. Re-verification stops when the instance leaves the available pool, its endpoints change, or it is already broken.

**Recovery probing of OPEN instances**

The break is lifted only when all endpoints' final results are 200. On a probe failure, the instance stays OPEN. After the round ends, wait `probe_interval_s` before probing again, with no within-round re-verification.

Active probing is independent of the request failure counting; both set the SHM `BLOCKED` flag and broadcast the state from Mgmt. The break blocks new scheduling; already-dispatched requests may still have to wait for the engine to recover.

### 4.4 Instance Refresh and Circuit State

SET clears only the instance IDs no longer in the snapshot. When ADD replaces a same-name instance with a new ID, the old ID's circuit records and SHM `BLOCKED` are cleared. A same-ID refresh keeps the circuit state.

During `PAUSE` or `recovery_paused`, probing stops, business success and failure reports are ignored, and the circuit state and counts are kept. After the pause ends, CLOSED instances resume probing on the original cycle, and OPEN instances immediately initiate recovery probing. When endpoints change, OPEN instances also immediately re-probe.

### 4.5 Streaming Downgrade Transparent to the Client

In the streaming resume case, the `Rescheduler` caches the generated token information and builds a resume request on a P instance; the client continues receiving subsequent tokens without noticing, with no connection interruption.
