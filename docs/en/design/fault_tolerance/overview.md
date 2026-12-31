# Reliability Capabilities (Feature Description)

MindIE Motor provides multi-layer reliability mechanisms, covering hardware fault perception, instance fault isolation, automatic re-registration, scale-in-P-keeping-D, and token-level re-inference (network fault recovery). The core components are `FaultManager` (fault management), `InstanceAssembler` (instance assembly), and `InstanceManager` (instance lifecycle management).

## Capability Overview

| Capability | Description | Core modules |
|------|------|----------|
| Instance fault isolation | Perception and isolation of hardware faults (NPU/DPU/network) + software faults (node restart) | `FaultManager` + `ResourceMonitor` |
| Automatic re-registration | After a Pod restart, the NodeManager automatically re-registers, and the Controller assembles the instance and starts the engine | `InstanceAssembler` + `InstanceManager` |
| Scale P2D (scale-in P while keeping D) | On a Decode instance fault, releases the Prefill node to recover Decode | `ScaleP2DStrategy` |
| Engine fast recovery | Distinguishes HBM / Lingqu / no-fault-code fast recovery, sharing the orchestration and scheduling pause | `EngineFastRecoveryStrategy` |
| Atlas 800I A2 inference server linkdown whole-instance suicide | On the Atlas 800I A2 inference server, `0x81078603` stays L6, issuing `/node-manager/stop` to Prefill / Decode / multi-Pod union | `NmSuicideStrategy` |

## Instance Fault Isolation

### Fault Perception

`FaultManager` is a singleton observer that starts a Watch on each K8s Node through `ResourceMonitor`. NPU and DPU share the same ConfigMap listening logic, with the namespace `fault_tolerance_config.configmap_namespace` (default `kube-system`). Each node has one device ConfigMap watch and one `dpuinfo-<node>` watch.

- **NPU ConfigMap**: the object name is `<configmap_namespace>/<configmap_prefix><node>`, with `configmap_prefix` defaulting to `mindx-dl-deviceinfo-`. After the driver or firmware updates the ConfigMap, `ResourceMonitor` parses `DeviceInfoCfg` (NPU card fault `CardUnhealthy`, inter-card network fault `CardNetworkUnhealthy`) and `SwitchInfoCfg` (switch faults), generating `FaultInfo`.
- **DPU ConfigMap**: the object name is `<configmap_namespace>/dpuinfo-<node>`. The name prefix is fixed as `dpuinfo-`, not following `configmap_prefix`. `ResourceMonitor` parses `DpuInfoCfg`, keeping only `SeparateDPU`, mapped to L6 per `SeparateNPU`. `SubHealthFault` and other levels are skipped, generating no faults. When `DpuInfoCfg` cannot be parsed, the existing DPU snapshot is kept. When the cluster has no `dpuinfo-<node>`, the LIST returns an empty list and the watch keeps waiting, without blocking the NPU fault reporting.
- **Merging**: the NPU and DPU snapshots are stored separately and merged before calling back `FaultManager`. Delete events clear only the corresponding source.
- **Node state monitoring**: listens for Node Ready/NotReady changes through the K8s Watch API. When a Node becomes NotReady, `FaultManager` injects a `NODE_REBOOT` fault (fault_code: `0x0000001`, level L6); once the Node returns to Ready, the fault is cleared automatically.

### Fault Levels

Faults are classified into 7 levels by severity, mapped from the raw fault types ([fault_types.py](https://gitcode.com/Ascend/MindIE-Motor/blob/master/motor/controller/fault_tolerance/fault_types.py)):

| Level | Enum | Raw fault type | Meaning |
|------|------|-------------|------|
| 0 | `HEALTHY` | — | No fault |
| 1 | `L1` | `NotHandleFault` | No handling needed |
| 2 | `L2` | `RestartRequest` | Self-healable (triggers token-level re-inference) |
| 3 | `L3` | `RestartBusiness` | Cannot be handled automatically |
| 4 | `L4` | `FreeRestartNPU` | Requires isolation and a recovery strategy (scale P2D) |
| 5 | `L5` | `RestartNPU` | Requires an NPU restart |
| 6 | `L6` | `SeparateNPU` / `SeparateDPU` / `PreSeparateNPU` | Requires NPU or DPU separation / node restart |

### Isolation and Recovery Mechanism

`FaultManager` collects the fault information of all Nodes under an instance and takes the highest fault level as the instance's current level:

- **Fault level > L2**: calls `InstanceManager.separate_instance()`, marking the instance `INACTIVE` and adding it to the `forced_separated_instances` set for forced isolation.
- **Fault level <= L2 and already isolated**: calls `InstanceManager.recover_instance()`, removing the instance from the forced isolation set and opening the way for subsequent automatic re-registration.
- **Fault cleared (HEALTHY)**: resets the instance fault state and lifts the isolation.

```text
ResourceMonitor perceives a fault
        |
        v
FaultManager._refresh_instance_fault_level()
        |
        +-- fault > L2  ->  InstanceManager.separate_instance()
        |                   (forced isolation, blocking heartbeat recovery)
        |
        +-- fault <= L2  ->  InstanceManager.recover_instance()
        |   (already isolated)  (lifts the forced isolation)
        |
        +-- HEALTHY     ->  reset to healthy + recover
```

## Automatic Re-registration

After a Pod is restarted by K8s due to a fault, the NodeManager must re-register with the Controller and reassemble the instance and start the inference engine. This is done by `InstanceAssembler` and `InstanceManager` together with K8s, without manual intervention.

### Overall Flow

```text
Pod restarted by K8s due to a fault
        |
        v
NodeManager starts; RegisterManager._register() sends a RegisterMsg to the Controller
        |
        v
Controller InstanceAssembler.register()
  - Checks whether the instance already exists
  - NOT_REGISTERED: creates a new Instance and assigns an ID
  - Adds the NodeManager information and endpoints
        |
        v
InstanceAssembler._instances_assembler_loop polls
  - _filter_abnormal_endpoints(): removes abnormal NodeManagers
  - is_endpoints_enough(): waits for all Pods to register
        |
        v
Instance assembly complete -> register_status = ASSEMBLED
  - InstanceManager.add_instance() takes over the instance
  - Notifies observers INSTANCE_INITIAL
        |
        v
InstanceAssembler._start_command_sender sends the StartCmdMsg
  - Carries job_name, role, instance_id, endpoints, master_dp_ip
        |
        v
NodeManager receives the StartCmdMsg
  - parse_start_cmd(): validates the parameters, stores instance_id and endpoints
  - Daemon.pull_engine(): starts the native inference engine process
  - HeartbeatManager.start(): starts heartbeat reporting
        |
        v
InstanceManager receives heartbeats -> state machine: INITIAL -> ACTIVE
The instance resumes normal service
```

### Key Component Interactions

**NodeManager side ([register_manager.py](https://gitcode.com/Ascend/MindIE-Motor/blob/master/motor/node_manager/core/register_manager.py))**:

- `_register()`: after startup, the NodeManager automatically sends a `RegisterMsg` to the Controller (containing job_name, role, pod_ip, parallel_config, device_num, physical_device_ids, etc.), retrying with exponential backoff until success.
- `parse_start_cmd()`: receives the Controller's `StartCmdMsg`, validates the parameters, and stores the `instance_id` and `endpoints`.

**Controller side ([instance_assembler.py](https://gitcode.com/Ascend/MindIE-Motor/blob/master/motor/controller/core/instance_assembler.py))**:

- `register()`: judges the current state by `_eval_register_status()` — skips when an ACTIVE instance already exists in `InstanceManager`; updates the timestamp when already assembling; otherwise creates a new `Instance` and adds it to the assembly queue.
- `_assemble_instance()`: checks whether each NodeManager is alive and whether the endpoint count meets the parallelism requirements (`is_endpoints_enough()`), marking it `ASSEMBLED` when satisfied.
- `_send_start_command()`: issues a `StartCmdMsg` to each NodeManager in the instance, notifying it to start the inference engine.

**Controller restart scenario (re-register)**:

After the Controller itself restarts, the NodeManagers' heartbeats receive 503 responses, triggering `HeartbeatManager._reregister()`. Unlike the first registration, the `ReregisterMsg` carries the existing `instance_id` and `endpoints`; the Controller restores the instance identity from them, skips the `StartCmdMsg` issuance (the engines are already running), and hands the instance back to `InstanceManager`.

### Relationship with Fault Isolation

Automatic re-registration is the key closed loop of the fault recovery chain: `FaultManager` handles fault detection and isolation decisions, while the instance reassembly and engine startup after the Pod restart are done by `InstanceAssembler` + `InstanceManager`. The two connect through the `forced_separated_instances` set — only after `FaultManager` calls `recover_instance()` to lift the isolation can the instance state machine recover from `INACTIVE` to `ACTIVE`.

## Scale P2D (Scale-In P While Keeping D)

### Background

In the PD-disaggregated deployment mode (X Prefill instances + Y Decode instances), when a Decode instance suffers an L4-or-above hardware fault (such as an NPU card fault requiring isolation) and the cluster has no redundant node for recovery, the Decode capacity is about to be lost.

Scale P2D **shrinks one Prefill instance to release the node resources**, using the released node to start a new Decode instance, maximizing inference service availability under limited cluster resources.

### Core Flow

```text
A Decode instance suffers a hardware fault (>= L4)
        |
        v
FaultManager detects the fault, evaluating the instance fault level as L4/L5/L6
        |
        v
FaultManager calls InstanceManager.separate_instance()
isolating the faulty D instance as INACTIVE
        |
        v
The strategy center matches ScaleP2DStrategy by role (decode) + fault level
        |
        v
scale_p2d(): selects a P instance and releases its node resources
        |
        +--> Uses the released node to start a new Decode instance
        |     (through the automatic re-registration flow: NodeManager registers -> assembles -> StartCmd)
        |
        +--> The remaining P instances degrade to non-PD-disaggregated mode
        |      The Coordinator perceives only Prefill remains, no Decode available
        |      automatically falling back deploy_mode to SINGLE_NODE
        |      with Prefill completing the full Prefill + Decode inference alone
        |
        +--> Once the new Decode instance is up and ready
               the Coordinator restores the PD-disaggregated mode
               and requests are dispatched by P/D roles again
```

### Key Design Points

- **Trigger conditions**: Decode-role instances only, with fault level L4 / L5 / L6 (L5 and L6 delegate to the L4 strategy logic).
- **Mode degradation**: during the Decode fault, the Coordinator scheduling layer detects `readiness == ONLY_PREFILL` and automatically falls back the routing mode to `SINGLE_NODE` (see [PD disaggregation - instance readiness and fallback](../pd_disaggregation.md)). The process is imperceptible to the business; inference requests are processed normally, with only increased latency.
- **Mode recovery**: once the new Decode instance's heartbeat reports ready, the Coordinator perceives both P and D available and automatically restores PD-disaggregated routing.
- **Strategy direction**: scale P2D is one-way — only a Decode fault needs to "borrow" the Prefill node resources. An L4+ fault of the Prefill role does not trigger this strategy.
- **Strategy code**: [scale_p2d.py](https://gitcode.com/Ascend/MindIE-Motor/blob/master/motor/controller/fault_tolerance/strategy/scale_p2d.py).

### Strategy Routing

The strategy mapping in [strategy.py](https://gitcode.com/Ascend/MindIE-Motor/blob/master/motor/controller/fault_tolerance/strategy/strategy.py):

```text
# L4 -> ScaleP2DStrategy (decode role only; non-decode returns None)
# L5 -> delegates to L4
# L6 -> delegates to L4
```

## Engine Software Fault Fast Recovery

The three fast recoveries share `EngineFastRecoveryStrategy`'s scheduling pause, real-time validation of active DPs, concurrent NodeManager broadcast, same-round request_id, and status polling. `engine_recovery/planner.py` selects the concrete strategy by hardware evidence, not by guessing the cause from a single highest fault code.

| Branch | Entry conditions (issued after all active DPs are UNHEALTHY) | Recovery parameters | Success and failure |
|------|------|------|------|
| HBM UCE | Software UNHEALTHY + `0x80E01801` on the instance's devices | Single `abort=true`, no resume support | After recovery, whether success or failure, waits for 1801 to clear on all devices of the nodes; success with codes cleared ends it; recovery failure with codes cleared escalates to relaunch; code-clearing timeout/missing evidence escalates to reconfiguration |
| Lingqu token re-inference | Software UNHEALTHY + `0x00F1FEF5` or `0x08520003` | First without abort, then `abort=true` after explicit failure | Fully reuses the no-fault-code fast recovery flow; failure escalates to relaunch, without waiting for Lingqu codes to clear |
| No-fault-code fast recovery | Software UNHEALTHY, not hitting the HBM/Lingqu dedicated codes, and no severe hardware blocking | First round without abort; second round `abort=true` after all-DP explicit failure | All DPs HEALTHY means success; another failure, DEAD, loss of contact, timeout, or partial issuance failure escalates to relaunch; invalid hardware evidence goes to reconfiguration |

The `enable_fast_recovery` master switch is off by default; environments without this key configured still follow the regular recovery path after upgrades. Three independent branch switches were added — `enable_hbm_uce_recovery=true`, `enable_token_reinference=true`, `enable_no_fault_code_recovery=true` — requiring FT, the master switch, and the corresponding branch all on. Turning off a branch does not fall through to another fast recovery; when the software faults arrive, it goes to reconfiguration.

In addition, when hardware arrives first it is kept in the ConfigMap fault view; identified L1-L3 hardware codes do not initiate fast recovery on their own; the first software fault opens the shared 120-second collection window, without using the 5-second severe-hardware correlation window to negate normal HBM/Lingqu late reports. Cleared codes are not used as later classification evidence; severe fault handling keeps the ready baseline and the processed filter; fast recovery cause classification still checks the currently existing baseline/processed hardware codes, avoiding misclassification as no-fault-code fast recovery, excluding only scaled-down devices. L4-L6 keeps the original severe fault handling priority; the rest is classified as HBM > Lingqu > no-fault-code fast recovery. 1801 appearing together with a Lingqu code prefers HBM; other low-severity alarms (including `0x80E01809` not hitting a dedicated code) do not block fast recovery. Severe hardware faults are re-checked before issuance and at the end; a late severe fault blocks the original branch from continuing to issue or declaring success. Recoverable fault codes newly appearing during execution do not change this round's branch, nor does this round get judged as failed due to a cause-priority change; Lingqu and no-fault-code fast recovery use all engines HEALTHY as the success condition, without waiting for a new 1801 to clear. New hardware faults are kept for the next round's planning; with only 1801 and the engine still HEALTHY, HBM fast recovery is not initiated immediately, entering the HBM branch after all DPs go UNHEALTHY again. The HBM branch still waits for 1801 to clear.

No-fault-code fast recovery is, in the current protocol, the classification of "UNHEALTHY with no dedicated fast recovery code and no severe hardware blocking"; this state alone cannot prove the anomaly is memory exhaustion; the strategy does not restrict the specific software anomaly cause. The second round still accepts only all DPs explicitly reporting `ft_state=failed` for the same request_id; a timeout does not mean the previous round's collective has ended.

Each engine recovery round uses `recovery_round_timeout_sec=120` seconds; the HBM independent code-clearing phase uses `hbm_uce_clearance_timeout_sec=60` seconds, entered on success or failure. The relaunch after a successful HBM code clearing reuses the existing engine relaunch strategy; with `enable_engine_relaunch` off, it goes to reconfiguration. The default overall protection budget is 990 seconds, computed per the enabled branches' worst-case durations: collection + max(no-fault-code two rounds, HBM one round + code clearing, Lingqu two rounds) + max(assembly, relaunch) + 30 seconds margin.

No-fault-code fast recovery and token re-inference share at most two recovery rounds and the engine relaunch fallback, with independent entries and switches.
With `enable_engine_relaunch` off, failure goes directly to reconfiguration. A relaunch failure, another software error during loading or within the stability observation period
goes to reconfiguration, without re-entering fast recovery. Only after all engines are NORMAL and continuously healthy for `engine_relaunch_stability_sec` (default 60 seconds)
is the protection lifted; a probe failure restarts the timer.

For HBM memory classification and KV cleanup, see the [HBM UCE in-place fast recovery design](hbm_uce_recover.md); for the trigger conditions, branch selection, execution, and fallback of the three fast recoveries, see the [engine fast recovery execution strategy](fast_recovery_strategy.md).

## Component Interaction Panorama

```text
                          +-------------------------+
                          |     K8s (Pod restart)   |
                          +----------+--------------+
                                     |
                                     v
+--------------------------------------------------------------------+
| Controller                                                         |
|                                                                    |
|  +--------------+    +------------------+    +------------------+  |
|  | FaultManager |    | InstanceAssembler|    | InstanceManager  |  |
|  |              |    |                  |    |                  |  |
|  | Fault        |    | Instance         |    | Lifecycle        |  |
|  | detection   |    | assembly         |    | management        |  |
|  | Isolate/    |    | StartCmd         |    | heartbeat/state  |  |
|  | recover     |    | issuance         |    | forced_separated |  |
|  +------+-------+    +--------+---------+    +--------+---------+  |
|         |                     |                       |            |
|         |  separate/recover   |                       |            |
|         +---------------------+-----------------------+            |
|                                                                    |
|  +--------------------------------------------------------------+  |
|  | Strategy center                                               |  |
|  |  All DPs UNHEALTHY -> EngineFastRecoveryStrategy              |  |
|  |  L6 Atlas 800I A2 inference server Prefill/Decode/multi-Pod union isolation code -> NmSuicideStrategy |
|  |  L4/L5/L6 + decode (non-linkdown) ->  ScaleP2DStrategy        |  |
|  +--------------------------------------------------------------+  |
+--------------------------------------------------------------------+
         |                                       |
         |  RegisterMsg / ReregisterMsg          | StartCmdMsg
         v                                       v
+--------------------------------------------------------------------+
| NodeManager                                                        |
|  +----------------+    +------------------+    +-----------------+ |
|  | RegisterManager|    | HeartbeatManager |    |     Daemon      | |
|  | Register/      |    | Heartbeat        |    | Starts the      | |
|  | re-register    |    | reporting        |    | engine process  | |
|  | Parses         |    | Detects          |    |                 | |
|  | StartCmd       |    | Controller       |    |                 | |
|  |                |    | restart          |    |                 | |
|  +----------------+    +------------------+    +-----------------+ |
+--------------------------------------------------------------------+
```

## Related Documents

- [FaultManager design document](fault_manager.md)
- [PD disaggregation feature description](../pd_disaggregation.md)
