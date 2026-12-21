# Coordinator Standalone Deployment

Deploy MindIE Motor Coordinator standalone on a physical machine or virtual machine (without K8s) to connect to existing native vLLM Prefill/Decode engines, supporting multiple P and multiple D. The Coordinator is a pure CPU service and does not depend on the NPU, Controller, or Node Manager.

## Python Entry Point

The standalone package uses `python3 -m coord`; after Motor is installed, you can also use `python3 -m motor.coord`. Both register instances through `--prefill` and `--decode`. When `--config` is omitted, basic load balancing is used.

When text tokenization and Prefill KV affinity are needed, check the path of the bundled JSON from `python3 -m coord --help` and copy it as `./coordinator.json`. The template has Rust Render, a local Conductor, and affinity scheduling enabled by default. Set `launch_args.model` and `kv_conductor_config.model_path` to the model directory inside the container, and set `served_model_name` to the engine's external service name. Confirm that Prefill has prefix caching and KV event publishing enabled, and that `block_size` and `npu_endpoint` are consistent with the engine.

```bash
python3 -m coord --config ./coordinator.json --host 10.0.0.5 \
  --prefill '10.0.0.1:7100,7101' --decode 10.0.0.2:7200
```

## Overall Shell Deployment Process

1. Obtain the code and install the dependencies and MindIE Motor.
2. (Optional) Write `coordinator.json`.
3. Start the Coordinator.
4. Register P/D instances.
5. Verify end to end.

## Prerequisites

| Dimension | Requirement |
|----|------|
| OS | Linux (aarch64 / x86_64), with the same glibc as the runtime environment. |
| Python | 3.11 or later. |
| Editable source code (Method A) | A working Rust toolchain is available (`cargo --version` succeeds); obtain the Rust installation steps yourself. |
| Self-packaged whl (Method B) | `curl` and a C compiler (`build-essential` / `gcc`); when cargo is unavailable, `build.sh` installs it through rustup. |
| Network | The HTTP ports of all P/D engines are reachable (commonly `8000` / `10000`). |
| Ports | Ports `1025` (inference) / `1026` (management) / `1027` (observability) on the local machine are free. |

## Installation

### Installing Dependencies

Use the following commands to install the dependencies:

```bash
git clone https://gitcode.com/Ascend/MindIE-Motor.git
cd MindIE-Motor
git checkout master

python3 -m venv /opt/motor-coord/venv
source /opt/motor-coord/venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### Installing MindIE Motor

- **Method A: Editable source code**

  Prerequisite for this method: a working cargo is available, and pip does not compile Rust.

  ```bash
  pip install --no-deps -e .
  cargo build --release --manifest-path motor/coordinator/workload_shm_rs/Cargo.toml
  ```

  **`pip install --no-deps -e .`**: only makes the source tree an editable installation; it does not compile Rust. With a working cargo in place, you must separately build two artifacts: `libmindie_workload_shm.so` (required for the Coordinator to start) and `kv-conductor` (required only for [Appendix B: KV Cache Affinity Scheduling (Optional)](#appendix-b-kv-cache-affinity-scheduling-optional)). At run time they are loaded from the `target/release/` directory of the corresponding crate, so there is no need to copy them to `lib/` or `bin/` again. After modifying a `.rs` file, run the above `cargo build --release` again for the corresponding crate. This page does not describe the Rust toolchain installation.

  >[!NOTE] Note
  >To enable [Appendix B: KV Cache Affinity Scheduling (Optional)](#appendix-b-kv-cache-affinity-scheduling-optional), you must also build kv-conductor (libzmq must already be available on the local machine):
  >
  >```bash
  >cargo build --release --manifest-path motor/kv_conductor/Cargo.toml
  >```

- **Method B: Self-packaged whl**

  Prerequisite for this method: workload-shm must be enabled. When cargo and libzmq are detected, kv-conductor is also built; when zmq is missing, it is skipped automatically.

  ```bash
  bash build.sh
  pip install --no-deps --force-reinstall dist/motor-*.whl
  ```

  To explicitly skip kv-conductor, replace `bash build.sh` with `SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh`.

  >[!NOTE] Note
  >- When `lib/*.so` / `bin/kv-conductor` already exist, `bash build.sh` skips cargo by default; after modifying `.rs` files, use `SKIP_WORKLOAD_SHM_BUILD=0` / `SKIP_KV_CONDUCTOR_BUILD=0`.
  >- When rustup cannot be installed, use `WORKLOAD_SHM_PREBUILT=/path/to/libmindie_workload_shm.so`.
  >- The resulting wheel must contain `libmindie_workload_shm.so`; when the library is missing, `build.sh` refuses to emit the package and prints `refusing to emit`. When the conductor binary is missing and both cargo and libzmq are available, `kv-conductor` is also included (`unzip -l dist/motor-*.whl | grep -E 'kv-conductor|libmindie_workload_shm.so'`).

- **Method C: Using an existing whl package**

  ```bash
  pip install --no-deps --force-reinstall /path/to/motor-*.whl
  ```

  **`--no-deps`**: the whl does not declare dependencies, so `requirements.txt` must be installed first. For offline scenarios, see [Appendix A: Offline Installation](#appendix-a-offline-installation).

## Configuration File (Optional)

The main procedure performs startup, registration, and verification on the machine where the Coordinator resides by default, and no configuration file is required. The Coordinator listens on `127.0.0.1` by default, so the subsequent commands can be copied and executed directly.

For cross-host access, or when using Docker / Kubernetes deployment, configure the listening address as described in [Appendix D: Listening Address](#appendix-d-listening-address). When the management port `1026` is exposed beyond the local machine, production environments should also enable a dedicated API key as described in [Appendix E: Management Plane API Key](#appendix-e-management-plane-api-key).

## Starting the Coordinator

Run the following in an environment where Motor is already installed. The script first uses `lib/motor_infer_listener.py` in the same directory to check the inference port. When copying the startup script separately, use a Motor wheel of the same version, or copy that helper file into a `lib/` directory next to the script as well.

If the configured inference port is already occupied, the script shows candidate ports. Enter `y` to confirm and continue. After the script confirms that the Coordinator is listening on the inference port, it prints the actual port and node IP at the end for the client to construct the inference address. You can register P/D instances separately as described in the next section. Before registration, `/readiness` may still be false. When using the default management port, you can run `curl http://127.0.0.1:1026/liveness` to check whether the process is alive.

```bash
source /opt/motor-coord/venv/bin/activate
./examples/deployer/coordinator-only.sh
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

The script reads the same configuration through `CoordinatorConfig.from_json` and adds no further switches. When `render_config.enable` is the boolean true, Render is started. When enabled, you must explicitly provide a `model` and `served_model_name` accessible in the current environment in `render_config.launch_args`; see [Render Tokenization Deployment](../features/inference_scheduling/render.md) for a configuration example. If Render or kv-conductor exits with code 2 due to a configuration error, the script does not restart it and exits with that code. If `kv_conductor_config.http_server_port` is in the form `tcp://address:port`, only the port is used; when the value is 0, kv-conductor is not started and the script continues with the remaining processes. When Render is enabled, `render_config.endpoint` must be an object, with `endpoint.host` set to `127.0.0.1`, `localhost`, or `::1`; the process listens on that address, and `localhost` is treated as `127.0.0.1`. `endpoint.port` defaults to 8100, and an explicitly given value must be an integer from 1 to 65535. If the Ascend `set_env.sh` fails, the script continues. When the management port or kv port is null, it is treated as unconfigured and is not written as the string `None`. When `kv_conductor_config.conductor_service` is non-empty after configuration redirection, and its address with the port suffix removed is a local loopback address, kv-conductor is started; an empty string means it is disabled. The addresses and ports used for probing are exactly those bound by the processes, and no separate environment variable is read. If the script fails midway, it stops the processes already started in this run. Logs are in `/tmp/motor-coord/` by default (directory permissions 700); you can change the directory with `MOTOR_LOG_PATH`. `-h` only prints help and does not create the log directory.

## Registering P/D Instances

Each engine has been started with `vllm serve` / `python3 -m sglang.launch_server` and is reachable. One `--prefill` / `--decode` entry corresponds to one native instance; **register one business HTTP endpoint per native instance** (for a single DP, write only one `IP:PORT`). Standalone deployment currently supports only basic PD forwarding; see the multi-DP KV affinity limitations below. For the first deployment, use the default `set` to replace the entire table; for later addition, deletion, and query, see [Appendix C: Instance Addition, Deletion, and Query](#appendix-c-instance-addition-deletion-and-query).

```bash
python3 -m motor.coordinator.register \
    --prefill "10.10.0.11:8000" \
    --prefill "10.10.0.13:8000" \
    --decode  "10.10.0.12:8000" \
    --decode  "10.10.0.15:8000"
```

For vLLM engines started with `MooncakeConnectorV2`, when `use_layerwise` is `true` on both the P and D sides, use CDP registration so that Decode calls back to the Coordinator's worker to trigger Prefill. Across machines, Decode must be able to reach the worker's callback address and port.

```bash
python3 -m motor.coordinator.register set \
    --prefill 10.10.0.11:8000 --decode 10.10.0.12:8000 \
    --dispatch-capability concurrent_engine_sync
```

- After `coordinator-only.sh` starts the service, use `register set/add` to register instances.
- `--dispatch-capability` applies to all P/D instances in this registration.
- When submitting the external topology with curl, put `"dispatch_capabilities": "concurrent_engine_sync"` at the top level of the request body.
- CPCD deployments with `use_layerwise` set to `false` on both sides can keep the original command, or you can explicitly specify `prefill_handoff_decode`.
- This parameter only declares the scheduling mode of an already started engine. It can be omitted for the first registration with the default CPCD.
- When you run `register set` again for the same vLLM instance, omitting the parameter reuses the capability already registered and returned by `GET /instances`. Specify the parameter explicitly when switching modes.
- If an older Coordinator does not return this field, specify the original mode explicitly when updating an instance with a declared capability. Running `add` repeatedly for the same instance preserves the original capability.

When registering a SGLang engine, use `--engine-type sglang`, and specify that engine's `--disaggregation-bootstrap-port` for **each** `--prefill` group (the PD bootstrap rendezvous port):

```bash
python3 -m motor.coordinator.register \
    --engine-type sglang \
    --prefill "10.10.0.11:8000" --bootstrap-port 9100 \
    --prefill "10.10.0.13:8000" --bootstrap-port 9200 \
    --decode  "10.10.0.12:8000"
```

A native SGLang engine process exposes only one business HTTP port (`--port`), so two independent Prefill instances on the same IP are **two `--prefill` groups** and must use different bootstrap ports: each engine process binds that listening port separately, and sharing it causes an engine startup port conflict.

**Multi-DP limitations (current version)**: with SGLang `--dp-size > 1`, multiple DPs share one business HTTP port.
Standalone deployment currently does not register the instance-level `dp_size`, and the Conductor's KV event subscription covers only rank 0; therefore, multiple DPs support only basic PD forwarding and do not enable KV affinity. Do not fill in multiple HTTP ports for multiple DPs of the same process (the engine does not listen on them). Multiple endpoints within one group (joined by commas) are used only when the engine actually exposes a separate HTTP port for each DP. To use multi-DP KV affinity, use a separate process/port for each DP, or wait for support in a future version.

```bash
curl http://127.0.0.1:1026/instances   # List the registered instances
curl http://127.0.0.1:1026/readiness   # Whether scheduling is ready (requires both a usable P and D)
```

- The External Deployer can also send compact events directly to `POST /instances/refresh`.
- Coordinator standalone currently supports only a single model. When `model_name` is omitted, the Coordinator accesses `/v1/models` of the first reachable endpoint in the order of `instances[]`; when the interface returns only one model ID, that ID is adopted automatically. In multi-model scenarios, `model_name` must be explicitly carried at the top level of the request.
- `dispatch_capabilities` and `engine_type` can also be omitted to use their default values, so each element in `instances[]` only needs to provide `id`, `role`, and `endpoints[]`.

**`set` (SGLang) — use `sglang` as the engine and carry `bootstrap_port` for the prefill endpoints**:

```json
{
  "event": "set",
  "engine_type": "sglang",
  "instances": [
    {
      "id": 1,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.11:8000", "bootstrap_port": 9100}
      ]
    },
    {
      "id": 2,
      "role": "decode",
      "endpoints": [
        {"id": 0, "address": "10.0.0.21:8000"}
      ]
    }
  ]
}
```

### Request Templates

**`set` — replace the managed topology in full** (must be replayed on the first deployment or after the Coordinator restarts):

```json
{
  "event": "set",
  "instances": [
    {
      "id": 1,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.11:8000"}
      ]
    },
    {
      "id": 2,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.12:8000"}
      ]
    },
    {
      "id": 3,
      "role": "decode",
      "endpoints": [
        {"id": 0, "address": "10.0.0.21:8000"}
      ]
    }
  ]
}
```

**`add` — add to management**:

```json
{
  "event": "add",
  "instances": [
    {
      "id": 4,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.13:8000"}
      ]
    }
  ]
}
```

**`del` — remove from management** (`id` must be consistent with a registered instance):

```json
{
  "event": "del",
  "instances": [
    {
      "id": 4,
      "role": "prefill",
      "endpoints": [
        {"id": 0, "address": "10.0.0.13:8000"}
      ]
    }
  ]
}
```

```bash
# Save the set template above as topology_set.json and then run
curl -X POST http://127.0.0.1:1026/instances/refresh \
     -H 'Content-Type: application/json' \
     -d @topology_set.json
```

### Field Description

| Field | Level | Mandatory | Description |
|------|------|------|------|
| event | Top level | Yes | Event type: `set` for full replacement; `add` for incremental addition; `del` for incremental deletion. |
| model_name | Top level | No (mandatory for multiple models) | For a single model, it is obtained automatically from `/v1/models` of the first reachable endpoint by default; it must be explicitly specified when the interface returns multiple models. If the Coordinator is configured with `motor_coordinator_config.aigw.id`, the value must be consistent with it (case-insensitive). |
| dispatch_capabilities | Top level | No | Only `prefill_handoff_decode` (default, handoff) and `concurrent_engine_sync` (trigger/sync) are allowed; other values such as `decode_colocation` are rejected. When `engine_type=sglang`, it is internally unified as `concurrent_engine_sync`, and explicitly passing other values is rejected. |
| engine_type | Top level | No | Default `vllm`; `vllm` and `sglang` are supported, and all instances must use the same engine. With `sglang`, every endpoint of a prefill instance must carry `bootstrap_port`. |
| instances | Top level | Yes | List of instances involved in this batch; the complete topology for `set`, or an incremental subset for `add`/`del`. |
| instances[].id | Instance | Yes | Globally unique instance ID, an integer ≥ 1; must not be repeated within the same request. |
| instances[].role | Instance | Yes | Instance role: `prefill` or `decode`. |
| instances[].endpoints | Instance | Yes | Reachable engine HTTP endpoints of the instance, at least 1; standalone deployment currently registers one HTTP endpoint per native instance, and multi-DP KV affinity is not yet supported. |
| endpoints[].id | Endpoint | Yes | DP sequence number within the instance, an integer ≥ 0; must not be repeated within the same instance. |
| endpoints[].address | Endpoint | Yes | Engine `host:port`; for IPv6 use `[addr]:port` (for example, `"[2001:db8::1]:8200"`). |
| endpoints[].bootstrap_port | Endpoint | No | SGLang PD bootstrap rendezvous port (the engine's `disaggregation-bootstrap-port`), 1-65535; mandatory for every endpoint of a prefill instance when `engine_type=sglang`; for decode instances it must not be carried during `set`/`add` (carrying it is rejected), but is allowed during `del` for identity matching; for non-SGLang engines it must not be carried during `set`/`add` (also allowed during `del` for identity matching). When deleting by endpoint, this port participates in identity matching: if missing, 400 is returned; if inconsistent with the registered value, 409 is returned. |

`set` replaces the managed topology in full, `add` adds to the managed topology, and `del` removes from the managed topology. These events only change
the in-memory instance pool of the Coordinator; they do not start, stop, or destroy P/D processes. After the Coordinator restarts,
the External Deployer must replay the complete `set`.

## End-to-End Verification

The following HTTP example applies to an isolated test environment with inference TLS disabled. When inference TLS is enabled, use an HTTPS address that matches the service certificate, and specify the CA certificate with `--cacert` in the `curl` command.

```bash
# Replace <coordinator_node_ip> with the IP address of the node where the Coordinator resides, which can be found in the "Node IP" field at the end of the deployment log.
# Replace <served_model_name> with the model name exposed by the Coordinator.
# The default inference port of the Coordinator is 1025. If you entered y after the port conflict prompt during deployment, replace 1025 with the Coordinator inference port displayed at the end of the deployment log.
curl -X POST "http://<coordinator_node_ip>:1025/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<served_model_name>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

A successful request returns HTTP 200 and a streaming model response.

## FAQs

| Symptom | Handling |
|------|------|
| `ImportError` (uvicorn / zmq and so on) | Install `requirements.txt` first, then install motor with `--no-deps` |
| curl to 1025 fails from outside or through a Docker mapping | Configure `coordinator_api_host` as `0.0.0.0` |
| The registration script reports not live | Start the Coordinator before registering |
| Inference returns 503 (Service is not available) after registration | Check the engine `IP:PORT`; use `--dry-run` to inspect the payload |
| The log directory is incorrect | Set `MOTOR_LOG_PATH` |

## Appendix A: Offline Installation

```bash
# On the source machine:
#   pip download -r requirements.txt -d /tmp/offline_pkgs \
#       --python-version 3.11 --platform manylinux2014_aarch64 --only-binary=:all:
# On the target machine:
#   pip install /tmp/offline_pkgs/*.whl
#   pip install --no-deps --force-reinstall /path/to/motor-*.whl
```

Packages that contain binary extensions must match the architecture and Python version of the target machine.

## Appendix B: KV Cache Affinity Scheduling (Optional)

Required only when `scheduler_type=kv_cache_affinity`. For the complete field list, see [KV Cache Affinity Scheduling](../features/inference_scheduling/kvcache_affinity.md).

```json
{
  "motor_coordinator_config": {
    "api_config": { "coordinator_api_host": "0.0.0.0" },
    "scheduler_config": { "scheduler_type": "kv_cache_affinity" }
  },
  "kv_conductor_config": {
    "conductor_service": "<KV_CONDUCTOR_IP>",
    "http_server_port": 13333,
    "npu_endpoint": "tcp://*:5557",
    "replay_endpoint": "tcp://*:6667",
    "engine_type": "vllm",
    "model_path": "/mnt/weight/Qwen3-8B",
    "block_size": 128,
    "re_register_interval_sec": 30
  }
}
```

- `npu_endpoint` must be consistent with the P engine's `--kv-events-config`; `block_size` must align with the main attention group's event granularity. For conventional models it equals the engine's `--block-size` (default 128), while DeepSeek V4 / hybrid KV models may differ; see [block_size Reference for Common Models](../features/inference_scheduling/kvcache_affinity.md#model-block-size). Otherwise the hit ratio is always 0.
- By default, KV events are subscribed by the port of `npu_endpoint` plus the DP rank.
- When multiple Prefill instances are deployed on the same machine and the DP rank of each instance starts from 0, you can explicitly specify a different starting port for each instance.
- The parameter order is consistent with the order of the `--prefill` groups, and within a group each DP uses the starting port plus the endpoint id:

  ```bash
  python3 -m motor.coordinator.register add \
      --prefill "10.10.0.11:8000" \
      --prefill "10.10.0.11:9000" \
      --kv-events-port 5557 \
      --kv-events-port 6557 \
      --kv-replay-port 6667 \
      --kv-replay-port 7667
  ```

- `--kv-replay-port` independently specifies the replay starting port of each Prefill instance, with the order consistent with `--prefill`, and within a group it is offset by DP.
- `kv_conductor_config.replay_endpoint` (for example, `tcp://*:6667`) must be configured to provide the address template; replay is not enabled when it is not configured.
- When this parameter is not passed, the global replay base address plus rank is used. The engine side must separately configure the matching actual events/replay listening ports.
- This registration command does not modify the engine listening configuration. To modify the port of an existing instance, use the default `set`; `add` rejects port changes for the same ID.

  ```bash
  source /opt/motor-coord/venv/bin/activate
  python3 -c "from motor.kv_conductor import get_binary_path; p=get_binary_path(); print(p); assert p and p.is_file()"
  export RUST_LOG=info,kv_conductor=debug
  export MOTOR_LOG_PATH=/opt/motor-coord/logs
  nohup python3 -m motor.kv_conductor --host 0.0.0.0 --port 13333 &
  ```

The local kv-conductor does not need to be started separately with `nohup`. Once `conductor_service` is written as `127.0.0.1`, run directly:

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

The script returns while the processes are still running and does not wait for `http://127.0.0.1:13333/health`. If a configuration error causes exit code 2, the script reports that exit code and exits without restarting. If `conductor_service` is empty, kv-conductor is not started. After startup, curl the `/health` endpoint of that address and the `/liveness` endpoint of the Coordinator yourself. Send the same long prefix twice; the `matched` value in the warm request log should be greater than 0.

## Appendix C: Instance Addition, Deletion, and Query

`set` (the default) replaces the entire instance table; `add` / `del` incrementally add or remove instances by the same `IP:PORT`; `list` queries the current registrations. The instance `id` is derived from `role` plus the sorted complete endpoint group, so the input order of endpoints does not affect the registration result, and you do not need to remember numeric IDs for addition or deletion.

If the management plane API key is enabled, all the following `register` commands must append `--mgmt-api-key-file /opt/motor-coord/secrets/mgmt-api-key`; see [Appendix E: Management Plane API Key](#appendix-e-management-plane-api-key).

### Query

```bash
python3 -m motor.coordinator.register list
# Equivalent: curl http://127.0.0.1:1026/instances
```

Returns `count` and `instances[]` (`id` / `role` / `job_name` / `model_name` / `status` / `pool` / `healthy` / `circuit_breaker` / `endpoints`). For the complete field list, see [Instance Query Interface](../api/management_interfaces.md#instance-query-interface).

### Addition

```bash
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001"
python3 -m motor.coordinator.register add --decode  "10.10.0.18:8000,10.10.0.18:8001"
```

For a single DP, simply omit the comma: `--prefill 10.10.0.17:8000`.

### Deletion

```bash
# The same endpoint group as used with add (the order may differ; the actual registered ID is queried before deletion)
python3 -m motor.coordinator.register del --prefill "10.10.0.17:8000,10.10.0.17:8001"

# Or run list first and then delete by id
python3 -m motor.coordinator.register del --id 1234
```

When deleting a SGLang prefill instance by endpoint, you must repeat the `--bootstrap-port` used at registration (the Coordinator includes it in the deletion identity check: if missing, 400 is returned; if inconsistent with the registered value, 409 is returned); the CLI automatically fills in the registered port from `GET /instances`, so you can usually omit this parameter. When deleting by `--id`, it is not needed:

```bash
python3 -m motor.coordinator.register del --engine-type sglang \
    --prefill "10.10.0.17:8000" --bootstrap-port 9100
```

### Other Common Parameters

```bash
# Only print the JSON to be submitted without actually registering
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001" --dry-run

# Specify explicitly when the engine /v1/models is unreachable or returns multiple models
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001" \
    --model-name Qwen3-8B --no-health-check

# Remote Coordinator (default http://127.0.0.1:1026)
python3 -m motor.coordinator.register list --coordinator http://10.10.0.1
python3 -m motor.coordinator.register --help
```

## Appendix D: Listening Address

`coordinator_api_host` applies to the inference port `1025`, the management port `1026`, and the observability port `1027` at the same time.

### Cross-Host Access from Bare Metal / Virtual Machines

`coordinator_api_host` is the local listening address on the machine where the Coordinator resides, not the address of a P/D engine or client. It is recommended to bind it to the Coordinator's service NIC IP:

```json
{
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_host": "10.10.0.20"
    }
  }
}
```

Replace `10.10.0.20` with the actual service NIC IP, and specify the configuration file before starting the Coordinator:

```bash
export USER_CONFIG_PATH=/opt/motor-coord/coordinator.json
```

For remote registration, specify this address through `--coordinator`. The management port uses `1026` by default and does not need to be written into `--coordinator`:

```bash
python3 -m motor.coordinator.register list --coordinator http://10.10.0.20
```

### Docker

Set it to `0.0.0.0` so that the service listens on all NICs of the container; do not query or pin the container IP, because the container IP may change. Clients access the service through the host port mapping address or the service name in the container network.

```json
{
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_host": "0.0.0.0"
    }
  }
}
```

### Kubernetes

The Coordinator code does not actively query the Pod IP; it only reads the `POD_IP` environment variable. The Pod YAML should inject it through the Downward API:

```yaml
env:
  - name: POD_IP
    valueFrom:
      fieldRef:
        fieldPath: status.podIP
```

The Coordinator deployment template in the repository already includes this configuration. After injection, the Coordinator binds to the Pod IP by default, and clients usually access it through the Service DNS. If a custom YAML neither injects `POD_IP` nor configures `coordinator_api_host`, it falls back to `127.0.0.1`, and the Service cannot access it.

## Appendix E: Management Plane API Key

The management plane API key is disabled by default, which does not affect local startup, registration, or inference. When the management port `1026` can be accessed by entities other than the local machine, production environments should enable a dedicated API key.

First generate the key file:

```bash
# Create a key directory accessible only to the current user
install -d -m 700 /opt/motor-coord/secrets

# Generate a high-strength random API key and write it to the file
python3 -c "import secrets; print(secrets.token_urlsafe(32))" \
    > /opt/motor-coord/secrets/mgmt-api-key

# Allow only the owner to read and write the key file
chmod 600 /opt/motor-coord/secrets/mgmt-api-key
```

The user who runs the commands should be the same as the user who runs the Coordinator; otherwise, adjust the file owner to ensure that the service can read it. Then add `mgmt_api_key_config` to `coordinator.json`:

```json
{
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_host": "10.10.0.20"
    },
    "mgmt_api_key_config": {
      "enable_api_key": true,
      "api_key_file": "/opt/motor-coord/secrets/mgmt-api-key"
    }
  }
}
```

Specify the configuration file before starting the Coordinator:

```bash
export USER_CONFIG_PATH=/opt/motor-coord/coordinator.json
```

After it is enabled, all `register` commands must carry the same key file:

```bash
python3 -m motor.coordinator.register list \
    --coordinator http://10.10.0.20 \
    --mgmt-api-key-file /opt/motor-coord/secrets/mgmt-api-key
```

When calling protected management interfaces directly, the request header is `X-Motor-Management-Key`:

```bash
curl http://10.10.0.20:1026/instances \
    -H "X-Motor-Management-Key: $(< /opt/motor-coord/secrets/mgmt-api-key)"
```

The management plane API key protects the instance query, instance refresh, and precision alarm state clearing interfaces; the startup, liveness, and readiness probes are not authenticated. The API key only performs identity verification and does not encrypt traffic. When the management port is accessed across hosts, you should also configure `mgmt_tls_config` or terminate TLS at a trusted proxy, and restrict the access scope through firewalls, container networks, or NetworkPolicy; do not expose `1026` directly to the public network.
