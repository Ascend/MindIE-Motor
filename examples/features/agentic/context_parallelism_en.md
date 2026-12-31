# Prefill Context Parallel (PCP) and Cross-Node PCP

## Overview

**Prefill Context Parallel (PCP)** is a strategy that splits the prefill computation of long sequences across multiple devices in parallel, to
support ultra-long context scenarios. MindIE Motor fully integrates PCP and the cross-node PCP orchestration capability.

- **Single-node PCP**: all PCP ranks are on the multiple NPUs of the same node, and MindIE Motor passes the configuration
  to the vLLM engine automatically through the `prefill-context-parallel-size` parameter in `engine_config`.
- **Cross-node PCP**: the PCP ranks are spread across the NPUs of multiple nodes, and MindIE Motor automates the whole flow of node registration, master/worker assignment, communication address injection, and more.

> For the underlying principles and parameter descriptions of vLLM Ascend's cross-node PCP, see the vLLM community documentation:
> 👉 **[Multi-node deployment of long-sequence context parallelism](https://docs.vllm.ai/projects/vllm-ascend-cn/zh-cn/v0.18.0/tutorials/features/long_sequence_context_parallel_multi_node.html)**

## Using Cross-Node PCP in MindIE Motor

### User Configuration

Users only need to add the two fields `nnodes` and `master-port` to `engine_config`; the other parameters are managed automatically by MindIE Motor:

```json
{
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      "model": "/mnt/weight/your_model",
      "tensor_parallel_size": 16,
      "data_parallel_size": 1,
      "prefill-context-parallel-size": 2,
      "cp-kv-cache-interleave-size": 128,
      "nnodes": 2,
      "master-port": 7001
    }
  }
}
```

|Field|Description|
|------|------|
|`nnodes`|The number of nodes in a PCP group. The `nnodes` nodes of each PCP group complete the cross-node context parallelism jointly|
|`master-port`|The communication port of the PCP master node (`node_rank=0`)|
|`prefill-context-parallel-size`|The global PCP parallelism. Motor automatically computes the number of PCP ranks contributed by each node|
|`cp-kv-cache-interleave-size`|The CP KV cache interleaving granularity, controlling the KV cache shard size among PCP ranks|

### Parameters Managed Automatically by MindIE Motor

The following vLLM native parameters are derived and injected automatically by MindIE Motor, and **require no manual configuration**:

|Parameter|Automatic management|
|------|-------------|
|`node-rank`|Assigned by the Controller in the NodeManager registration order (one group per `nnodes` nodes, numbered from 0 within the group)|
|`master-addr`|Automatically reuses the IP address of the first registered node (`node_rank=0`)|
|`headless`|Automatically appended for worker nodes with `node_rank != 0`, skipping the API server startup|
|`data-parallel-rank`|Determined by the Endpoint ID|
|`data-parallel-address`|Determined by the Controller from the assembly result|

### Control-Plane Flow

1. **Registration**: after startup, each node's NodeManager registers with the Controller, carrying the `nnodes` parameter
2. **Assembly**: the Controller waits for all `dp_size x nnodes` nodes to register
3. **Master/worker assignment**: one group per `nnodes` nodes in registration order; the first within a group is the master node (`node_rank=0`), and the rest are worker nodes
4. **Start command delivery**: the Controller delivers differentiated StartCmdMsgs to each NodeManager, containing their `node_rank` and `master_dp_ip`
5. **Engine startup**: the master node starts the full EngineCore + API Server; the worker nodes start only the Worker processes (headless mode)

### DP Combined with PCP

`data_parallel_size > 1` can be combined with cross-node PCP, with a total of `data_parallel_size x nnodes` nodes.
For example, DP=4 with `nnodes`=2 requires 8 nodes; the PCP parallelism is configured separately per the model and device topology.
The Controller waits for all nodes to register before delivering the start commands.

### Worker Node Health

Worker nodes of cross-node PCP do not start the API server (headless mode); the NodeManager maintains the worker node lifecycle from the native engine process state. Only the master node exposes the business port and participates in health probing and request scheduling.

### PD Disaggregation and KV Connector Capability

The Coordinator selects the routing implementation automatically per the available instance roles. The cooperative behavior of P/D instances is determined by the capabilities derived from the KV connectors;
the Coordinator does not select this behavior through `motor_coordinator_config.scheduler_config.deploy_mode`.
`motor_deploy_config.deploy_mode` is still used to select the deployment form. For topology identification and KV transfer capabilities, see
the [PD disaggregation description](../../../docs/en/design/pd_disaggregation.md).

The current note is that Mooncake's layerwise transfer mode has a KV block-splitting compatibility risk in PCP scenarios,
so it is not recommended for PCP by default. Confirm it against the target engine version and NPU environment before use; the PD automatic routing and KV transfer capability table
does not prove PCP compatibility.

### Engine Configuration Mapping

For the complete mapping between CLI parameters and `engine_config` key names, see:

The mapping between CLI parameters and `engine_config` is maintained by
`VLLMConfig` in
`motor/node_manager/core/services/native_engine/backends/vllm/config.py`.
