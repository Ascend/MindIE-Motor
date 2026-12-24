# Render Tokenization Capability Deployment

Render provides the Coordinator with tokenization, Chat Template application, and multimodal input preprocessing; the returned token IDs are used for context budget checks, [KV Cache affinity scheduling](kvcache_affinity.md), and P/D routing. When the Python backend is used with token-only Decode enabled, the output tokens are also parsed into responses through Derender.

## Select a Backend and Prepare the Environment

Render uses the CPU and does not need NPU allocation. Select the backend through `render_config.backend`:

| Backend | Startup Command | Runtime Environment | Scope of Use |
|---|---|---|---|
| `rust` (default) | `vllm-rs render` | Provides `python3` and a `vllm-rs` that supports the `render` subcommand | vLLM 0.34.0 supports text-only request preprocessing, does not support multimodal, and does not provide a standalone Derender. For detailed capabilities and limitations, see the [upstream notes](https://github.com/vllm-project/vllm/blob/v0.34.0/rust/README.md#engine-free-renderer). |
| `python` | `vllm launch render` | A vLLM that supports this command is installed | Request preprocessing, and the Derender required by token-only Decode |

At startup, Rust first looks for `vllm-rs` in the vLLM package; if it is not found, it uses the command in `PATH`. For the build method, see [vLLM Rust Notes](https://github.com/vllm-project/vllm/blob/v0.34.0/rust/README.md).

For both backends, the accessible model configuration, tokenizer, template, and the required multimodal processing files must be prepared in the environment where Render resides. Startup uses offline mode and does not automatically download files; the tokenizer, template, preprocessing parameters, and served model name must match the inference engine.

`enable_token_only_decode` defaults to `false`, and does not need to be enabled when only tokenization is used. When token-only Decode or [data obfuscation](../maintenance_testing_security/data_obfuscation.md) is needed, select `backend=python` and set `enable_token_only_decode=true`; streaming Derender requires vLLM >= 0.27.0, which is currently supported only by the Python backend, and enabling this option with the Rust backend reports an error during configuration validation.

## Enable by Deployment Mode

### K8s / Docker Full Deployment

Merge the following configuration into the existing `user_config.json`, keeping the rest of the deployment and engine configuration:

```json
{
  "motor_coordinator_config": {
    "render_config": {
      "enable": true,
      "backend": "rust",
      "endpoint": {"host": "127.0.0.1", "port": 8100}
    }
  }
}
```

When `image_name` is empty, `motor_deploy_config.image_name` is reused; when a standalone CPU vLLM image is used, fill in the image name in `render_config.image_name` and ensure that the image supports the selected backend.

The model directory and the service name are obtained from the engine configuration by default and do not need to be filled in again. When a different Render local directory is needed, specify it in `render_config.launch_args.model`; when `launch_args.served_model_name` is explicitly filled in, it must be consistent with the engine service name, and a string or a string array is supported.

| Deployment Mode | Startup and Lifecycle | Address and File Preparation |
|---|---|---|
| [K8s](../../deployment/k8s/pd_disaggregation_deployment.md) | Starts the Render sidecar along with the Coordinator Pod | `endpoint.host` allows only `127.0.0.1`, `localhost`, and `::1`; Render listens on the wildcard address of the corresponding address family so that the Pod IP health probe can access it. Prefer reusing the Coordinator's existing volumes and keep the original `/mnt` and weight directory default mounts |
| [Docker host](../../deployment/docker/host/pd_disaggregation_deployment.md) | Creates the matching Render container when deploying the management plane | Keeps the existing `/mnt` and weight directory mounts |
| [Docker cloud platform](../../deployment/docker/container/pd_disaggregation_deployment.md) | Creates a separate container as echoed by the script and starts it with `--role render`; starting/stopping the management plane does not replace starting/stopping the Render container | The management plane specifies `--render-ip <IP of the server where Render resides>`, allowing a remote Render address |
| [Docker single container](../../deployment/docker/single_container.md) | Render is pulled up by the in-container startup flow | Files must be accessible in the container |

`endpoint` is **the address through which the Coordinator connects to Render**, defaulting to `127.0.0.1:8100`. A standalone Docker Render container allows a remote endpoint, and the listening address is generated according to its address family. The model, tokenizer, and template paths must be accessible in the Render image or an existing mount.

### Coordinator Standalone Deployment

coordinator-only uses the environment on the local machine or in the current container, and does not fill in Render parameters from the Prefill/Decode/Union configuration. When enabling Render, you must explicitly fill in parameters such as the local model directory and the service name in `render_config.launch_args` of `coordinator.json`:

```json
{
  "render_config": {
    "enable": true,
    "backend": "rust",
    "endpoint": {"host": "127.0.0.1", "port": 8100},
    "launch_args": {
      "model": "/data/models/Qwen",
      "served_model_name": "qwen",
      "max_model_len": 32768
    }
  }
}
```

- `model`: the model directory accessible on the local machine or in the current container.
- `served_model_name`: the service name actually provided by the engine, which is also the value used in the client request `model` field.
- `max_model_len`: keep it consistent with the engine; when a custom tokenizer, template, or parser is used, also explicitly fill in the matching parameters in `launch_args`.
- `endpoint.host`: only `127.0.0.1`, `localhost`, and `::1` are allowed; the process listens on this address, and `localhost` is treated as `127.0.0.1`.

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

For installation, engine registration, and the remaining startup steps, see [Coordinator Standalone Deployment](../../deployment/standalone.md). Render logs are located at `/tmp/motor-coord/render.log` by default.

## Configure Startup Parameters

The configuration is divided into two layers:

- `render_config`: controls enabling, backend, image, connection address, timeout, and token-only Decode. It is recommended to explicitly set `enable`; when omitted, Prefill of a vLLM deployment using KV Cache affinity scheduling enables Render by default, and an explicit `false` takes precedence to disable it.
- `render_config.launch_args`: fills in tokenization-related parameters such as the model directory and service name, as well as startup parameters specially supported by the selected backend. `model` is converted into a positional argument by the startup adaptation layer; the address and port use the `endpoint` configuration and are not placed into `launch_args`.

For a full deployment, parameters are merged in the order of "Motor default values → engine inherited values → explicit `launch_args`"; coordinator-only does not inherit engine parameters, so the tokenization-related parameters must be configured manually and kept consistent with the engine side. Explicitly configuring an unsupported parameter reports an error.

The following table lists the parameters accepted by Motor; for specific values, refer to `vllm-rs render --help` or `vllm launch render --help` of the corresponding version.

| `launch_args` Parameter | Rust | Python | Source and Constraint in a Full Deployment |
|---|---|---|---|
| `model`, `served_model_name` | Supported | Supported | Inherits the Prefill/Union directory and engine service name by default; the model directory can be overridden, and an explicit service name must be consistent with the engine |
| `tokenizer`, `tokenizer_mode`, `tokenizer_revision`, `chat_template`, `chat_template_content_format`, `default_chat_template_kwargs` | Supported | Supported | Inherits the P/D-consistent values; the available values of `tokenizer_mode` are selected according to each backend's help |
| `max_model_len` | Supported | Supported | Follows Prefill/Union; it is recommended to keep it consistent with the engine |
| `tool_call_parser`, `reasoning_parser` | Supported | Supported | Follows Decode/Union; Rust auto-detects by default and can be explicitly set to `none` to disable |
| `dtype`, `language_model_only`, `limit_mm_per_prompt`, `mm_processor_kwargs` | Parameters are accepted; the 0.34.0 rust render supports text only | Supported | Inherits the P/D-consistent values; the specific parameters are subject to the upstream notes of the corresponding version |
| `revision`, `hf_config_path`, `max_logprobs`, `trust_request_chat_template`, `exclude_tools_when_tool_choice_none`, `lora_modules`, `skip_tokenizer_init` | Supported | Supported | Explicitly configured as needed, not inherited automatically |
| `hf_overrides` | Not supported | Supported | Python merges `quantization_config=null` by default; when switching to Rust, the entire parameter must be removed |
| `renderer_num_workers` | Not supported | Supported | Python defaults to `4` and must be a positive integer; for thread configuration, see below |
| `enable_auto_tool_choice`, `trust_remote_code` | Not supported | Supported | Only Python inherits automatically; Rust does not inherit, and explicitly configuring them reports an error |
| `allowed_media_domains`, `allowed_local_media_path`, `mm_processor_cache_gb`, `disable_mm_preprocessor_cache` | Not supported | Supported | Explicitly configured as needed |
| `reasoning_effort_map`, `tool_strict_level` | Supported | Not exposed in this integration | Explicitly configured as needed |

For example, select the Python backend and configure tool parsing in `motor_coordinator_config.render_config` of a full deployment:

```json
{
  "backend": "python",
  "launch_args": {
    "renderer_num_workers": 4,
    "enable_auto_tool_choice": true,
    "tool_call_parser": "hermes"
  }
}
```

When switching backends, check whether the image and `launch_args` match. For the complete fields, types, and default values, see [Configuration Reference](../../configuration/config_reference.md).

## Verify the Deployment

1. Access Render from the network environment where the Coordinator resides. The default loopback address is used below; for remote deployment or a custom port, replace it with the actual endpoint:

   ```bash
   curl --fail http://127.0.0.1:8100/health
   curl --fail http://127.0.0.1:8100/v1/models
   ```

   The health check should return HTTP 200, and the model list should contain the configured service name.

2. Check `/readiness` of the Coordinator management port, confirm that it returns HTTP 200 with `ready=true`, and then send an actual Chat/Completion request to the Coordinator **inference port**. When streaming is used, also verify streaming requests.

3. Combine the Coordinator and Render logs to confirm that this request called Render successfully. A normal request may fall back to the local tokenizer when Render is unavailable, so an inference response alone cannot prove that Render has taken effect.

   If the Coordinator records a Render or Derender timeout, check the `request_id` and `timeout_type` in the Render fallback log or the Derender warning log. Common types are `PoolTimeout` (waiting for the connection pool), `ConnectTimeout` (establishing a connection), `WriteTimeout` (sending the request), and `ReadTimeout` (reading the response). Render and Derender requests forward, through `X-Request-Id`, a request ID consisting only of printable, non-whitespace ASCII characters. When the peer records this request header, logs can be correlated with the same ID. The default Rust Render access log may not contain this field.

## Optional: Adjust the Number of Threads

The default configuration can start without manually setting the number of threads. Adjust per backend only when CPU usage needs to be controlled or tuning is required:

| Backend | Configuration Location | Default Behavior |
|---|---|---|
| Rust | The environment variable `TOKIO_WORKER_THREADS` of the Render process | Automatically selects the Tokio runtime worker thread count; for vLLM >= 0.30.0, it takes the smaller of the available CPU parallelism and `32` |
| Python | `render_config.launch_args.renderer_num_workers` | Motor defaults to `4`, controlling the rendering thread pool |

The Rust Tokio worker thread count is not equivalent to the Python rendering thread pool size, nor is it the total thread upper bound of the process. For the default value implementation, see [vLLM Rust startup source](https://github.com/vllm-project/vllm/blob/v0.30.0/rust/src/cmd/src/main.rs#L19-L43).

When manually setting the Rust worker thread count to `8`, modify the Render runtime environment according to the deployment mode, and **do not write it into `launch_args`**:

- **K8s**: before deployment, append the following entry to the existing `env` list of the `vllm-render` container in the generated YAML, keeping the other environment variables. This manual adjustment must be retained when the YAML is regenerated.

  ```yaml
  - name: TOKIO_WORKER_THREADS
    value: "8"
  ```

- **Standalone Docker Render container**: when creating the container, add `-e TOKIO_WORKER_THREADS=8` to the `docker run` arguments.
- **coordinator-only**: the Render child process inherits the environment of the startup script:

  ```bash
  TOKIO_WORKER_THREADS=8 ./examples/deployer/coordinator-only.sh \
      --config /opt/motor-coord/coordinator.json
  ```

The number of threads is not equal to the number of CPU cores or the resource quota; when adjusting, combine it with the CPU request/limit of the Render container or the available CPU of the host machine.
