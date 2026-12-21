# Connecting MindIE Motor Through the LiteLLM Proxy

## Overview

LiteLLM is an open-source LLM gateway and Python SDK that provides a unified OpenAI-compatible interface and can route requests across more than 100 models and providers. Its Proxy mode can be deployed as a standalone gateway, exposing multiple protocol entry points such as OpenAI (`/v1/chat/completions`) and Anthropic (`/v1/messages`) to upstream clients at the same time, and forwarding requests to the backend inference service after adapting the request/response format internally.

- Official documentation: https://docs.litellm.ai/
- Open source repository: https://github.com/BerriAI/litellm
- Configuration file reference: https://docs.litellm.ai/docs/proxy/configs
- CLI quick start: https://docs.litellm.ai/docs/proxy/quick_start

## Applicable Scenarios

MindIE Motor natively exposes OpenAI-compatible interfaces (`/v1/chat/completions`, `/v1/completions`, `/v1/responses`, and so on). For details, see [Service Interfaces](../api/service_interfaces.md). Motor's Anthropic Messages (`/v1/messages`) interface uses a pass-through mechanism (see [Anthropic Messages Interface](../api/service_interfaces.md#anthropic-messages-interface)); whether it is available depends on the backend inference engine and its version. When the backend inference engine version is low, does not provide, or does not stably support `/v1/messages`, upstream clients using the Anthropic protocol (such as Claude Code, the Anthropic SDK, and some Agent frameworks) cannot connect to Motor directly.

>[!NOTE]NOTE
>Under this mechanism, the Coordinator only performs lightweight parameter validation and does not perform Anthropic↔OpenAI protocol translation; it forwards the request to the backend inference engine along the original path, and the response is likewise returned to the client unchanged. Both vLLM and SGLang now provide this endpoint in newer versions, but the following version conditions need attention:
>
>- **vLLM version**: the Anthropic Messages endpoint was introduced in **v0.11.1** (2025-11) by [PR #22627](https://github.com/vllm-project/vllm/pull/22627) and officially announced in the [v0.11.1 release notes](https://github.com/vllm-project/vllm/releases/tag/v0.11.1); **earlier versions do not provide this interface**. Early implementations (roughly v0.11.1 ~ v0.14.x) also had protocol compatibility issues such as a missing streaming first-chunk `input_tokens`, streaming tool call parameters, and `stop_reason` handling, which were gradually fixed in later versions.
>- **vllm-ascend version** (used by MindIE Motor, with the version number aligned to upstream vLLM): **from v0.12.0rc1** it includes `/v1/messages`; [v0.11.0 and earlier versions do not provide it](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.11.0).
>- **SGLang version**: since 2026-02, SGLang ([PR #18630](https://github.com/sgl-project/sglang/pull/18630)) natively provides the `/v1/messages` and `/v1/messages/count_tokens` endpoints, which are registered automatically after the server starts and require no extra parameter to enable; **earlier versions do not provide this interface**.
>- If the backend inference engine already natively provides a usable `/v1/messages`, the client can call its [Anthropic Messages Interface](../api/service_interfaces.md#anthropic-messages-interface) directly without introducing LiteLLM; otherwise, use the LiteLLM adaptation layer described below.

In this case, LiteLLM can be deployed in front of Motor as a protocol adaptation gateway. The workflow is as follows:

1. The upstream client sends a request to LiteLLM using the Anthropic Messages protocol (`POST /v1/messages`);
2. LiteLLM parses the Anthropic request format and converts it to the OpenAI Chat Completions format;
3. LiteLLM forwards the converted request to Motor's `/v1/chat/completions` interface;
4. Motor returns an OpenAI-format response, and LiteLLM converts it back to the Anthropic Messages response format (including SSE streaming events) and returns it to the client.

Therefore, an Anthropic-protocol client can access a Motor service that only provides OpenAI-compatible interfaces through LiteLLM without modifying the request format. The actual compatibility also depends on the LiteLLM version and the backend inference engine capabilities; stop sequences and tool calls must be confirmed separately through [Stop Sequence Verification](#stop-sequence-verification) and [Tool Call Verification](#tool-call-verification); for the handling of other proprietary fields, see [FAQ](#backend-inference-engine-does-not-support-certain-parameters-causing-errors).

### Agent Scenarios Such as Claude Code

LiteLLM only handles the conversion between the Anthropic and OpenAI protocols and does not provide tool call capabilities. The backend inference engine must support tool calls and correctly configure the tool parser; otherwise, Agent clients such as Claude Code can only complete ordinary conversations and cannot actually trigger tool calls.

- **vLLM**: enable automatic tool calls at startup and select the parser according to the model, for example `--enable-auto-tool-choice --tool-call-parser hermes`. The parser must match the model (`hermes` is commonly used for the Qwen series, and `deepseek_v3` for the DeepSeek series; refer to the model documentation for specifics). See [vLLM automatic function calling](https://docs.vllm.ai/en/v0.11.0/features/tool_calling.html#automatic-function-calling).
- **Verification before integration**: first confirm through [Tool Call Verification](#tool-call-verification) that non-streaming and streaming tool calls and tool result feedback all work, and then integrate Claude Code.
- **Claude Code integration example**: set the following environment variables on the client and run `claude` to start Claude Code. When LiteLLM does not enable authentication, `ANTHROPIC_API_KEY` can be any non-empty value; when authentication is enabled, fill in the master key (see [Configuration](#configuration)).

    ```bash
    export ANTHROPIC_BASE_URL="http://127.0.0.1:<LITELLM_PORT>"
    export ANTHROPIC_API_KEY="<LITELLM_MASTER_KEY_OR_ANY>"
    export ANTHROPIC_MODEL="<MODEL_NAME>"
    ```

## Environment Requirements

- Python 3.10 to 3.15 (LiteLLM 1.109.0 requires Python ≥ 3.10 and < 3.16; this example uses Python 3.11, corresponding to `py311` in the offline package name)
- The target server is an ARM64 (aarch64) Linux; the `manylinux_2_28` prebuilt wheel of LiteLLM 1.109.0 requires glibc ≥ 2.28. If the glibc or distribution version of the target system does not meet this constraint, re-download or additionally download the dependencies in an image that matches the target.
- A deployed and accessible MindIE Motor service that exposes OpenAI-compatible interfaces (see [IP/Port and Configuration of the Service Interface](../api/README.md#ipport-and-configuration-of-the-service-interface))
- A Python environment with pip available

## Online Environment Installation and Usage

When the deployment machine can access the public network (PyPI), install online following the steps below.

1. Install LiteLLM Proxy.

    ```bash
    pip install 'litellm[proxy]==1.109.0'
    ```

    >[!NOTE]NOTE
    > The `/prompts/test` interface of LiteLLM `>=1.80.5,<1.83.7` has a template injection vulnerability ([GHSA-xqmj-j6mv-4862 / CVE-2026-42203](https://github.com/BerriAI/litellm/security/advisories/GHSA-xqmj-j6mv-4862)); do not use versions in that range. This document uses `1.109.0` as an example; that version fixes the cross-request streaming event crosstalk that exists in 1.84.0 and converts the Anthropic `stop_sequences` to the OpenAI `stop`. After installation, confirm the actual version with `litellm --version`.

2. Write the configuration file `config.yaml`.

    ```yaml
    model_list:
      - model_name: "*"
        litellm_params:
          model: hosted_vllm/<MODEL_NAME>
          api_base: http://<MOTOR_HOST>:<MOTOR_PORT>/v1
          api_key: "none"
          drop_params: true
    ```

    For the meaning of each field, see [Configuration](#configuration).

3. Start the LiteLLM proxy.

    ```bash
    litellm --config config.yaml --port <LITELLM_PORT>
    ```

    After startup, LiteLLM listens on the `<LITELLM_PORT>` port and provides interfaces such as `/v1/messages` and `/v1/chat/completions`. For verification and calling methods, see [Call Verification](#call-verification).

## Offline Environment Installation and Usage

### Prepare the Offline Installation Package

Perform the following steps on a download machine with public network access to download LiteLLM and all its dependencies, package them, and transfer them to the offline environment. The commands in this section use an x86_64 Linux download machine and an aarch64 Linux + Python 3.11 target environment as examples; in practice, adjust the directory names and the `--platform` and `--python-version` parameters according to the architecture, OS, and Python version of the download machine and target system.

1. Run the following on the online download machine:

    ```bash
    # 1. Create the folder for storing the installation packages
    mkdir litellm_offline_packages_py311_11090

    # 2. Download litellm[proxy] suitable for the environment and all dependencies
    pip download 'litellm[proxy]==1.109.0' \
      -d ./litellm_offline_packages_py311_11090 \
      --platform manylinux_2_28_aarch64 \
      --platform manylinux2014_aarch64 \
      --python-version 311 \
      --only-binary=:all: \
      --trusted-host mirrors.aliyun.com \
      -i https://mirrors.aliyun.com/pypi/simple/
    ```

2. Package it into `tar.gz`.

    ```bash
    tar -czvf litellm_offline_packages_py311_11090.tar.gz litellm_offline_packages_py311_11090
    ```

3. Transfer `litellm_offline_packages_py311_11090.tar.gz`, `config.yaml`, and `start.sh` (see below) together to the `/xxx/litellm/` directory on the offline deployment machine.

>[!NOTE]NOTE
>
> - `--platform manylinux_2_28_aarch64 --platform manylinux2014_aarch64 --python-version 311 --only-binary=:all:` must be specified together: 1.109.0 itself is a manylinux_2_28 aarch64 wheel, while dependencies such as `fastuuid` only provide manylinux2014/manylinux_2_17 aarch64 wheels; if only manylinux_2_28 is specified, pip will not accept these old tags, and the offline package preparation will be interrupted. Adding manylinux2014 is only for matching the wheel tags of dependencies; the target system must still meet the glibc ≥ 2.28 requirement in [Environment Requirements](#environment-requirements). The example target is Python 3.11; if the download machine is aarch64 and its Python version matches the target environment, these parameters can be omitted.
> - `--platform` only determines which target platform's wheels are downloaded; when downloading on Windows, dependencies such as `uvloop` and `pyroscope-io` that are only installed on Linux are skipped, and LiteLLM may also fail to download under some Python versions due to the `pywin32` dependency of `mcp`. If a non-Linux download machine is used, confirm that the offline package already contains the dependencies required by the target system (or that the target environment has them preinstalled).
> - `pip download` must include the `[proxy]` extra; otherwise, the dependencies required for Proxy operation will be missed.

### Offline Installation and Startup

Run the following `start.sh` on the offline machine to complete extraction, installation, and startup:

```bash
echo "start litellm"
cd /xxx/litellm
tar -zxvf litellm_offline_packages_py311_11090.tar.gz

cd litellm_offline_packages_py311_11090
pip install 'litellm[proxy]==1.109.0' \
  --no-index \
  --find-links ./ \
  --no-cache-dir

cd /xxx/litellm
litellm --config config.yaml --port <LITELLM_PORT>
```

>[!NOTE]NOTE
>
> - `--no-index --find-links ./` forces pip to resolve dependencies only from the local directory and not access any online source.

## Configuration

The `config.yaml` example and the meaning of each field are as follows:

```yaml
model_list:
  - model_name: "*"
    litellm_params:
      model: hosted_vllm/<MODEL_NAME>
      api_base: http://<MOTOR_HOST>:<MOTOR_PORT>/v1
      api_key: "none"
      drop_params: true
```

| Field | Description |
|---|---|
| `model_list` | The LiteLLM routing model list. |
| `model_name` | The model alias exposed to clients. Setting it to `"*"` means wildcard, so any model name passed by a client is forwarded according to this entry. |
| `litellm_params.model` | The backend model identifier. The `hosted_vllm/` prefix declares that the backend is a hosted vLLM (OpenAI-compatible) service endpoint, based on which LiteLLM calls `api_base` using the OpenAI protocol (`/v1/chat/completions`); `<MODEL_NAME>` is the actually deployed model name (replace it with the real model name of the backend service, such as `deepseek` or `qwen3`), and it must match the `served_model_name` configured in Motor's `user_config.json`. |
| `litellm_params.api_base` | The OpenAI-compatible interface address of the Motor service, in the format `http://<MOTOR_HOST>:<MOTOR_PORT>/v1`. See [IP/Port and Configuration of the Service Interface](../api/README.md#ipport-and-configuration-of-the-service-interface). |
| `litellm_params.api_key` | The API Key used to access Motor. Fill in `"none"` when Motor does not enable authentication. |
| `litellm_params.drop_params` | When set to `true`, LiteLLM filters request fields according to the parameter support table; this table does not represent the actual support of the backend inference engine version. If parameter errors still occur, explicitly remove the corresponding field (see [FAQ](#backend-inference-engine-does-not-support-certain-parameters-causing-errors)). |

>[!NOTE]NOTE
> The authentication of LiteLLM Proxy is controlled by the master key: authentication is enabled when either `general_settings.master_key` in `config.yaml` or the `LITELLM_MASTER_KEY` environment variable exists; otherwise, there is no authentication. A deployment without authentication is only recommended for test environments, and the service port should be restricted to trusted networks. After authentication is enabled, Anthropic-protocol clients must carry the Key (for example `x-api-key: <MASTER_KEY>` or `Authorization: Bearer <MASTER_KEY>`), while OpenAI-protocol clients use `Authorization: Bearer <MASTER_KEY>`.
>
> If API Key authentication is enabled on the Motor side (`api_key_config.enable_api_key=true`), change `api_key` to the actual Key value and adjust the request headers according to Motor's `header_name`/`key_prefix` configuration. See [Security, Authentication, and Rate Limiting](../api/README.md#security-authentication-and-rate-limiting).

## Call Verification

After LiteLLM starts, you can call its `/v1/messages` interface directly using the Anthropic protocol; LiteLLM adapts it automatically and forwards it to Motor.

- Non-streaming call:

    ```bash
    curl -X POST "http://127.0.0.1:<LITELLM_PORT>/v1/messages" \
      -H "Content-Type: application/json" \
      -H "x-api-key: any" \
      -d '{
        "model": "<MODEL_NAME>",
        "messages": [
          { "role": "user", "content": "Hello" }
        ],
        "max_tokens": 128
      }'
    ```

- Streaming call:

    ```bash
    curl -N -X POST "http://127.0.0.1:<LITELLM_PORT>/v1/messages" \
      -H "Content-Type: application/json" \
      -H "x-api-key: any" \
      -d '{
        "model": "<MODEL_NAME>",
        "messages": [
          { "role": "user", "content": "Hello" }
        ],
        "max_tokens": 128,
        "stream": true
      }'
    ```

>[!NOTE]NOTE
> Because `model_name` in `config.yaml` is set to the wildcard `"*"`, any model name passed by a client is routed to `hosted_vllm/<MODEL_NAME>`.

The return is in the Anthropic Messages response format (`type: message`, the `content` array, the `usage` field, and so on). For the structure, see [Anthropic Messages Interface Response Examples](../api/service_interfaces.md#anthropic-messages-interface).

### Stop Sequence Verification

LiteLLM converts the Anthropic `stop_sequences` to the OpenAI `stop`; the backend inference engine must support `stop`. The following example verifies whether the stop sequence takes effect:

```bash
curl -X POST "http://127.0.0.1:<LITELLM_PORT>/v1/messages" \
  -H "Content-Type: application/json" \
  -H "x-api-key: any" \
  -d '{
    "model": "<MODEL_NAME>",
    "max_tokens": 128,
    "messages": [
      { "role": "user", "content": "Output A, B, C in sequence, then END." }
    ],
    "stop_sequences": ["END"]
  }'
```

When the stop sequence takes effect, the response content should end before `END`. Note that LiteLLM currently maps the OpenAI `stop` uniformly to the Anthropic `end_turn` and does not backfill the specific stop sequence that was hit, so `stop_reason` is usually `end_turn` and `stop_sequence` is `null`; if the client relies on the `stop_sequence` field, judge based on the response content or use the native Anthropic interface of the backend inference engine directly. If the model still outputs `END`, confirm the LiteLLM version and check whether the backend inference engine supports the OpenAI `stop` parameter.

### Tool Call Verification

Agent scenarios such as Claude Code require additional verification of tool calls. The following examples use the `tools` field in the Anthropic format.

1. Non-streaming tool call:

    ```bash
    curl -X POST "http://127.0.0.1:<LITELLM_PORT>/v1/messages" \
      -H "Content-Type: application/json" \
      -H "x-api-key: any" \
      -d '{
        "model": "<MODEL_NAME>",
        "max_tokens": 256,
        "messages": [
          { "role": "user", "content": "What's the weather in the city today? Please call the tool to check." }
        ],
        "tools": [
          {
            "name": "get_weather",
            "description": "Get the weather for a given city.",
            "input_schema": {
              "type": "object",
              "properties": {
                "city": { "type": "string" }
              },
              "required": ["city"]
            }
          }
        ]
      }'
    ```

    In the expected response, `stop_reason` is `tool_use`, `content` contains a content block with `type: tool_use`, and `input` is valid JSON; if only ordinary text is returned or an error is reported, check the tool call configuration of the backend inference engine (see [Agent Scenarios Such as Claude Code](#agent-scenarios-such-as-claude-code)).

2. Tool result feedback: splice the `tool_use` block and the tool execution result `tool_result` from the previous step into `messages` and make another request. The expected result is normal text with `stop_reason` of `end_turn`, used to verify that the tool result can be correctly fed back to the backend inference engine.

    ```bash
    curl -X POST "http://127.0.0.1:<LITELLM_PORT>/v1/messages" \
      -H "Content-Type: application/json" \
      -H "x-api-key: any" \
      -d '{
        "model": "<MODEL_NAME>",
        "max_tokens": 256,
        "messages": [
          { "role": "user", "content": "How's the weather in the city today? Query it with a tool." },
          { "role": "assistant", "content": [
            { "type": "tool_use", "id": "<TOOL_USE_ID>", "name": "get_weather", "input": { "city": "City" } }
          ]},
          { "role": "user", "content": [
            { "type": "tool_result", "tool_use_id": "<TOOL_USE_ID>", "content": "Sunny, 25°C" }
          ]}
        ]
      }'
    ```

3. Streaming tool call: add `"stream": true` to the non-streaming tool call request body and receive SSE with `curl -N`. The expected event stream contains `content_block_start` (`content_block.type` is `tool_use`) and `input_json_delta`, and the final `message_delta` has a `stop_reason` of `tool_use`.

You can also call LiteLLM directly through the Anthropic SDK. First install the SDK on the client:

```bash
pip install anthropic
```

Then run the following Python example:

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="http://127.0.0.1:<LITELLM_PORT>",
    api_key="any",
)
msg = client.messages.create(
    model="<MODEL_NAME>",
    max_tokens=128,
    messages=[{"role": "user", "content": "Hello"}],
)
print(msg.content)
```

## FAQ

### Calling `/v1/messages` Returns 404 or 401

- Returns 404: confirm that you installed `litellm[proxy]` (with the `[proxy]` extra), not just `litellm`; the Proxy routing is provided by that extra.
- Returns 401: LiteLLM enables authentication when a master key is configured (`general_settings.master_key` or `LITELLM_MASTER_KEY`), and the request must carry that Key (for the passing method, see [Configuration](#configuration)). To disable authentication in a test environment, run `unset LITELLM_MASTER_KEY` before startup and remove `master_key` from the configuration.

### Connection Refused When Forwarding to Motor

- Check whether the IP and port in `api_base` point to the Motor inference service interface. For the port value, see [IP/Port and Configuration of the Service Interface](../api/README.md#ipport-and-configuration-of-the-service-interface).
- Confirm that the placeholders such as `<MOTOR_HOST>`, `<MOTOR_PORT>`, and `<MODEL_NAME>` in `config.yaml` have all been replaced with the actual deployment values before starting.

### Some Dependencies Not Found During Offline Installation

- Confirm that `pip download` is run on a Linux download machine; if it is run on a non-Linux download machine, check whether Linux-specific dependencies such as `uvloop` and `pyroscope-io` are included in the offline package (see [Prepare the Offline Installation Package](#prepare-the-offline-installation-package) for the reason).
- If some dependencies have no prebuilt wheel on aarch64, `--only-binary=:all:` reports an error and indicates the missing package name; you can try lowering that dependency's version or download it additionally on a target-architecture machine and merge it into the same directory.

### Backend Inference Engine Does Not Support Certain Parameters Causing Errors

When the backend inference engine version is old, it may not recognize the fields converted by LiteLLM (for example `reasoning_effort`), while `drop_params` is based on LiteLLM's static parameter support table and cannot recognize such version differences.

- `drop_params: true` can only filter according to that table and may still pass fields through to the backend inference engine and cause errors; `litellm_settings.drop_params` only applies the same rule to models that are not configured individually, and cannot cover all backend inference engine version differences.
- If a field is confirmed to cause an error, delete it from the client request, or specify the protocol-converted field name through `additional_drop_params` in the `litellm_params` of the corresponding model:

    ```yaml
    litellm_params:
      additional_drop_params: ["reasoning_effort", "top_k"]
    ```

    The Anthropic `thinking` is first converted to the OpenAI `reasoning_effort`, so when dropping the thinking parameter, fill in `reasoning_effort`; filling in `thinking` has no effect.

### Claude Code Tool Calls Do Not Take Effect

- Confirm that the backend inference engine has enabled automatic tool calls and configured a parser matching the model (see [Agent Scenarios Such as Claude Code](#agent-scenarios-such-as-claude-code) for the configuration method).
- First use `curl` to verify non-streaming and streaming tool calls and tool result feedback following [Tool Call Verification](#tool-call-verification); if ordinary conversation works but `stop_reason` is never `tool_use`, it is usually because the backend inference engine has not enabled tool calls or the parser does not match the model.
