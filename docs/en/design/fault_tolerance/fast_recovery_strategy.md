# Engine Fast Recovery Execution Strategy Design

## Overview

Engine fast recovery has Motor coordinate the in-place restoration of the device, communication, and inference state of each DP, restoring the service while keeping the engine processes alive, saving the Pod restart and model loading time. Three strategies are currently supported:

| Strategy | Typical fault | Difference |
|------|----------|------------|
| HBM UCE fast recovery | HBM multi-bit uncorrectable error `0x80E01801` | Terminates in-flight requests and performs a single-round recovery, then waits for 1801 to clear |
| Token re-inference fast recovery | Lingqu link faults `0x00F1FEF5` / `0x08520003` | The first round recovers in-flight requests; after all DPs explicitly fail, terminates the requests and recovers the service again |
| No-fault-code fast recovery (no dedicated fault code) | Other software faults not hitting a dedicated code | Shares the two-round flow with token re-inference |

The three strategies share the same orchestration: pause new scheduling, validate the all-DP state, broadcast the recovery command, and poll the recovery result; they differ mainly in entry conditions, recovery rounds, and success criteria. For the HBM branch's engine-internal cleanup, see the [HBM UCE in-place fast recovery design](hbm_uce_recover.md).

## Decision Flow

```mermaid
flowchart TD
    A[Hardware alarms and engine fault reports] --> B{Common fast recovery conditions met?}
    B -->|No| C[Fault collection and regular recovery strategy selection]
    B -->|Yes| D{Fault classification}
    D -->|HBM UCE| E[Terminate in-flight requests, single-round recovery]
    D -->|Lingqu fault| F[Save request contexts, coordinate recovery and re-inference]
    D -->|No dedicated fault code| G[No-fault-code fast recovery, reusing the request recovery flow]
    E --> H[Confirm all DPs healthy and HBM alarms cleared]
    F --> I[Confirm all DPs healthy]
    G --> I
    H --> J{Recovery succeeded?}
    I --> J
    J -->|Yes| K[Restore instance scheduling]
    J -->|No| L[Escalate to engine relaunch or instance reconfiguration per the failure cause]
```

"Regular recovery strategy selection" in the figure means that when the fast recovery conditions are not met, Motor keeps waiting for fault collection and then selects DP scale-down, engine relaunch, or instance reconfiguration per the evidence and configuration. The handling of the three fast recovery branches is described below.

## Trigger Conditions

**Common conditions** (all must be satisfied to enter fast recovery)

- The instance is ACTIVE and has not started reconfiguration.
- The fault tolerance switch, the `enable_fast_recovery` master switch, and the corresponding branch switch are all on.
- All active DPs are UNHEALTHY, with no DEAD.
- No L4-or-above hardware faults exist. L4-L6 still follow the existing severe fault strategy.

**Evidence sources and timing**

- Hardware alarms come from the ConfigMap written by the DevicePlugin, and software faults from the engine's UNHEALTHY reported through the NodeManager. Both pieces of evidence jointly participate in the decision.
- Hardware codes alone do not trigger fast recovery immediately: L1-L3 hardware codes are recorded first and jointly judged once the software goes UNHEALTHY; 1801 alone with the engine still HEALTHY also does not trigger — wait for all DPs to become UNHEALTHY before entering the HBM branch.
- The first software UNHEALTHY removes the instance from scheduling while keeping in-flight connections, and starts the 120-second fault collection window. Once all active DP states arrive, the strategy is selected immediately; only an incomplete set waits until the timeout falls back to reconfiguration.

**When the common conditions are not met**, the regular recovery path applies: keep waiting for fault collection, then select DP scale-down (when enabled), engine relaunch, or instance reconfiguration per the evidence and configuration.

## Branch Selection

Motor classifies by fault code, without guessing the cause from a single highest-fault-severity value:

1. `0x80E01801` present -> HBM UCE fast recovery.
2. Otherwise `0x00F1FEF5` or `0x08520003` present -> token re-inference fast recovery.
3. Otherwise -> no-fault-code fast recovery.

- When 1801 and a Lingqu code appear together, HBM wins; other low-severity alarms (for example, `0x80E01809` not hitting a dedicated code) do not block fast recovery.
- When the corresponding branch switch is off, it does **not downgrade** to another fast recovery; once the software faults arrive, it goes to instance reconfiguration.
- Recoverable fault codes newly appearing during execution do not change this round's branch; they are left to the next round's planning. A late L4-or-above hardware fault blocks this round before issuance or before declaring success.

## Handling of the Three Branches

### HBM UCE Fast Recovery

- **Entry**: 1801 + software UNHEALTHY, with the fault range judged KV-recoverable by the engine.
- **Execution**: performs a single-round recovery with `abort=true` to terminate in-flight requests, preventing continued use of the contaminated KV.
- **Success**: all DPs HEALTHY, and 1801 cleared on all devices of the instance's nodes.
- **Failure**: codes cleared but the engine not recovered -> engine relaunch; code clearing timed out or evidence missing -> instance reconfiguration.
- **Notes**: request resumption is not promised; for KV classification and cleanup details, see the [HBM UCE in-place fast recovery design](hbm_uce_recover.md).

### Token Re-Inference Fast Recovery

- **Entry**: a Lingqu code + software UNHEALTHY.
- **Execution**: the first-round recovery command omits `abort`, and the engine recovers inference by recomputing the request contexts; only when all DPs explicitly report failure (`ft_state=failed`) for the same `request_id` is the second round with `abort=true` issued.
- **Success**: all engines HEALTHY, without waiting for the Lingqu codes to clear.
- **Failure**: escalates to engine relaunch; relaunch failure or another fault within the stability observation period -> instance reconfiguration.

### No-Fault-Code Fast Recovery

- **Entry**: software UNHEALTHY with no dedicated code hit and no severe hardware blocking.
- **Execution and wrap-up**: identical to token re-inference (at most two recovery rounds + engine relaunch fallback), with only an independent entry and switch.
- **Notes**: no-fault-code fast recovery means "the cause is unknown but in-place recovery can be attempted"; it must not be taken as proof of a specific cause such as memory exhaustion, nor does it restrict the specific software anomaly.

## Common Execution Orchestration

1. **Pause scheduling**: on the first software UNHEALTHY, remove the instance routing while keeping in-flight connections and HTTP flows, without prematurely interrupting requests.
2. **Real-time validation**: before issuance, confirm again that the instance is ACTIVE, all target DPs remain UNHEALTHY, and no severe hardware blocks; abandon this round if the state changed.
3. **Broadcast the recovery command**: generate a new `request_id` per round and issue it concurrently to all NodeManagers of the instance, which pass it through to the local engines.
4. **Poll the result**: query once per second by default, at most 120 seconds per round; a HEALTHY carrying a round identifier must belong to this round.
5. **Verdict**: all DPs HEALTHY means success; a DEAD, partial issuance failure, loss of contact, timeout, or all-DP explicit failure means failure. Token re-inference and no-fault-code fast recovery allow a second recovery round and terminate in-flight requests only on "all-DP explicit failure"; other failures add no rounds.

## Failure Fallback

After a fast recovery failure, escalate in order, without repeating fast recovery within the same round:

1. **Engine relaunch**: restarts all engines of the instance in place; the instance briefly goes INACTIVE and then recovers. All ranks restart together, avoiding communication group inconsistency; on relaunch failure, restart the container instead, with the node heartbeat triggering the Pod restart (effective in K8s deployments only).
2. **Instance reconfiguration**: the final fallback, stopping and reassembling the instance.
3. **Stability observation**: after token re-inference or no-fault-code fast recovery falls back to engine relaunch, the protection is lifted only when all engines are NORMAL and continuously healthy for `engine_relaunch_stability_sec` (default 60 seconds); another fault within the observation period goes directly to reconfiguration. With `enable_engine_relaunch` off, failure goes directly to reconfiguration.

## Deployment Scenario Support

| Deployment | HBM UCE fast recovery | Token re-inference fast recovery | No-fault-code fast recovery | Notes |
|----------|--------------|----------------|--------------|------|
| Kubernetes | Supported | Supported | Supported | Hardware fault codes come from the ConfigMap written by the DevicePlugin; software faults from the NodeManager reports |
| Docker (single-container / multi-container, no K8s) | Not supported | Not supported | Supported | Without the DevicePlugin and ConfigMap, Motor cannot get hardware fault codes |

The fast recovery execution itself does not depend on K8s: pausing scheduling, issuing the recovery command, polling status, and failure fallback are all done through the HTTP interfaces of Controller, NodeManager, and Coordinator, and work in Docker deployments too.

Two differences in Docker deployments:

- **Fault determination**: without hardware fault codes, 1801 and the Lingqu codes cannot be identified, nor can L4-or-above hardware faults block; real hardware faults can only show as engine UNHEALTHY and enter no-fault-code fast recovery.
- **Failure fallback**: without a Pod rebuild mechanism, failed fast recovery restarts the engine processes in place; on engine relaunch failure or with `enable_engine_relaunch` off, it goes to instance reconfiguration, and the container needs the user or the Docker restart policy to bring it up.

The NodeManager obtains the actually allocated card numbers through the deployment-template-injected `ASCEND_ALLOCATED_DEVICES` (the Pod annotation `huawei.com/Ascend910`) or `/dev/davinci*`, ensuring the hardware fault attribution and the HBM code-clearing check land on the correct devices.

## Configuration Items

The fast recovery switches are layered: `enable_fast_recovery` is the master capability switch, off by default, ensuring that environments not explicitly enabled still follow the regular recovery path after upgrades; the three branch switches are on by default and only decide which fault classes may use fast recovery after the master switch is on. To enable, change only the master switch; for an emergency stop, also turn off only the master switch, keeping the branch selection.

| Configuration | Default | Description |
|------|--------|------|
| `enable_fault_tolerance` | `true` | The fault tolerance master switch |
| `enable_fast_recovery` | `false` | The fast recovery master switch, off by default; the branch switches decide the strategy once on |
| `enable_hbm_uce_recovery` | `true` | The HBM branch switch |
| `enable_token_reinference` | `true` | The token re-inference branch switch |
| `enable_no_fault_code_recovery` | `true` | The no-fault-code branch switch |
| `fault_collection_timeout_seconds` | 120 seconds | The software fault collection window |
| `recovery_round_timeout_sec` | 120 seconds | The single-round wait for all DPs HEALTHY |
| `hbm_uce_clearance_timeout_sec` | 60 seconds | The HBM branch's code-clearing wait, also waited on engine failure |
| `recovery_poll_interval_sec` | 1 second | The status polling interval |
| `engine_relaunch_stability_sec` | 60 seconds | The stability observation period after a relaunch |

The overall protection budget defaults to 990 seconds (fault collection 120 + branch worst case 240 + max(instance assembly, engine relaunch) 600 + 30 seconds margin), used to suppress duplicate fault reports from heartbeat arbitration during recovery; it is not a single-round wait timeout.

## Related Designs

- [Token Re-Inference Fast Recovery Design](token_reinference.md)
- [HBM UCE In-Place Fast Recovery Design](hbm_uce_recover.md)
- [Reliability Capability Overview](overview.md)
- [FaultManager Design](fault_manager.md)
- [Scale-In P While Keeping D](scale_p2d.md)
