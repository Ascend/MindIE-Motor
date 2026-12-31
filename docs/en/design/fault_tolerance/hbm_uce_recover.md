# HBM UCE In-Place Fast Recovery Design

## Overview

HBM UCE fast recovery addresses HBM multi-bit uncorrectable errors (`0x80E01801`): the engine process does not exit; Motor works with the engine fault tolerance (FT) framework to restore the device and communication in place and clean the KV blocks contaminated by the fault, quickly restoring the inference service.

For the unified decision and branch selection of the three fast recoveries (HBM UCE, token re-inference, no fault code), see the [engine fast recovery execution strategy](fast_recovery_strategy.md); this document describes only the HBM branch.

## Modules

| Module | Description |
|------|------|
| Motor / Controller | Identifies 1801 and software UNHEALTHY, pauses scheduling, issues the recovery command, confirms the engine recovery and code-clearing result, and escalates to engine relaunch or instance reconfiguration on failure |
| Motor / NodeManager | Aggregates the engine states of each DP and reports them, broadcasts the recovery command to the local engine, and passes through statuses and errors |
| Engine FT framework | Detects Worker anomalies, pauses scheduling, saves snapshots, organizes Worker recovery and cross-DP voting |
| Ascend Worker recovery module | Stops the device, classifies UCE addresses, negotiates the cleanup plan, restores the device and communication, and zeroes the faulty KV blocks |
| KV management and scheduling | Maintains KV address ownership, block references, and the prefix cache, ensuring no dirty data is reused after recovery |
| CANN / driver / firmware | Provide fault address query, device stop and restore, low-level memory repair, and report alarms |
| MindCluster / DevicePlugin | Publish the device fault codes and recovery status to the ConfigMap; 1801 participates in branch selection |

## Fault Recovery Flow

<p align="center" markdown="1">
  <img alt="Fast recovery framework" src="../../../zh/imgs/hbm_uce_recover_framework.png" width="70%" />
</p>

<p align="center"><b>Figure 1 Fast recovery framework</b></p>

<div align="center" markdown="1">

```mermaid
sequenceDiagram
    participant C as Controller / FaultManager
    participant N as NodeManager
    participant E as EngineCore
    participant W as Worker / Ascend recovery module
    participant K as Scheduler / Connector
    participant H as DevicePlugin / ConfigMap
    W->>E: (1) anomaly report
    N->>E: (2) query FT status
    E-->>N: UNHEALTHY
    N->>C: (3) software fault report
    H-->>C: (4) hardware alarm 1801 (jointly triggered with the software fault)
    Note over C: Pause new scheduling, keep in-flight connections, wait for all DPs UNHEALTHY
    C->>N: (5) recovery command abort=true (one request_id for the round)
    N->>E: (6) pass through the recovery command
    Note over E: Prepare same-round recovery parameters, rebuild the EngineCore DP Gloo communication group
    E->>W: (7) recovery command, coordinate the KV cleanup plan
    W->>W: (8) stop, UCE classification and safing, plan consensus, device and communication restore, zero and sync
    W-->>E: this EngineCore's Workers recovered
    E->>K: (9) drain the old batch, receive the late KV states, clean references and cache indexes
    K-->>E: cleanup done
    E-->>N: (10) all-DP vote passed, HEALTHY
    N-->>C: all DPs HEALTHY
    Note over C,H: (11) check the all-device fault view of the instance's nodes; wait for 0x80E01801 to clear if present
    H-->>C: no 0x80E01801
    Note over C: Recovery service admission; Lingqu and no-fault-code fast recoveries do not wait for their own fault codes to clear
```

</div>

<p align="center"><b>Figure 2 HBM UCE fast recovery sequence</b></p>

1. **Fault detection**: the Worker catches the HBM UCE and reports it to EngineCore; EngineCore pauses scheduling and enters UNHEALTHY, and the NodeManager reports each DP's state to the Controller; the driver alarm 1801 is written to the ConfigMap via the DevicePlugin. Once both pieces of evidence arrive, the HBM branch is entered.
2. **Recovery command issuance**: on the first software fault report, new scheduling is paused immediately and in-flight connections kept; after all active DPs are UNHEALTHY, Motor issues the recovery command with `abort=true` to all NodeManagers of the instance, sharing one `request_id` for this round.
3. **Worker recovery**: the Worker stops the device, queries and classifies the UCE addresses, and confirms the fault range is entirely within registered KV storage; after the DPs negotiate a consistent faulty-block cleanup plan, it restores the device, the communication group, and the software state, and zeroes the faulty blocks per the plan.
4. **KV state cleanup**: EngineCore drains the old batch output, receives the late KV transfer results, cleans the related requests, references, and prefix cache, keeping the healthy cache.
5. **All-DP vote**: after all participating DPs pass the vote, EngineCore publishes HEALTHY and returns it to the Controller through the NodeManager; a HEALTHY carrying a round identifier must belong to this round.
6. **Verdict**: after the recovery, wait separately for the 1801 clear on all devices of the instance's nodes. Engine recovered and codes cleared -> done; engine failed but codes cleared -> engine relaunch; code clearing timed out or evidence missing -> instance reconfiguration.

This round covers all participating DPs of the instance, not the first Worker to report the error or a single faulty card. HBM terminates in-flight requests and performs a single-round recovery; a failure does not add a second round; when 1801 coexists with other recoverable fault codes, HBM wins (see the strategy document for the selection rules).

## Engine-Internal Handling

1. **Registering KV addresses**: at engine startup, each KV cache storage block is registered as an address range; at recovery, the fault addresses are looked up to find the owning KV blocks.
2. **Fault pause**: on detecting the anomaly, scheduling stops, a snapshot of the blocks in use before the fault is saved, and suspect caches are evicted.
3. **Classification and plan**: after the Worker stops the device, it determines whether the UCE addresses all fall within registered KV ranges, converts them to logical blocks, and negotiates a consistent cleanup plan within the same DP.
4. **Restore and clean**: after restoring the device, communication group, and software state, the storage byte ranges of the faulty blocks are zeroed per the plan; multiple views and aliases of the same storage are handled together.
5. **Wrap-up and vote**: EngineCore processes the old batch, late KV transfers, and request references, evicting the related prefix caches; HEALTHY is reported only after all DPs pass the vote.

In-place recovery is allowed only when the fault range can be fully mapped to KV storage; recovery is refused when addresses cannot be resolved, are outside KV, or the layout is unsupported. The engine-side recovery RPC returning only means the Worker phase completed; the EngineCore wrap-up, cross-DP vote, and Motor's code-clearing check remain independent subsequent criteria.

## Non-KV UCE

If the UCE addresses are legal but outside the registered KV storage, the Worker refuses in-place recovery: after all participating Workers finish classification, one device repair is attempted, and the engine is still made to exit with a failure, with Motor moving to engine relaunch or instance reconfiguration per the code-clearing result. This side branch does not clean KV, does not participate in the in-place recovery vote, and does not retry the device repair in later rounds.

## Recovery Principle and Success Criteria

The KV cache accesses HBM through virtual addresses. After a UCE, the engine stops the device, queries the fault addresses, and determines ownership; only faults that map to KV blocks are handled as HBM fast recovery. The actual memory repair is done by CANN, the driver, and the firmware; Motor neither implements nor verifies their internals.

Engine HEALTHY only means the engine-side recovery completed. Motor must also confirm that 1801 has been cleared on all devices of the instance's nodes: the code-clearing check covers all devices' alarms on the node, unrestricted by the instance's device ownership — a UCE from another instance on the same node also blocks the success verdict, and missing instance or node evidence counts as a validation failure.

The faulty KV data after recovery must not be reused; the device-side repair and isolation results still need separate evidence, and the low-level repair details must not be inferred from receiving HEALTHY alone.

## Design Constraints and Applicability

| Constraint | When satisfied | When not |
|------|--------|----------|
| Feature switches | FT, `enable_fast_recovery`, and `enable_hbm_uce_recovery` all on, with the P/D engines' own FT capabilities on | No HBM fast recovery; enabling DP scale-down alone cannot substitute |
| Fault type | 1801 present and the engine software UNHEALTHY, with the fault range judged KV-recoverable | Non-KV, unknown addresses, or severe hardware faults go to other recovery strategies |
| Execution state | All participating DPs converged to UNHEALTHY, with the Worker, EngineCore, and control channel alive | In-place recovery is impossible when DEAD, unreachable, or membership cannot be confirmed |
| Parallelism and layout | The actual DP/TP/PP topology and KV layout verified, and all Workers agree on address ownership and the cleanup plan | Unsupported layouts are refused outright; block mappings are not guessed |
| Physical repair | The low level can complete the memory repair and faulty-page isolation while the process lives | The engine votes on the actual result; residual 1801 blocks the success verdict |
| Cluster policy | The cluster does not preemptively evict business Pods within the recovery window | Check the fault scheduling policy first; eviction must not be dodged by hiding fault codes |
| Request semantics | Motor keeps in-flight connections; whether to terminate or resume is decided by the engine | HBM's single-round abort terminates requests; lossless resumption is not promised |

When deploying with FT and fast recovery enabled, coordinating the cluster and Motor recovery order with `fault-scheduling: external-force-pod-failed` is recommended; manually adjusting fault frequency policies in tests is not a production prerequisite. During recovery, Motor only pauses new scheduling, keeping the instance membership, workload, and HTTP flows; the HBM branch's recovery command carries `abort=true`, terminating in-flight requests on detecting HBM contamination, without promising resumption.

## Timeouts and Recovery Boundaries

| Control | Default | Effect |
|--------|--------|------|
| `enable_fast_recovery` | `false` | The master fast recovery switch, off by default; the HBM branch also needs `enable_hbm_uce_recovery` |
| `enable_hbm_uce_recovery` | `true` | The HBM branch switch |
| `hbm_uce_clearance_timeout_sec` | 60 seconds | The independent wait for 1801 to clear after the recovery, also waited on engine failure |
| `fault_collection_timeout_seconds` | 120 seconds | The software fault collection window; the strategy is selected as soon as the states arrive |
| `recovery_round_timeout_sec` | 120 seconds per round | The single-round wait for all DPs HEALTHY, with code clearing timed separately |
| `recovery_poll_interval_sec` | 1 second | The status polling interval |

FaultManager starts a unified timer at the first UNHEALTHY or DEAD report, and later reports do not reset the window. When all active DPs are UNHEALTHY, fast recovery is selected; when there is a DEAD and the remaining active DPs are all UNHEALTHY, DP scale-down is selected (when enabled); if the states do not arrive within 120 seconds, it falls back to reconfiguration. Only one real-time validation is done before issuing the fast recovery, with no extra wait.

HBM terminates in-flight requests and performs a single-round recovery, waiting at most 120 seconds; then it separately waits for code clearing, 60 seconds by default. Only failure with codes cleared escalates to engine relaunch (needs `enable_engine_relaunch`); code-clearing failure or relaunch failure leads to reconfiguration.

Motor computes the overall protection window as "collection window + the enabled branches' worst-case duration + max(instance assembly, relaunch) + 30 seconds margin", 990 seconds by default. The window suppresses duplicate fault reports from heartbeat arbitration during recovery; it is not the single-round HEALTHY wait timeout, nor a guarantee that request connections live to the window's end; at deployment, the engine's `engine_recovery_timeout_sec` is raised to no less than this budget.

## Observability and Acceptance

Correlate evidence by instance, process generation, DP identity, and the round's `request_id`, to avoid stitching two recovery rounds or an old process's state into one success:

- **Fault detection**: the Worker's actual anomaly, the engine's UNHEALTHY, and the device identity, fault code, and severity in the ConfigMap.
- **Recovery coordination**: the complete target DP set, the round's `request_id`, the UCE classification result, and the in-DP cleanup plan.
- **Engine recovery**: device repair, communication restore, KV cleanup, Scheduler/Connector wrap-up, and all DPs HEALTHY.
- **Hardware observation**: device-side repair/isolation events and ConfigMap alarm changes; 1801 on all devices of the instance's nodes must be cleared.
- **Service recovery**: the Worker and engine PIDs and Pod UIDs unchanged, and consecutive request results correct after recovery with no residual transfer anomalies.

Acceptance must cover at least: KV-recoverable faults, non-KV recovery refusal, partial DPs delayed or unreachable, cleanup failure, success after a delayed 1801 clear, failure on 1801 residual timeout, 1801 coexisting with Lingqu codes preferring HBM, ordinary alarms not blocking fast recovery, HBM failure with codes cleared leading to relaunch, code-clearing failure leading to reconfiguration, and consecutive multi-round UCE within the same process generation. A single successful API return, one HEALTHY, or successful inference after a rebuild is not enough to prove the in-place fast recovery passed; manual code clearing, restart, or cold reset are environment recovery operations and do not count as automated fast recovery results.

## Code Entries

- `motor/controller/fault_tolerance/engine_recovery/planner.py`: fast recovery strategy selection.
- `motor/controller/fault_tolerance/strategy/engine_ft/fast_recovery.py`: common issuance and status polling, plus the HBM / token re-inference / no-fault-code strategies.
- `motor/controller/fault_tolerance/engine_recovery/serving.py`: pausing scheduling and keeping in-flight connections.
- `motor/node_manager/core/engine_ft_manager.py`: engine FT state reporting and health probing protection.
- `motor/config/config_utils.py`: the overall recovery protection budget.
- vLLM `vllm/v1/fault_tolerance/engine_core_sentinel.py`: fault reporting, the recovery main flow, batch draining, and cross-DP voting.
- vLLM-Ascend `vllm_ascend/worker/sentinel/`: device stop, UCE classification, plan consensus, KV address registration and cleanup, and EngineCore-side wrap-up.

## Related Designs

- [Token Re-Inference Fast Recovery Design](token_reinference.md)
- [Engine Fast Recovery Execution Strategy](fast_recovery_strategy.md)
- [Reliability Capability Overview](overview.md)
- [FaultManager Design](fault_manager.md)
- [Scale-In P While Keeping D](scale_p2d.md)
