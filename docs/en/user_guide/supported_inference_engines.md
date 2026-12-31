# Supported Inference Engines

## Inference Engine Description

MindIE Motor adopts an architecture decoupling the control plane (Controller/Coordinator) from the data plane (inference engines), and can integrate multiple large-model inference engines. The currently supported inference engines are as follows.

**Table 1** Supported inference engines

| Inference engine | Support status | Description |
| --- | --- | --- |
| **vLLM** | Supported | vLLM is a high-throughput inference engine for serving large models online, managing KV Cache page by page with PagedAttention and continuously batching requests of different lengths with continuous batching, improving concurrency and throughput under limited memory. |
| **SGLang** | Supported | In scenarios relying on prefix reuse such as multi-turn conversations, agent search, and few-shot, SGLang often leverages mechanisms like RadixAttention well. |

## Configuring Inference Engines

### Configuration Method

Modify the `engine_type` parameter in the user_config.json configuration file, plus the parameters under the engine_config field, keeping them consistent with the corresponding engine command parameters.

- PD-disaggregated service deployment: modify the `engine_type` parameter in the motor_engine_prefill_config/motor_engine_decode_config fields, plus the engine_config field.
- PD-colocated service deployment: modify the `engine_type` parameter in the motor_engine_union_config field, plus the engine_config field.

### Configuring the vLLM Inference Engine

Taking the motor_engine_prefill_config field as an example, specify "vllm" through the "engine_type" parameter, and keep the parameters under the "engine_config" field consistent with the vLLM engine commands. Configuration example:

```json
"motor_engine_prefill_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "tensor_parallel_size": 2
  }
}
```

>[!NOTE] Note
>
>For vLLM CLI items without a parameter value, in Motor's `engine_config` they are provided by default in the form "parameter name with the leading `--` removed, value set to `true`". For example, the vLLM parameter enabling Prefix Caching is `--enable-prefix-caching`, corresponding to the Motor configuration `"enable-prefix-caching": true`; to disable it, use the vLLM-provided `--no-enable-prefix-caching`, corresponding to `"no-enable-prefix-caching": true`. Do not use `"enable-prefix-caching": false` to disable — that form only makes Motor omit the forward parameter, without generating the reverse one. The forward and reverse parameters must not be configured simultaneously. Other valueless CLI items follow the CLI parameter description of the vLLM version in use.

After configuration, start the MindIE Motor service; the logs should contain keywords like `engine_type: vllm` and `vLLM engine initialized successfully`, indicating a successful vLLM engine integration.

### Configuring the SGLang Inference Engine

Taking the motor_engine_prefill_config field as an example, specify "sglang" through the "engine_type" parameter, and keep the parameters under the "engine_config" field consistent with the SGLang engine commands. Configuration example:

```json
"motor_engine_prefill_config": {
  "engine_type": "sglang",
  "engine_config": {
    "served-model-name": "qwen3-8B",
    "model-path": "/mnt/weight/Qwen3-8B",
    "tp-size": 2
  }
}
```

>[!NOTE] Note
>
>- For PD-disaggregated service deployment based on the SGLang engine framework, see [PD-disaggregated service deployment (SGLang-based)](../../zh/user_guide/deployment/README.md). For typical example configurations, see the `model_configs/sglang/` directory (e.g. `models/glm5.1/A3/`, `models/qwen_8b/A2/`).
>- When using the SGLang engine in PD-disaggregated service deployment, the bootstrap port is configured per Pod/NodeManager in `engine_config.disaggregation_bootstrap_port` (the native CLI-style `disaggregation-bootstrap-port` is also compatible). The NodeManager registers that port as the `bootstrap_port` metadata, used by the Coordinator's SGLang Adapter for Prefill/Decode integration; it is a different port from the inference business port `endpoint_config.service_ports`. When the field is not configured, no bootstrap metadata is generated.

After configuration, start the MindIE Motor service; the logs should contain keywords like `engine_type: sglang` and `SGLang engine initialized successfully`, indicating a successful SGLang engine integration.
