# Enabling the Coordinator in the vLLM Ascend Image

The Coordinator receives client requests and dispatches inference to Prefill (P) and Decode (D) instances. The following example uses 2 Prefill and 2 Decode (2P2D). The four instances are deployed on four hosts respectively, with the HTTP inference port being `7100` for all of them. The inference entry of the Coordinator is `192.0.2.10:8000`.

| Target | Preparation |
| --- | --- |
| [Basic load balancing](#basic-load-balancing) | HTTP inference addresses of P and D |

The following commands use the standalone package `mindie-motor-coord` in the image. This package is not published on public PyPI; running `python3 -m pip install mindie-motor-coord` directly fails because the distribution cannot be found. For other environments, install it from the internal index or the offline wheel provided with the version, for example, `python3 -m pip install /path/to/mindie_motor_coord-*.whl`. The example uses the model service name `qwen`. During deployment, replace `192.0.2.10` with the local IP of the Coordinator container, and fill in the model name and the IPs and ports of the engines according to the actual environment.

## Basic Load Balancing

**1. Start the P and D instances.** Start two Prefill and two Decode instances serving the same model, and confirm that the Coordinator container can access the HTTP inference ports of the four instances. For the engine startup parameters, see the P and D startup steps in the community tutorial, skipping the Proxy startup commands in them. [vLLM Ascend engine deployment tutorial](https://docs.vllm.ai/projects/ascend/zh-cn/v0.30.0/tutorials/models/DeepSeek-V4.1-Flash.html#52-1p1d-pd)

**2. Start the Coordinator.** Run the following command in the Coordinator container. Each `--prefill` or `--decode` registers one instance.

```bash
python3 -m coord \
  --host 192.0.2.10 \
  --port 8000 \
  --prefill '192.0.2.11:7100' \
  --prefill '192.0.2.12:7100' \
  --decode '192.0.2.21:7100' \
  --decode '192.0.2.22:7100'
```

> To adjust the request timeout or the instance circuit breaking policy, see the [appendix example](#basic-load-balancing-configuration-parameters) to create a `coordinator.json`, and append `--config ./coordinator.json` to the end of the preceding startup command.

`Coordinator ready with 4 registered instances` indicates that all four instances have been registered. Keep the Coordinator process running. For the complete options, see [Coordinator Command-Line Parameters](#coordinator-command-line-parameters) in the appendix.

**3. Verify inference.** Open another terminal in the same container, replace `qwen` with the actually registered model name, and run the following command.

```bash
curl 'http://192.0.2.10:8000/v1/completions' \
  --request POST \
  --connect-timeout 5 \
  --max-time 120 \
  --header 'Content-Type: application/json' \
  --data '{
    "model": "qwen",
    "prompt": "The capital of France is",
    "max_tokens": 16,
    "temperature": 0.7,
    "top_p": 1.0,
    "stream": false
  }'
```

If `choices[0].text` in the response contains the generated text, inference is successful.

## Appendix

### Management Interface, Layerwise Connector, and Service Start/Stop

- The management interface listens on `127.0.0.1` only.
- When the **Layerwise Connector** is used, append `--dispatch-mode cdp` to the startup command, and set `POD_IP` or `--host` to the Coordinator address accessible to Decode. The callback ports of the workers are assigned consecutively from `worker_metaserver_base_port` and must be reachable by Decode.
- The complete Motor package also provides `python3 -m motor.coord`. Pressing Ctrl+C in the startup terminal stops the service, and running the startup command again re-registers the instances.

### Coordinator Command-Line Parameters

Both `--prefill` and `--decode` support address groups. Multiple ports of the same instance on one host are separated by commas, and addresses across hosts are separated by semicolons. Address groups containing semicolons must be quoted.

| Parameter | Required | Default Value | Description |
| --- | --- | --- | --- |
| `--host HOST` | No | `0.0.0.0` | Local IPv4 address the inference service listens on. |
| `--port PORT` | No | `8000` | Port the inference service listens on, from 1 to 65535. |
| `--prefill GROUP` | Yes | None | Specifies the HTTP address group of one Prefill instance at a time. Repeat this parameter to register multiple instances. |
| `--decode GROUP` | Yes | None | Specifies the HTTP address group of one Decode instance at a time. Repeat this parameter to register multiple instances. |
| `--config FILE` | No | Built-in configuration | Loads the specified JSON file, for example, `./coordinator.json`. The inference address and port explicitly set in the file take precedence over the corresponding command-line parameters. |
| `--dispatch-mode MODE` | No | `cpcd` | P and D request dispatch mode, either `cpcd` or `cdp`. Select `cdp` when the Layerwise Connector is used. |
| `--startup-timeout SECONDS` | No | 120 seconds | Maximum time to wait for the service to be ready after the instance topology is submitted, in seconds; must be a positive integer. |
| `--component-startup-timeout SECONDS` | No | 600 seconds | When Render or KV Conductor is enabled, the maximum time to wait for components to pass the startup health check, in seconds; must be a positive integer. |
| `-h`, `--help` | No | — | Shows the parameters supported by the currently installed version and exits. |

### Example Fields of `coordinator.json`

The following uses Prefill KV affinity as an example.

**Render tokenization service (`render_config`)**

| Field | Configuration Description |
| --- | --- |
| `enable`, `backend` | Set `enable` to `true` to enable Render. When `rust` is selected, the image must provide `vllm-rs`. Fill in `python` when the vLLM Python Render is used. |
| `endpoint` | HTTP address at which the Coordinator calls Render in this container. Omitting this field uses the default value `127.0.0.1:8100`. If the port is occupied, keep `host` as `127.0.0.1` and change only `port` to an idle port. |
| `launch_args` | `model` is the model directory in the container, and `served_model_name` is the model name provided externally by P and D, which is `qwen` in this example. |

**P and D scheduling policy (`scheduler_config`)**

| Field | Configuration Description |
| --- | --- |
| `prefill_scheduler_type` | Basic load balancing uses `load_balance` by default. In this example, it is set to `kv_cache_affinity`, so Prefill selection combines the prefix cache hit status and instance load. |
| `decode_scheduler_type` | Keep the default value `load_balance`, selecting Decode instances by load. |
| `kv_conductor_config` | Configures the service address and KV event source of KV Conductor for the Coordinator to query the cache hit status of each Prefill. See the table below for the fields. |

**KV Conductor (`scheduler_config.kv_conductor_config`)**

| Field | Configuration Description |
| --- | --- |
| `conductor_service`, `http_server_port` | HTTP address for the Coordinator to access KV Conductor. In this example, the service is started in the same container, with the address `127.0.0.1:13333`. |
| `store_backend`, `engine_type` | Fill in the KV cache backend and inference engine used in the deployment, which are `Mooncake` and `vLLM` in this example. |
| `model_path` | Model directory, the same as `launch_args.model` of Render. |
| `block_size` | Number of tokens of each KV cache block. Keep it consistent with the block size in the main-attention KV events published by Prefill; `128` in this example. |
| `npu_endpoint` | Address template for KV Conductor to subscribe to Prefill cache events. Keep `*`, and the Coordinator fills in the IP of each Prefill. The port is the publishing port configured in `--kv-events-config` of Prefill. |

In this example, both Prefill hosts publish events on the local port `28557`. Therefore, configuring `tcp://*:28557` only once lets KV Conductor connect to `tcp://192.0.2.11:28557` and `tcp://192.0.2.12:28557` respectively.

### Basic Load Balancing Configuration Parameters

To customize the configuration, create a `coordinator.json` in the directory where the startup command is executed. The following example disables instance circuit breaking, and the other fields use the built-in default values and can be omitted as needed.

```json
{
  "inference_workers_config": {
    "num_workers": 4
  },
  "scheduler_config": {
    "prefill_scheduler_type": "load_balance",
    "decode_scheduler_type": "load_balance"
  },
  "render_config": {
    "enable": false
  },
  "exception_config": {
    "first_token_timeout": 600,
    "decode_first_token_timeout": 480,
    "infer_timeout": 3600,
    "connect_timeout": 5
  },
  "circuit_config": {
    "enable": false
  }
}
```

| Configuration Item | Field | Type and Value | Built-in Default Value | Description |
| --- | --- | --- | --- | --- |
| `inference_workers_config` | `num_workers` | Positive integer | `4` | Number of processes that handle inference requests. |
| `scheduler_config` | `prefill_scheduler_type` | String | `load_balance` | Selects Prefill instances by load. |
| `scheduler_config` | `decode_scheduler_type` | String | `load_balance` | Selects Decode instances by load. |
| `render_config` | `enable` | Boolean | `false` | Whether to enable the Render tokenization service. Can remain disabled for basic load balancing. |
| `exception_config` | `first_token_timeout` | Positive integer, seconds | `600` | Timeout for waiting for Prefill to return results. |
| `exception_config` | `decode_first_token_timeout` | Positive integer, seconds | `480` | In the default `cpcd` mode, the maximum time from Prefill completion to receiving the first complete streaming event from Decode. Non-streaming requests are not subject to this item. |
| `exception_config` | `infer_timeout` | Positive integer, seconds | `3600` | Timeout of the entire inference request, covering both the P and D phases. Non-streaming Decode also uses this value. |
| `exception_config` | `connect_timeout` | Non-negative number, seconds | `5` | Timeout for establishing a TCP connection with an instance. When set to `0`, the timeout of the current phase is used. |
| `circuit_config` | `enable` | Boolean | `true` | Whether to enable instance circuit breaking. Set to `false` in this example. The following three parameters take effect only when circuit breaking is enabled. The Coordinator must be restarted after the circuit breaking configuration is modified. |
| `circuit_config` | `failure_threshold` | Positive integer | `3` | When an instance fails consecutively for this number of times, circuit breaking is triggered, and requests are no longer dispatched to that instance. |
| `circuit_config` | `probe_interval_s` | Positive number, seconds | `30.0` | Normal instances are actively probed at this interval. After an instance is circuit-broken or a recovery probe fails, the next recovery probe is initiated after this interval. |
| `circuit_config` | `probe_timeout_s` | Positive number, seconds | `20.0` | During active probing and recovery probing, the timeout for waiting for the engine to complete a single generation probe. |
