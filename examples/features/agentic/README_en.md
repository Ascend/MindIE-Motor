# Agentic Features

## Function

Prefill Context Parallel (PCP) distributes the prefill computation of long texts across multiple NPU cards.
This page describes the configuration, startup, and verification of single-node and cross-node PCP.

## Preparation

- Prepare an adapted vLLM Ascend, MindIE Motor, model weights, and available Ascend NPUs.
- Prepare the Python dependencies, cluster resources, images, model mounts, and configuration files per the [Deployer deployment instructions](../../deployer/README_en.md).
  The commands on this page run from the repository root, using the `model_configs/vllm` configuration directory.
- Verify the PCP parallelism, Pipeline Parallel (PP), node count, and devices per node against the actual topology.
  Motor requires `pcp_size * pp_size` to be divisible by `nnodes`.
- For cross-node setups, the nodes of the same PCP group must connect to the same Controller. The communication port `master-port` must be free,
  and the network policy must allow inter-node access.

## Configuration

In `user_config.json`, find the role to enable PCP for and set the following fields in that role's `engine_config`.
The following uses the Prefill role as an example; the values must be adjusted per the actual model and device topology:

```text
{
  "motor_engine_prefill_config": {
    "engine_type": "vllm",
    "engine_config": {
      ...,
      "prefill-context-parallel-size": 2,
      "cp-kv-cache-interleave-size": 128,
      "nnodes": 2,
      "master-port": 7001
    }
  }
}
```

`...` denotes the omitted other configuration of the role; it is not JSON syntax and must not be saved as is.
Keep the existing model, TP, DP, and PP configuration, and verify it against the actual topology.

| Field | Purpose |
| --- | --- |
| `prefill-context-parallel-size` | The PCP parallelism, chosen per the model and device topology. |
| `cp-kv-cache-interleave-size` | The KV Cache interleaving granularity among PCP ranks, chosen per the model configuration. |
| `nnodes` | The number of nodes in a cross-node PCP group; can be omitted for single-node, default `1`. |
| `master-port` | The cross-node communication port; can be omitted for single-node, and `master_port` is also accepted. |

Motor assigns the master/worker node numbers and communication addresses automatically; no need to fill in `node_rank`, `master_addr`, or `headless` manually.

## Procedure

### 1. Modify and check the configuration

**Action**: At the repository root, modify `model_configs/vllm/user_config.json` per the instructions above.
Complete `env.json` per the deployment instructions, then check the JSON syntax of both files:

```bash
python -m json.tool \
  model_configs/vllm/user_config.json > /dev/null &&
python -m json.tool \
  model_configs/vllm/env.json > /dev/null &&
echo 'JSON syntax check passed'
```

**Success criteria**: "JSON syntax check passed" is printed, and the selected role keeps the model and parallel configuration.
This step checks only the file syntax; the topology and engine compatibility are verified at startup.

**Failure handling**: When a file is not found, check the working directory and configuration directory; on parse errors, check the quotes and commas,
and remove the illustrative ellipsis.

### 2. Start the deployer

**Action**: In a shell at the repository root with the dependencies ready, run:

```bash
python examples/deployer/deploy.py \
  --config_dir model_configs/vllm
```

If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs. Next, verify the node and engine status.

For other errors, check the dependencies, cluster resources, images, and model mounts per the first error.

### 3. Verify the nodes and PCP status

**Action**: Check the startup logs of each node's Node Manager and engine, per the deployment mode:

- Single-node: the actual engine startup arguments' `prefill-context-parallel-size` matches the configuration, and the engine is ready.
- Cross-node: wait for the nodes required by the PCP group to register, and check the node numbers and addresses in the `Cross-node PCP active` logs.
  The master node provides the API, and the worker nodes run Workers without an independent API.

**Success criteria**: the single-node engine or the cross-node master engine is ready, the worker node processes are alive, and the involved nodes are normal.
For cross-node, every node of the same PCP group has the logs above, the master node is `node_rank=0` and the worker nodes have non-zero ranks,
and `master_addr` within the group points to that group's master node.
Single-node does not require the cross-node logs.

**Failure handling**: When the cross-node logs are missing, check `nnodes > 1`, `master-port`, node registration, and network connectivity.
When the engine fails to start, verify the NPU count, the PCP/PP/node divisibility constraints, and the model and engine version compatibility.

### 4. Verify with real requests

**Action**: On a request client that can access the service, following the [non-streaming request example](../../../docs/zh/user_guide/api/service_interfaces.md),
replace the service address, inference port, model name, and the authentication and TLS parameters required by the actual deployment,
and send one `/v1/chat/completions` request to the Coordinator's inference entry.

**Success criteria**: the API returns HTTP `200` with a model reply conforming to the API contract, and the involved nodes stay normal.
The model name must match the actually deployed `served_model_name`.

**Failure handling**: On connection failures, check the address, port, and network, and confirm the request is not sent to a PCP worker node;
check authentication for `401/403`, and the certificate configuration for TLS errors; for not-ready or `5xx`, check the service logs and node status;
for model name errors, verify `served_model_name`.

**Not confirmed**: inference verification must not be recorded as passed when only the parameter configuration or startup logs exist, without a real successful response.

## Related Documents

- [PCP configuration, node orchestration, and DP combination guide](./context_parallelism_en.md)
- [Node Manager cross-node PCP description](../../../docs/zh/developer_guide/components/node_manager.md)
- [PD automatic routing and KV transfer description](../../../docs/en/design/pd_disaggregation.md#automatic-topology-identification)
- [vLLM Ascend multi-node PCP documentation](https://docs.vllm.ai/projects/vllm-ascend-cn/zh-cn/v0.18.0/tutorials/features/long_sequence_context_parallel_multi_node.html)
