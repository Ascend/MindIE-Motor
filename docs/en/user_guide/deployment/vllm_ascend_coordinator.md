# Enabling Coordinator in the vLLM Ascend Image

Coordinator receives client requests and dispatches inference to Prefill (P) and Decode (D) instances. Both startup methods below use 2 Prefill and 2 Decode instances (2P2D); the four instances are deployed on four separate hosts, and their HTTP inference ports are all `7100`. The inference entry point of Coordinator is `192.0.2.10:8000`.

| Goal | What to prepare |
| --- | --- |
| [Basic load balancing](#basic-load-balancing) | HTTP inference addresses of P and D |
| [Enable Prefill KV affinity](#enable-prefill-kv-affinity) | HTTP inference addresses of P and D, the KV event port of Prefill, and `coordinator.json` |

The commands below use the standalone package `mindie-motor-coord` in the image. To install it, run `python3 -m pip install mindie-motor-coord` in the container. The example uses the model service name `qwen`; during deployment, replace `192.0.2.10` with the local IP of the Coordinator container, and fill in the model name and the IPs and ports of each engine according to the actual environment.

## Basic Load Balancing

**1. Start the P and D instances.** Start two Prefill and two Decode instances that serve the same model, and confirm that the Coordinator container can access the HTTP inference ports of the four instances. For engine startup parameters, refer to the P and D startup steps in the community tutorial, and skip the Proxy startup command. [vLLM Ascend engine deployment tutorial](https://docs.vllm.ai/projects/ascend/en/v0.30.0/tutorials/models/DeepSeek-V4.1-Flash.html#52-1p1d-pd-disaggregated-deployment)

**2. Start Coordinator.** Run the following command in the Coordinator container. Each `--prefill` or `--decode` registers one instance.

```bash
python3 -m coord \
  --host 192.0.2.10 \
  --port 8000 \
  --prefill '192.0.2.11:7100' \
  --prefill '192.0.2.12:7100' \
  --decode '192.0.2.21:7100' \
  --decode '192.0.2.22:7100'
```

Seeing `Coordinator ready with 4 registered instances` indicates that all four instances are registered. Keep the Coordinator process running. For the full options, see [Coordinator Command-Line Arguments](#coordinator-command-line-arguments) in the appendix.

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

The generated text in `choices[0].text` in the response indicates that inference is successful.

## Enable Prefill KV Affinity

When multiple Prefills serve the same model, Coordinator can preferentially send requests to the Prefill that has cached the same prefix. Render is responsible for tokenization, KV Conductor tracks the caches of each Prefill, and Decode continues to use load balancing.

**1. Check the Coordinator version.** Run `python3 -m coord --help` in the Coordinator container and confirm that the output includes `--config FILE`. If this option is missing, update to a standalone package or image that supports it.

**2. Enable KV events on the two Prefills.** Append the following parameters to the original `vllm serve` command of each Prefill, and then start the engine. Confirm that the KV Conductor can access port `28557` of the two Prefill hosts. Start both Decodes as before.

```bash
  --block-size 128 \
  --enable-prefix-caching \
  --kv-events-config '{
    "enable_kv_cache_events": true,
    "publisher": "zmq",
    "endpoint": "tcp://*:28557",
    "topic": "kv-events"
  }'
```

**3. Prepare `coordinator.json`.** You can create a new `coordinator.json` in the current directory of the Coordinator container and paste the complete example below, or directly edit the file of the same name provided with the package. For the path of the bundled file, see the `--config FILE` description in `python3 -m coord --help`.

```json
{
  "render_config": {
    "enable": true,
    "backend": "rust",
    "endpoint": {
      "host": "127.0.0.1",
      "port": 8100
    },
    "launch_args": {
      "model": "/models/Qwen",
      "served_model_name": "qwen"
    }
  },
  "scheduler_config": {
    "prefill_scheduler_type": "kv_cache_affinity",
    "decode_scheduler_type": "load_balance",
    "kv_conductor_config": {
      "conductor_service": "127.0.0.1",
      "http_server_port": 13333,
      "store_backend": "Mooncake",
      "engine_type": "vLLM",
      "model_path": "/models/Qwen",
      "block_size": 128,
      "npu_endpoint": "tcp://*:28557"
    }
  }
}
```

For the purpose of each field, see [`coordinator.json` Example Fields](#coordinatorjson-example-fields) in the appendix.

> The Rust Render in the example supports text-only input. When using the default GLM model configuration that enables multimodal by default, set `render_config.backend` to `python`. [vLLM v0.34.0 Rust Render notes](https://github.com/vllm-project/vllm/blob/v0.34.0/rust/README.md#engine-free-renderer)

**4. Load the configuration and register instances.** Run the following command in the directory where the `coordinator.json` saved in step 3 is located.

```bash
python3 -m coord \
  --host 192.0.2.10 \
  --port 8000 \
  --config ./coordinator.json \
  --prefill '192.0.2.11:7100' \
  --prefill '192.0.2.12:7100' \
  --decode '192.0.2.21:7100' \
  --decode '192.0.2.22:7100'
```

**5. Verify KV affinity.** After seeing `Coordinator ready with 4 registered instances`, open another terminal in the same container and send two requests with the same long prefix to `http://192.0.2.10:8000/v1/completions`.

- The first request uses a prefix that is not yet cached, with a length that covers at least two cache blocks (256 tokens in this example). After the request completes, note the selected `instance` and `endpoint` in Coordinator's Prefill scheduling log.
- The second request keeps the same prefix. Check the Prefill scheduling log of this request; `policy=kv_cache_affinity` indicates that the affinity policy is used. If `matched` is greater than zero and `instance` and `endpoint` are the same as the first request, it means the Prefill that holds the cached prefix was selected this time.

## Appendix

### Management Interface, Layerwise Connector, and Service Start/Stop

- The management interface listens only on `127.0.0.1`.
- When using the **Layerwise Connector**, append `--dispatch-mode cdp` to the startup command, and set `POD_IP` or `--host` to the Coordinator address that Decode can access. The callback ports of each worker are allocated consecutively starting from `worker_metaserver_base_port` and must be reachable by Decode.
- The full Motor package also provides `python3 -m motor.coord`. Press Ctrl+C in the startup terminal to stop the service; re-run the startup command to register the instances again.

### Coordinator Command-Line Arguments

Both `--prefill` and `--decode` support address groups. Multiple ports of the same instance on one host are separated by commas, and addresses across hosts are separated by semicolons. Address groups containing semicolons must be enclosed in quotes.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `--host HOST` | No | `0.0.0.0` | The local IPv4 address on which the inference service listens. |
| `--port PORT` | No | `8000` | The port on which the inference service listens, ranging from 1 to 65535. |
| `--prefill GROUP` | Yes | None | Specifies the HTTP address group of one Prefill instance. Repeat this parameter to register multiple instances. |
| `--decode GROUP` | Yes | None | Specifies the HTTP address group of one Decode instance. Repeat this parameter to register multiple instances. |
| `--config FILE` | No | Built-in configuration | Loads the specified JSON file, for example `./coordinator.json`. The inference addresses and ports explicitly set in the file take precedence over the corresponding command-line parameters. |
| `--dispatch-mode MODE` | No | `cpcd` | The P/D request dispatch mode, which can be `cpcd` or `cdp`. Select `cdp` when using the Layerwise Connector. |
| `--startup-timeout SECONDS` | No | 120 seconds | The maximum time to wait for the service to become ready after submitting the instance topology, in seconds; must be a positive integer. |
| `--component-startup-timeout SECONDS` | No | 600 seconds | The maximum time to wait for a component to pass the startup health check when Render or KV Conductor is enabled, in seconds; must be a positive integer. |
| `-h`, `--help` | No | — | Displays the parameters supported by the currently installed version and exits. |

### `coordinator.json` Example Fields

**Render tokenization service (`render_config`)**

| Field | Configuration description |
| --- | --- |
| `enable`, `backend` | Set `enable` to `true` to enable Render. When `rust` is selected, the image must provide `vllm-rs`. Use `python` for the vLLM Python Render. |
| `endpoint` | The HTTP address used by Coordinator to call Render in this container. Omit this field to use the default `127.0.0.1:8100`. If the port is occupied, keep `host` as `127.0.0.1` and change only `port` to a free port. |
| `launch_args` | `model` is the model directory in the container, and `served_model_name` is the model name provided by P and D to the outside, which is `qwen` in this example. |

**P and D scheduling policies (`scheduler_config`)**

| Field | Configuration description |
| --- | --- |
| `prefill_scheduler_type` | Basic load balancing uses `load_balance` by default. This example sets it to `kv_cache_affinity`, which selects Prefill based on both the prefix cache hit status and the instance load. |
| `decode_scheduler_type` | Keep the default `load_balance` to select Decode instances by load. |
| `kv_conductor_config` | Configures the service address of KV Conductor and the KV event source, so that Coordinator can query the cache hit status of each Prefill. See the table below for the fields. |

**KV Conductor (`scheduler_config.kv_conductor_config`)**

| Field | Configuration description |
| --- | --- |
| `conductor_service`, `http_server_port` | The HTTP address for Coordinator to access KV Conductor. In this example, the service is started in the same container at `127.0.0.1:13333`. |
| `store_backend`, `engine_type` | The KV cache backend and inference engine used for deployment, which are `Mooncake` and `vLLM` in this example. |
| `model_path` | The model directory, which must be the same as `launch_args.model` of Render. |
| `block_size` | The number of tokens per KV cache block. It must be consistent with the block size in the primary attention KV events published by Prefill, which is `128` in this example. |
| `npu_endpoint` | The address template for KV Conductor to subscribe to Prefill cache events. Keep `*`; Coordinator fills in the IP of each Prefill. The port is the publishing port configured in `--kv-events-config` of Prefill. |

In this example, both Prefills publish events on port `28557` of their own hosts. Therefore, you only need to configure `tcp://*:28557` once, and KV Conductor will connect to `tcp://192.0.2.11:28557` and `tcp://192.0.2.12:28557` respectively.
