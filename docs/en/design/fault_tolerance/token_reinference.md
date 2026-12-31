# Token Re-Inference Fast Recovery Design

## Overview

The core of token re-inference is not saving the KV cache, but saving the request's token sequence. On a fault, the engine preempts in-flight requests from the running queue back to the waiting queue, releasing KV blocks, computation progress, and in-flight outputs and other derived state, keeping only the input tokens and confirmed output tokens in the request object; after the device and communication are restored, the scheduler re-prefills with these tokens, rebuilding the KV cache, and continues sampling from the last token of the original context. Throughout, the engine process, request objects, and HTTP connections all stay alive; the client needs not resubmit the request and receives no duplicate tokens.

Token re-inference shares fault detection, recovery orchestration, and cross-DP voting with [HBM UCE fast recovery](hbm_uce_recover.md). Token re-inference is triggered by Motor's first-round recovery command omitting `abort`, causing the engine to retain and recompute in-flight requests; HBM UCE fast recovery carries `abort=true` in the recovery command due to KV contamination, terminating in-flight requests and restoring the service after cleaning the faulty data. For strategy selection and failure fallback, see the [engine fast recovery execution strategy](fast_recovery_strategy.md).

## Modules

| Module | Description |
|------|------|
| Controller / FaultManager | Aggregates software and hardware faults, pauses instance admission, issues recovery commands by round and judges results; the first round does not set `abort`, and only when all DPs explicitly fail does it initiate a second round with `abort=true` |
| Coordinator | Stops dispatching new requests to the faulty instance, keeps in-flight HTTP connections, and reopens scheduling after recovery |
| NodeManager | Polls the engine's `/v1/fault_tolerance/status`, reports each DP's health and `ft_state`; forwards recovery commands to the local engine through `/v1/fault_tolerance/apply` |
| EngineCore / EngineCoreSentinel | Catches inference-loop exceptions, preempts and retains in-flight requests, rebuilds the EngineCore DP communication group, drains the old batch, organizes Worker recovery and cross-DP voting, and wakes the inference loop after recovery |
| Scheduler / Request | Holds the request object (input and confirmed output tokens); on a fault releases KV/encoder cache and moves the request back to the waiting queue; after recovery recomputes the context KV per `num_computed_tokens=0` and continues |
| Worker / WorkerSentinel | Cleans request-level runtime state, rebuilds DP/TP CPU communication groups; on Ascend, stops and restarts the device, rebuilds process groups; releases the pre-fault KV transfer resources |

## Fault Recovery Flow

```mermaid
sequenceDiagram
    participant Q as Client / Coordinator
    participant C as Controller
    participant N as NodeManager
    participant E as EngineCore / Scheduler
    participant W as Worker
    Q->>E: Long-lived inference request, continuously outputting tokens
    W-->>E: Communication exception (Lingqu link fault)
    E->>E: on_fault: clear resumed, evict fault-step KV, preempt running requests back to waiting
    E-->>N: UNHEALTHY (/v1/fault_tolerance/status)
    N-->>C: Report each DP's state
    C->>Q: Pause new request admission, keep in-flight connections
    Note over C: Aggregate fault codes, wait for all active DPs UNHEALTHY
    C->>N: retry, same-round request_id, first round without abort
    N->>E: POST /v1/fault_tolerance/apply
    E->>E: _prepare_round: round naming, all-DP rendezvous, rebuild DP Gloo
    E->>W: handle_ft_command -> WorkerSentinel.retry
    W->>W: Stop and restart the device, clean request runtime state, rebuild DP/TP communication groups
    W-->>E: WorkerRecoveryResult
    E->>E: Drain the old batch, invalidate old KV transfers, MIN vote
    E->>E: HEALTHY, resumed.set()
    E->>E: Reschedule waiting requests, recompute P + confirmed output tokens' KV
    E-->>Q: Original connection continues outputting subsequent tokens
    E-->>N: HEALTHY
    N-->>C: All DPs HEALTHY
    C->>Q: Restore new request admission
```

The engine sets HEALTHY immediately after the local vote passes and wakes the inference loop, starting KV rebuilding; the Controller restores new request admission only after confirming all DPs healthy. The two separately control request continuation and instance scheduling.

## Engine-Internal Token Re-Inference Principle

### Core Idea

Token re-inference relies on the replayability of generation results: given the prompt and the generated token sequence, the model can recompute the KV at every context position and continue sampling from the next position after the last token. Therefore the engine does not need to save the KV cache, only the token sequence and the request semantics; KV, computation progress, and in-flight outputs are all derived state recomputable from the tokens.

Implementation-wise, token re-inference reuses the scheduler's existing request preemption and rescheduling paths: on a fault, requests go back to the waiting queue by normal preemption; after recovery, they are recomputed by normal prefill. What token re-inference adds is the `recompute` policy at fault time, the recovery command orchestration, and the Worker communication restoration.

The engine-side complete call chain:

```text
EngineCoreSentinel.on_fault()            # At fault time
+-- _clear_contaminated_blocks()         # Evict KV blocks the fault step may have written
+-- Scheduler._preempt_request()         # Release KV/encoder cache, num_computed_tokens=0, move back to waiting
+-- State report DIAGNOSING -> UNHEALTHY  # Visible to NodeManager polling

EngineCoreSentinel.retry()               # Recovery command from Motor
+-- _prepare_round()                     # This round's request_id, DP rendezvous, recovery store port
+-- [abort=true] finish_requests()       # Only the second round terminates requests and returns abort output
+-- _reinit_groups()                     # Rebuild the EngineCore DP Gloo communication group
+-- collective_rpc(handle_ft_command)    # Worker: stop/start the device, clean runtime state, rebuild DP/TP groups
+-- _drain_batch_queue()                 # Discard old token outputs, receive late KV transfer results
+-- all_reduce(MIN)                      # All-DP vote; any failure fails this round
+-- _mark_healthy()                      # HEALTHY, resumed.set()

busy_loop recovery
+-- Scheduler.schedule()                 # Re-prefill P + confirmed outputs, sample the next token
```

These four segments correspond to context preservation at fault time, communication rebuilding by the recovery command, old-state cleanup, and post-recovery recomputation and continuation.

### Preserving Context and Resetting Computation Progress

The inference loop is `EngineCoreProc.busy_loop` wrapped by `fault_tolerant_wrapper`. The Ascend Worker's device calls are protected by `fault_barrier_wrapper`, which on the first exception sets the Worker to faulted and discards the exception stack frames of fixed device tensors, after which the exception keeps propagating to the busy loop. The wrapper catches it and calls `EngineCoreSentinel.on_fault()`; `on_fault()` first clears the `resumed` event, making the busy loop stop at the recovery wait point for at most `engine_recovery_timeout_sec`.

The engine then preempts and retains in-flight requests; the Scheduler calls `_preempt_request()` for each request in the `running` queue:

- Releases the request's KV blocks and encoder cache.
- Sets the request state to `PREEMPTED`, `num_computed_tokens` to 0, clears `spec_token_ids`.
- Clears the output placeholders `num_output_placeholders`, marking the unconfirmed in-flight outputs stale.
- Inserts the request at the head of the waiting queue.

`on_fault()` also zeroes all requests' `num_in_flight_tokens` and `num_stale_output_tokens`. The fault step's in-flight outputs have been discarded with the recovery; zeroing means the scheduler does not wait for outputs that will never return.

Before preemption, `_clear_contaminated_blocks()` looks up the KV blocks by the token range the request may have written in the fault step (`num_computed_tokens - num_in_flight_tokens` to `num_computed_tokens - 1`) and evicts them from the prefix cache. Post-recovery recomputation will not hit unfinished or contaminated blocks; earlier complete prefixes can still be reused by the normal rules.

The branch that must terminate requests (for example, HBM UCE) is directed by Motor carrying `abort=true` in the recovery command; the engine calls `finish_requests(None, FINISHED_ABORTED)` during `retry()` and sends abort output to the client, not retaining the requests.

The request object itself is not destroyed; at fault time only the derived state from computation is reset:

| Request state item | Handling at fault time | Purpose |
|------------|--------------|------|
| Request ID, client_index, sampling_params | Kept | Preserves request semantics and the front-end connection |
| `prompt_token_ids`, `output_token_ids` (`all_token_ids`) | Kept | The complete context for recomputing KV after recovery |
| KV blocks, encoder cache | Released | KV is derived state, recomputable from the tokens |
| `num_computed_tokens` | Set to 0 | The scheduler re-prefills the full context |
| `spec_token_ids`, `num_output_placeholders` | Cleared | Discards unverified speculative tokens and unreturned output placeholders |
| `num_in_flight_tokens`, `num_stale_output_tokens` | Zeroed | Discards the fault step's in-flight outputs, avoiding blocking rescheduling |
| Request state and queue position | `PREEMPTED`, re-inserted at the waiting queue head | Prioritized for rescheduling after recovery |

After the state handling, the engine first sets itself DIAGNOSING and queries the Worker all2all mask, then sets UNHEALTHY to report. The NodeManager, polling `/v1/fault_tolerance/status`, sees UNHEALTHY and reports to the Controller. If the Worker executor is already unavailable, the state goes directly to DEAD, without entering re-inference.

### Retention Boundary of the Request Context

The request's token history is maintained by `Request.append_output_token_ids()`. Only sampling tokens accepted by the Scheduler are appended to `output_token_ids` and sent to the client with `EngineCoreOutputs.new_token_ids`. The recovery boundary is therefore clear:

- Confirmed tokens are the prompt plus the output tokens already appended to the request object, fully recomputed as `all_token_ids` after recovery.
- Unconfirmed state includes the fault step's unreturned samplings, speculative-decoding draft tokens, async-scheduler placeholders, and in-flight counts — all discarded.

During recovery, `_drain_batch_queue()` consumes the leftover async batches one by one: discarding their model token outputs, keeping only `kv_connector_output` and feeding it back to the Scheduler, and clearing `deferred_step`. The old step's sampling tokens do not mix into the new output after recovery.

Since the request object, the EngineCore process, and the front-end request were not terminated, the API Server side keeps holding the request and its HTTP output stream; after recovery, only new tokens need to be appended to the same request, and the client does not perceive the request being rebuilt.

### Recovery Execution Environment

After all active DPs are UNHEALTHY, Motor issues `instruction=retry` to all engines of the instance through the NodeManager, sharing one `request_id` for the round. EngineCore's `handle_command()` accepts only engines in UNHEALTHY, avoiding repeated recovery in a wrong state.

`retry()` proceeds in this order:

1. `_prepare_round()` uses the `request_id` as this round's recovery identity, filling in `dp_group_rank`, `dp_group_size`, `dp_master_ip`, and this round's `recovery_store_port`; the DPs rendezvous through `dp_store`, a timeout directly failing the round.
2. If this round carries `abort=true`, it first calls `finish_requests(None, FINISHED_ABORTED)` and sends abort output to the client, then continues recovery; the requests are not re-inferred.
3. `_recover_and_vote()` rebuilds the EngineCore DP Gloo communication group, resets the scheduling step count, then enters each Worker's `WorkerSentinel.retry()` through `collective_rpc("handle_ft_command")`.

The Worker side recovers in this order:

- Ascend-specific prerequisites: stop the device, re-verify whether the fault addresses belong to HBM KV UCE, release the old KV transfer resources; after all participants complete the teardown, restart the device and `reinit_process_group`.
- Common recovery: sync the device, clean the Worker-side request runtime state (`execute_model_state` and each request's model runner state), reset the EPLB async state, and clean the EP all2all communication buffers.
- Rebuild the DP/TP CPU communication groups, with ports negotiated through this round's recovery store; if DP scale-down was previously executed, replay the all2all mask of accumulated dead ranks.
- Restore the KV transfer resources; if an HBM KV UCE is verified on re-check, restore the ACL graph per the HBM branch, with the handling described in the [HBM UCE in-place fast recovery design](hbm_uce_recover.md).

During recovery, the Worker is in the `worker_faulted` isolated state; device operations fail directly, lifted only after a complete successful recovery. A mid-recovery failure sets `_requires_restart`, after which only an engine restart is possible.

After the Worker returns, the EngineCore drains the old batch and wraps up the KV transfers:

- `_drain_batch_queue()` discards the old token outputs and hands the still-in-flight `kv_connector_output` to the Scheduler.
- Refreshes the KV Connector handshake metadata, invalidating the pre-fault PD/pooled transfer references, including saved events, request tracking, and completion counts.
- PD requests in `WAITING_FOR_REMOTE_KVS` whose old transfers died with the fault: `num_computed_tokens` set to 0 and the transfer marked ended, handled by local recomputation after recovery.
- Releases the deferred free fences left by the fault step, preventing old blocks from being held forever.

Token re-inference does not proactively clear the prefix cache. Only when the Worker explicitly requires cleanup (for example, on a verified HBM KV UCE) is this DP's prefix cache cleared in the `abort=true` round.

Finally, each DP does a MIN all-reduce on the local recovery result: any EngineCore failure fails the whole round; only all successes enter `_mark_healthy()`. `_mark_healthy()` sets the state HEALTHY, sets the `resumed` event and reports, and the busy loop returns from `resumed.wait()` and re-enters the inference loop. On a single-round vote failure, the engine stays UNHEALTHY, waiting for Motor's next command; if the wait exceeds `engine_recovery_timeout_sec` without recovery, the busy loop re-raises the original exception, the engine process exits, and Motor handles the failure fallback.

### Rebuilding KV and Continuing

After `resumed.set()`, the busy loop returns to `Scheduler.schedule()`. The requests preempted at fault time are already in the waiting queue and satisfy the rescheduling conditions: state `PREEMPTED`, `num_computed_tokens=0`, stale/in-flight counts 0, `spec_token_ids` empty. The Scheduler therefore treats them as requests needing full prefill.

Taking input P and pre-fault confirmed outputs `[t1, t2, t3]`, `request.all_token_ids` is `P + [t1, t2, t3]`. After recovery:

1. The scheduler queries the prefix cache by `all_token_ids`, reusing healthy prefixes directly; the misses (at least including the last token) are recomputed by normal chunked prefill. The fault step's blocks have been evicted and will not hit dirty data.
2. After prefilling to the sequence end, it samples the next token `t4`; `append_output_token_ids(t4)` appends `t4` to the request object, and `EngineCoreOutputs` carries only `t4`.
3. The front end receives `t4` on the original request and original HTTP connection, continuing to receive `t5...`; `t1` through `t3` already exist in the request history and are not resent.

This is the origin of the name "token re-inference": the engine does not restore the KV, but re-pushes the token sequence through the model, rebuilding the context KV identical to before the fault, then continues generating from the next position of the original context.

If a request was already normally preempted before the fault (for example, insufficient memory), it was already in the waiting queue with `num_computed_tokens=0`, and is recomputed by the same rules after recovery.

## Trigger Conditions and Configuration

| Condition | Requirement |
|------|------|
| Motor switches | Enable `enable_fault_tolerance`, `enable_fast_recovery`, plus the corresponding `enable_token_reinference` or `enable_no_fault_code_recovery` |
| vLLM engine configuration | Set `enable_fault_tolerance=true` in the Prefill and Decode `engine_config`, and configure `cpu_distributed_timeout_seconds` and `additional-config.npu_op_timeout_seconds`; see the example below for the full hierarchy |
| Execution state | All active DPs UNHEALTHY, the engine process and control channel available, and no L4-or-above hardware faults |
| Communication environment | The underlying link and backend communication are recoverable |
| Connection timeouts | The client, proxy, and Coordinator timeouts cover the fault detection and recovery window |
| Cluster scheduling | Business Pods stay alive during recovery; use `fault-scheduling: external-force-pod-failed` to coordinate the recovery order |

In `user_config.json`, merge the following into the existing Prefill and Decode engine configurations. Token re-inference acts only on Decode's Lingqu network faults, but Prefill must also enable engine FT, otherwise an HBM UCE on the Prefill side cannot be recovered in place.

```json
{
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "fault_tolerance_config": {"request_failure_policy": "recompute"},
      "additional-config": {
        "npu_op_timeout_seconds": 30
      }
    }
  },
  "motor_engine_decode_config": {
    "engine_type": "vllm",
    "engine_config": {
      "enable_fault_tolerance": true,
      "cpu_distributed_timeout_seconds": 30,
      "fault_tolerance_config": {"request_failure_policy": "recompute"},
      "additional-config": {
        "npu_op_timeout_seconds": 30
      }
    }
  }
}
```

`engine_config` maps to the vLLM native startup arguments; the example corresponds to `--enable-fault-tolerance --cpu-distributed-timeout-seconds 30 --additional-config '{"npu_op_timeout_seconds":30}'`. The continuation behavior is controlled by Motor's recovery command: the first-round `retry` omits `abort`, and the engine retains and recomputes in-flight requests. The Controller's same-named `fault_tolerance_config` controls Motor's recovery strategy, and the NodeManager's same-named section controls the engine state polling. For the configuration namespaces, see the [configuration reference](../../../zh/user_guide/configuration/config_reference.md).

At deployment, Motor automatically raises the engine's `fault_tolerance_config.engine_recovery_timeout_sec` to no less than the overall protection budget (default 990 seconds), ensuring the busy loop does not exit early during fault collection and the two recovery rounds; vLLM 0.34.0 must apply the Deployer's recompute patch and explicitly configure `fault_tolerance_config.request_failure_policy="recompute"`, otherwise the default `fail` terminates requests early. Other engine versions must confirm field support. For the budget composition, see the [engine fast recovery execution strategy](fast_recovery_strategy.md).

The PD scenario also depends on vLLM-Ascend cleaning the old KV transfer state after the transfer rebuild and converting the retained `WAITING_FOR_REMOTE_KVS` requests to local recomputation; vLLM's request-retention patch itself does not provide this backend recovery capability.

The Controller selects the token re-inference strategy by the Lingqu fault codes `0x00F1FEF5` / `0x08520003`. In the Ascend 950PR&950DT products' self-verification environment, the DevicePlugin cannot perceive Lingqu fault codes, so it enters `GenericFastRecoveryStrategy` based on the engine's UNHEALTHY, completing the re-inference with the same request recovery mechanism.

Cross-node link fault verification uses one Decode instance spanning two nodes: two Pods on different nodes, DP=2, TP=2, PP=1, with EP enabled, so the inference communication covers the link where the fault is to be injected.

## Recovery Rounds and Failure Handling

The first-round recovery command omits `abort`, and the engine retains and recomputes in-flight requests. Only when all DPs explicitly report `ft_state=failed` for the same `request_id` is a second round initiated with `abort=true`. The second round first terminates all in-flight requests and returns abort output to the client, then performs the device and communication recovery, aiming to restore the service.

On DEAD, issuance failure, loss of contact, or timeout, it directly goes to engine relaunch or instance reconfiguration per the configuration. If an L4-or-above hardware fault appears during execution, the framework re-validates the fault state before issuing the command and at the round's end, judging the fast recovery failed and going to instance reconfiguration.

Token re-inference and no-fault-code fast recovery use all DPs HEALTHY as the engine recovery success condition, without waiting for the Lingqu fault codes to clear. The software fault collection window defaults to 120 seconds, and the single-round recovery wait to 120 seconds; the connection timeouts must be configured per the fault detection and total recovery duration.

## Verification Method

Send long requests to the cross-node Decode instance and inject a link fault during continuous generation: on the Atlas 800I A3 SuperPoD server, shut down the 400G port of the corresponding L1 switch; on the Ascend 950PR&950DT products, shut down one out-of-frame port of NPU 1213.

Check the following results by business request ID and recovery `request_id`:

1. All participating DPs report UNHEALTHY; the Controller initiates the first-round recovery without `abort` set.
2. The Workers finish recovery, all DPs pass the vote, and the Controller confirms the engine recovered.
3. The engine process, requests, and connections stay alive; the original request briefly pauses and then continues outputting and completes normally.
4. The output tokens before and after the fault are continuous and non-duplicated; the post-recovery KV does not reuse the fault step's blocks.
5. New requests infer normally after recovery; repeated faults and partial-DP recovery failures fall back per the predetermined strategy.

## Code Entries

- Motor `motor/controller/fault_tolerance/engine_recovery/planner.py`: fast recovery strategy selection by fault code.
- Motor `motor/controller/fault_tolerance/strategy/engine_ft/fast_recovery.py`: recovery orchestration, round control (`abort_rounds`), all-DP failure verdict, and result fallback.
- Motor `motor/controller/fault_tolerance/engine_recovery/serving.py`: instance scheduling state and in-flight connection management.
- Motor `motor/node_manager/core/engine_ft_manager.py`: engine FT state polling, `ft_state` reporting, and recovery command forwarding.
- Motor `motor/common/http/engine_ft_client.py`: the `/v1/fault_tolerance/status` and `/v1/fault_tolerance/apply` clients.
- vLLM `vllm/v1/fault_tolerance/engine_core_sentinel.py`: `on_fault()`, `retry()`, `_prepare_round()`, `_reinit_groups()`, `_recover_and_vote()`, `_drain_batch_queue()`, `_mark_healthy()`.
- vLLM `vllm/v1/core/sched/scheduler.py`: `_preempt_request()`, `update_from_output()`, `finish_requests()`.
- vLLM `vllm/v1/request.py`: storage of input and confirmed output tokens, in-flight output counts.
- vLLM `vllm/v1/worker/sentinel/gpu_worker_sentinel.py`: Worker-side `retry()`, `_clean_worker_state()`, and DP/TP communication group rebuild.
- vLLM `vllm/config/fault_tolerance.py`: the `engine_recovery_timeout_sec` configuration (auto-injected by Motor).
- vLLM-Ascend `vllm_ascend/worker/sentinel/npu_worker_sentinel.py`: Ascend device stop/restart, process group rebuild, and recovery isolation.
- vLLM-Ascend `vllm_ascend/patch/platform/patch_engine_core_sentinel.py`: KV transfer wrap-up, deferred free fence release, and prefix cache clearing conditions.

## Related Designs

- [Engine fast recovery execution strategy](fast_recovery_strategy.md)
- [HBM UCE in-place fast recovery design](hbm_uce_recover.md)
- [Reliability capability overview](overview.md)
- [FaultManager design](fault_manager.md)
- [Scale-in P while keeping D](scale_p2d.md)
