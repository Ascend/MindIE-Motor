# Coordinator Standalone Deployment

## Overview

Coordinator standalone deployment means starting the MindIE Motor Coordinator separately on a Linux physical machine or VM, connecting to already running vLLM (or SGLang) Prefill and Decode engines, and supporting multiple P/D instances. The Coordinator uses only the CPU, and does not require Kubernetes, the Controller, or the Node Manager to be deployed.

### Deployment Architecture

The Coordinator, as the request scheduling and inference entry, provides three types of ports externally:

- **Inference port 1025**: receives client inference requests.
- **Management port 1026**: manages P/D instances and queries instance statuses and readiness.
- **Observability port 1027**: provides performance metrics.

The Coordinator forwards requests to the HTTP ports of the downstream Prefill / Decode engines according to the basic load balancing or KV Cache affinity policy. The Prefill and Decode engines are deployed and kept running by the user independently; the Coordinator is responsible only for scheduling and does not start or stop engine processes.

### Related Concepts

- **P/D instance**: one `--prefill` or `--decode` indicates one instance.
- **DP Endpoint**: multiple DP endpoints of the same instance are separated by commas, and each endpoint is an `IP:PORT`.
- **Registration**: registering already running P/D instances into the instance table of the Coordinator. After the Coordinator restarts, the registration must be replayed.

### Deployment Process Overview

The following steps are all performed on the machine where the Coordinator is located. By default, the local listening address, basic load balancing, and manual registration are used:

1. **Installation**: install the dependencies and MindIE Motor, and compile the shared-memory library required by the Coordinator. See [Source Code Installation (Recommended)](#source-code-installation-recommended).
2. **Configuration** (optional): no configuration file is needed by default; configure as needed for cross-host access, Docker/K8s deployment, or KV Cache affinity. See [Configuration](#configuration).
3. **Start the Coordinator**: start the Coordinator in the background. See [Starting with Default Configuration (Recommended)](#starting-with-default-configuration-recommended).
4. **Register P/D instances**: register actual engine addresses with the Coordinator. See [Manual Registration (Recommended)](#manual-registration-recommended).
5. **Verify the deployment**: send an inference request to confirm end-to-end availability. See [End-to-End Inference Verification (Recommended)](#end-to-end-inference-verification-recommended).

## Environment Requirements

### Hardware Requirements

- Linux physical machine or VM (aarch64 / x86_64), with glibc consistent with the running environment.
- The Coordinator uses only the CPU and does not need NPUs.

### Software Requirements

| Category | Requirement |
|------|------|
| Operating system | Linux (aarch64 / x86_64), with glibc consistent with the running environment. |
| Python | 3.11 or later. |
| Virtual environment | A writable virtual environment directory prepared (the example uses `/opt/motor-coord/venv`). |
| Source code installation | A usable Rust toolchain (`cargo --version` passes the check). |
| Wheel packaging | `curl` and a C compiler (`build-essential` / `gcc`); when Cargo is not installed, `build.sh` installs it through rustup. |
| Compiling kv-conductor (optional) | libzmq (as well as `g++` and `pkg-config`), required only by KV Cache affinity. |

### Network and Port Requirements

- The local ports `1025` (inference), `1026` (management), and `1027` (observability) are idle.
- The HTTP ports of each P/D engine are accessible (commonly `8000` / `10000`).

### Pre-installation Check

```bash
# Check the Python version (3.11 or later required)
python3 --version

# Check the Rust toolchain for source code installation
cargo --version

# Confirm that ports 1025 / 1026 / 1027 are idle
ss -lntp 2>/dev/null | grep -E ':(1025|1026|1027)\b' || echo "ports free"
```

## Installation

The following source code installation method requires a usable Rust toolchain (check it with `cargo --version`). Install the dependencies and MindIE Motor, and compile the shared-memory library required by the Coordinator. If you already have a wheel package, need to package it yourself, or need to install offline, see [Installing Using the Wheel](#installing-using-the-wheel) and [Offline Installation](#offline-installation).

### Source Code Installation (Recommended)

```bash
git clone https://gitcode.com/Ascend/MindIE-Motor.git
cd MindIE-Motor
git checkout master

python3 -m venv /opt/motor-coord/venv
source /opt/motor-coord/venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
bash scripts/generate_proto.sh
pip install --no-deps -e .
cargo build --release --manifest-path motor/coordinator/workload_shm_rs/Cargo.toml
```

The editable installation of the main process loads the shared-memory library from `target/release/`. After the Rust source code is modified, it must be compiled again.

### Installing Using the Wheel

After creating the virtual environment and installing `requirements.txt` in the main process, select one of the following methods to replace the steps of generating the protocol files, editable installation, and manual compilation.

- **Method 1: Packaging the whl yourself**

  Prepare `curl` and a C compiler. When Cargo is not installed, `build.sh` installs it through rustup. When Cargo and libzmq are detected, the script also builds kv-conductor.

  ```bash
  bash build.sh
  pip install --no-deps --force-reinstall dist/motor-*.whl
  ```

  To explicitly skip kv-conductor, replace `bash build.sh` with `SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh`.

  >[!NOTE] Note
  >- When `lib/*.so` / `bin/kv-conductor` already exist, `bash build.sh` skips cargo by default; after modifying `.rs`, use `SKIP_WORKLOAD_SHM_BUILD=0` / `SKIP_KV_CONDUCTOR_BUILD=0`.
  >- When rustup cannot be installed, use `WORKLOAD_SHM_PREBUILT=/path/to/libmindie_workload_shm.so`.
  >- The built wheel package must contain `libmindie_workload_shm.so`. When the library is missing, `build.sh` refuses to emit the package and prints `refusing to emit`; when the conductor binary is missing but cargo + libzmq is available, the package also contains `kv-conductor` (`unzip -l dist/motor-*.whl | grep -E 'kv-conductor|libmindie_workload_shm.so'`).

- **Method 2: Using an existing whl package**

  ```bash
  pip install --no-deps --force-reinstall /path/to/motor-*.whl
  ```

  When using an existing wheel, record the script path in the repository root directory, and then switch to outside the repository to start, to prevent Python from preferentially loading the uncompiled source code. Confirm that the `motor` path points to `site-packages` of the virtual environment.

  ```bash
  repo_dir="$(pwd)"
  cd /opt/motor-coord
  python3 -c 'import motor; print(motor.__file__)'
  "$repo_dir/examples/deployer/coordinator-only.sh" --no-register
  ```

  In the current directory, check `/liveness` according to [Starting with Default Configuration](#starting-with-default-configuration-recommended). After HTTP 200 is returned, continue to run the registration commands of [Registering P/D Instances](#registering-pd-instances).

### Offline Installation

```bash
# On a machine with source access:
#   pip download -r requirements.txt -d /tmp/offline_pkgs \
#       --python-version 3.11 --platform manylinux2014_aarch64 --only-binary=:all:
# On the target machine:
#   pip install /tmp/offline_pkgs/*.whl
#   pip install --no-deps --force-reinstall /path/to/motor-*.whl
```

Packages containing binary extensions must match the target machine architecture and Python version.

### Compiling kv-conductor (Optional)

The local kv-conductor is required only when KV Cache affinity scheduling is used (see [KV Cache Affinity Scheduling](#kv-cache-affinity-scheduling-optional)). Install libzmq first, and then run the following command:

```bash
cargo build --release --manifest-path motor/kv_conductor/Cargo.toml
```

## Configuration

No configuration file needs to be created when the default configuration is used on the local machine. For cross-host access, Docker / Kubernetes deployment, custom scheduling, or enabling the management-plane API Key, configure according to the corresponding sections in this chapter.

### Configuration File Description

The Coordinator listens on `127.0.0.1` by default and uses basic load balancing. To customize, write the configuration into `coordinator.json`, and specify it before startup through the `USER_CONFIG_PATH` environment variable or the `--config` parameter of the script. For details, see [Starting the Coordinator](#starting-the-coordinator).

### Listening Address Configuration

`coordinator_api_host` applies to the inference port `1025`, management port `1026`, and observability port `1027` at the same time.

#### Cross-Host Access on a Bare Metal or VM

`coordinator_api_host` is the local listening address of the machine where the Coordinator is located, not the P/D engine or client address. You are advised to bind the service NIC IP of the Coordinator:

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

During remote registration, specify this address through `--coordinator`. The management port uses `1026` by default and does not need to be written into `--coordinator`:

```bash
python3 -m motor.coordinator.register list --coordinator http://10.10.0.20
```

#### Docker

Configure it as `0.0.0.0` so that the service listens on all NICs of the container; do not query or pin the container IP, which may change. Clients access through the host port mapping address or the service name in the container network.

```json
{
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_host": "0.0.0.0"
    }
  }
}
```

#### Kubernetes

The Coordinator code does not actively query the Pod IP; it only reads the `POD_IP` environment variable. The Pod YAML should inject it through the Downward API:

```yaml
env:
  - name: POD_IP
    valueFrom:
      fieldRef:
        fieldPath: status.podIP
```

The Coordinator deployment template in the repository already contains this configuration. After the injection, the Coordinator binds the Pod IP by default, and clients usually access it through Service DNS. A custom YAML that does not inject `POD_IP` or configure `coordinator_api_host` falls back to `127.0.0.1`, which the Service cannot access.

### Configuration Templates and Environment Variable Substitution

The repository provides the template `examples/deployer/coordinator-only.json.template` containing `${VAR}` placeholders and the corresponding variable example `examples/deployer/coordinator-only.env.example`. **No substitution is performed by default**; you need to explicitly pass in `--substitute-env` for the script to render with the following 5 environment variables before loading the configuration:

`MODEL_NAME`, `MODEL_PATH`, `INFER_PORT`, `NPU_ENDPOINT`, `BLOCK_SIZE`

Method 1: directly use Linux global environment variables (`--env-file` not required):

```bash
export MODEL_NAME=your-model
export MODEL_PATH=/mnt/weight/models/your-model
export INFER_PORT=1025
export NPU_ENDPOINT=tcp://*:5557
export BLOCK_SIZE=32

cp examples/deployer/coordinator-only.json.template /opt/motor-coord/coordinator.json
./examples/deployer/coordinator-only.sh \
    --config /opt/motor-coord/coordinator.json \
    --substitute-env
```

Method 2: use `--env-file` for centralized management (the variables are imported into the current process before rendering):

```bash
cp examples/deployer/coordinator-only.env.example /opt/motor-coord/coordinator.env
# Edit coordinator.env
cp examples/deployer/coordinator-only.json.template /opt/motor-coord/coordinator.json
./examples/deployer/coordinator-only.sh \
    --config /opt/motor-coord/coordinator.json \
    --env-file /opt/motor-coord/coordinator.env \
    --substitute-env
```

- When `--substitute-env` is enabled, an error is reported listing the missing items if any of the preceding 5 variables is missing.
- When `--substitute-env` is not enabled, the configuration file is used as is; if it still contains `${...}`, the script prints a warning.
- Whole-value numeric placeholders (such as `"block_size": "${BLOCK_SIZE}"`) are rendered as JSON numbers, and other placeholders are rendered as strings.
- Undefined or empty variables cause an error exit directly, and empty values are not written into the configuration.
- The template binds the engine `block-size` and `kv_conductor_config.block_size` to `${BLOCK_SIZE}`, and the `kv-events-config.endpoint` of Prefill to `${NPU_ENDPOINT}`, to prevent the affinity hit rate from being 0 due to manual misconfiguration.
- The rendering result is written to `$MOTOR_LOG_PATH/coordinator.rendered.json` (permission 0600) and does not overwrite the original template.
- Variables in `--env-file` override same-named environment variables of the calling process.
- When `${...}` is not used and `--env-file` is not passed in, the behavior is consistent with the original deployment.

> `BLOCK_SIZE` must be consistent with the KV event block size of the main attention of the Prefill engine, and `NPU_ENDPOINT` must be consistent with the listening address of the engine `--kv-events-config`. Otherwise, the affinity hit rate is always 0.

### Management-Plane API Key (Optional)

By default, the management-plane API Key is not enabled, which does not affect local startup, registration, or inference. When management port `1026` can be accessed by parties other than the local machine, an independent API Key should be enabled in the production environment.

Generate the key file first:

```bash
# Create a key directory accessible only by the current user
install -d -m 700 /opt/motor-coord/secrets

# Generate a high-strength random API Key and write it to a file
python3 -c "import secrets; print(secrets.token_urlsafe(32))" \
    > /opt/motor-coord/secrets/mgmt-api-key

# The key file allows only the owner to read and write
chmod 600 /opt/motor-coord/secrets/mgmt-api-key
```

The user who executes the command should be the same as the Coordinator running user; otherwise, adjust the file owner to ensure that the service can read it. Then add `mgmt_api_key_config` to `coordinator.json`:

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

When calling the protected management interfaces directly, the request header is `X-Motor-Management-Key`:

```bash
curl http://10.10.0.20:1026/instances \
    -H "X-Motor-Management-Key: $(< /opt/motor-coord/secrets/mgmt-api-key)"
```

The management-plane API Key protects instance querying, instance refresh, and precision alarm status clearing interfaces. Startup, liveness, and readiness probes do not need to provide the management-plane API Key. The performance collection interfaces of the observability service (`/profiling/start` and `/profiling/stop`) also verify the key when management-plane API Key authentication is enabled. The API Key performs identity verification only and does not encrypt traffic. When the management port is accessed cross-host, you should also configure `mgmt_tls_config` or have TLS terminated by a trusted proxy, and restrict the access scope through a firewall, container network, or NetworkPolicy; do not expose `1026` directly to the public network.

## Starting the Coordinator

### Starting with Default Configuration (Recommended)

No configuration file needs to be created when the default configuration is used on the local machine. Run the following command in the repository root directory. The script starts the Coordinator in the background and writes logs to `/tmp/motor-coord/`.

```bash
./examples/deployer/coordinator-only.sh --no-register
curl -fsS http://127.0.0.1:1026/liveness
```

The service may still be initializing when the script returns. Wait until `/liveness` returns HTTP 200 before registering. At that time, `/readiness` not being ready is normal.

For cross-host access, set the listening address according to [Listening Address Configuration](#listening-address-configuration) first. When the production environment opens management port 1026 beyond the local machine, an independent API Key must be enabled according to [Management-Plane API Key](#management-plane-api-key-optional). For custom configuration, automatic registration, and the Python entry, see [Starting with a Configuration File](#starting-with-a-configuration-file), [Starting Through the Python Entry](#starting-through-the-python-entry), and [Automatically Registering P/D Instances](#automatically-registering-pd-instances).

### Starting with a Configuration File

Specify the prepared configuration file to start (instead of the default configuration startup command):

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json --no-register
```

The script reads the same configuration using `CoordinatorConfig.from_json` (the `${VAR}` environment variables are rendered only when `--substitute-env` is explicitly passed in), and no additional switch is added for Render / kv-conductor. When `render_config.enable` is the Boolean value true, Render is started. When it is enabled, you must explicitly provide `model` and `served_model_name` accessible in the current environment in `render_config.launch_args`. For a configuration example, see [Render Tokenization Deployment](../../../zh/user_guide/features/inference_scheduling/render.md). When Render or kv-conductor ends with exit code 2 due to a configuration error, the script no longer restarts and exits with that exit code. If `kv_conductor_config.http_server_port` is `tcp://address:port`, only the port in it is taken; when the value is 0, kv-conductor is not started and the script continues to start the other processes. When Render is enabled, `render_config.endpoint` must be an object, with `endpoint.host` being `127.0.0.1`, `localhost`, or `::1`; the process listens on that address, and `localhost` is treated as `127.0.0.1`. `endpoint.port` defaults to 8100, and an explicitly given value must be an integer from 1 to 65535. When the Ascend `set_env.sh` execution fails, the script continues to start. When the management port or KV port is null, it is treated as not configured and is not written as the string `None`. When `kv_conductor_config.conductor_service` is non-empty after configuration redirection, and the address after the port suffix is removed is the local loopback address, kv-conductor is started; an empty string means disabled. The address and port used for probing are the address and port actually bound by the process, and no separate environment variable is read. When the script fails halfway, it stops the processes already started this time. Logs are in `/tmp/motor-coord/` by default (directory permission 700), and the directory can be changed with `MOTOR_LOG_PATH`. `-h` prints only the help and does not create the log directory.

### Starting Through the Python Entry

The standalone package uses `python3 -m coord`; after Motor is additionally installed, `python3 -m motor.coord` can also be used. Both register instances through `--prefill` and `--decode`. When `--config` is omitted, basic load balancing is used.

When text tokenization and Prefill KV affinity are required, view the path of the JSON bundled with the package from `python3 -m coord --help`, and copy it to `./coordinator.json`. The template has enabled Rust Render, the local Conductor, and affinity scheduling. Set `launch_args.model` and `kv_conductor_config.model_path` to the model directory in the container, and `served_model_name` to the service name provided externally by the engine. Confirm that Prefill has enabled prefix caching and KV event publishing, and that `block_size` and `npu_endpoint` are consistent with the engine.

```bash
python3 -m coord --config ./coordinator.json --host 10.0.0.5 \
  --prefill '10.0.0.1:7100,7101' --decode 10.0.0.2:7200
```

### Automatically Registering P/D Instances

The startup script supports automatically registering P/D instances when starting the Coordinator. Pass in `--prefill` / `--decode` (repeatable), or use `PREFILL_ENDPOINTS` / `DECODE_ENDPOINTS`. Each node separated by `;` is an instance, in the node format `IP:PORTS`:

- `PORTS` can be a single port, a comma list, or a closed interval.
- When ports are consecutive, expand them in order with `-` (`7100-7103`); when they are not consecutive, list them with `,` (`7100,7101,7102,7103`); they can also be mixed (`7100-7102,7200`).
- Multiple IPs are separated by `;`.

```bash
./examples/deployer/coordinator-only.sh \
    --config /opt/motor-coord/coordinator.json \
    --env-file /opt/motor-coord/coordinator.env \
    --substitute-env \
    --prefill "10.0.0.1:7100-7103;10.0.0.2:7100,7101,7102,7103" \
    --decode  "10.0.0.3:7100-7107"
```

The preceding example registers each IP as an instance, with each port within a node as one DP Endpoint of that instance. When using `PREFILL_ENDPOINTS`, the entire value must be quoted.

- When the registration command parameter parsing fails (exit code 2), it stops immediately. Other failures are retried at `REGISTER_RETRY_INTERVAL` (10s by default) for at most `REGISTER_MAX_RETRIES` (36000 by default), and stop once successful.
- The timeout of each probe of the Coordinator liveness is controlled by `REGISTER_LIVENESS_TIMEOUT` (5s by default).
- When all retries fail, the script exits with a non-zero code and stops the processes already started this time.
- `--no-register` disables automatic registration and falls back to the manual registration process.
- When the management-plane API Key is configured, pass in the key file with `MGMT_API_KEY_FILE`, and `MODEL_NAME` can explicitly specify the model name for registration.
- Registration logs are written to `$MOTOR_LOG_PATH/register.log`.

After automatic registration succeeds, skip the `register set` command of [Manual Registration](#manual-registration-recommended), and check the instance list and readiness status.

## Registering P/D Instances

### Manual Registration (Recommended)

Replace the example addresses with the HTTP addresses of the actual engines. For the first registration, use `set`, which replaces the entire instance table. Each `--prefill` or `--decode` indicates one instance, and multiple DP endpoints of the same instance are separated by commas.

```bash
python3 -m motor.coordinator.register set \
    --prefill "10.10.0.11:8000" \
    --decode "10.10.0.12:8000"
curl -fsS http://127.0.0.1:1026/instances
curl -fsS http://127.0.0.1:1026/readiness
```

Confirm that the list contains usable Prefill and Decode instances and that `/readiness` returns HTTP 200. For adding, deleting, and querying commands, see [Instance Adding, Deleting, and Querying](#instance-adding-deleting-and-querying). When both ends enable `use_layerwise`, use SGLang, or register through `/instances/refresh`, use the corresponding commands in [CDP Registration](#cdp-registration), [SGLang Registration](#sglang-registration), or [Registering Through the Management Interface](#registering-through-the-management-interface).

### CDP Registration

For vLLM engines started with `MooncakeConnectorV2`, when `use_layerwise` on both the P and D ends is `true`, use CDP registration so that Decode calls back the worker of the Coordinator to trigger Prefill. In cross-machine scenarios, Decode must be able to access the callback address and port of the worker.

```bash
python3 -m motor.coordinator.register set \
    --prefill 10.10.0.11:8000 --decode 10.10.0.12:8000 \
    --dispatch-capability concurrent_engine_sync
```

- `register set/add` and the Shell automatic registration in [Automatically Registering P/D Instances](#automatically-registering-pd-instances) use the same `--dispatch-capability` parameter, which takes effect for all P/D instances this time.
- When submitting an external topology with curl, fill in `"dispatch_capabilities": "concurrent_engine_sync"` at the top level of the request body.
- For a CPCD deployment where `use_layerwise` on both ends is `false`, the original command can still be used, or `prefill_handoff_decode` can be explicitly specified.
- This parameter only declares the scheduling mode of the started engines. It can be omitted when registering as default CPCD for the first time.
- When running `register set` again on the same vLLM instance, omitting the parameter reuses the registered capability returned by `GET /instances`. Therefore, explicitly specify the parameter when switching modes.
- If an earlier Coordinator version does not return this field, explicitly specify the original mode when updating an instance with a declared capability. Repeated `add` of the same instance keeps the original capability.

### SGLang Registration

SGLang engine registration requires `--engine-type sglang`, and for **each** `--prefill` group, specifies the engine `--disaggregation-bootstrap-port` (the PD bootstrap rendezvous port):

```bash
python3 -m motor.coordinator.register \
    --engine-type sglang \
    --prefill "10.10.0.11:8000" --bootstrap-port 9100 \
    --prefill "10.10.0.13:8000" --bootstrap-port 9200 \
    --decode  "10.10.0.12:8000"
```

A native SGLang engine process exposes only one service HTTP port (`--port`). Therefore, two independent Prefill instances on the same IP are **two `--prefill` groups** and must use different bootstrap ports — each engine process binds that listening port itself, and sharing causes an engine startup port conflict.

**Multi-DP restriction (current version)**: when SGLang `--dp-size > 1`, multiple DPs share one service HTTP port.

Standalone deployment currently does not register instance-level `dp_size`, and the KV event subscription of the Conductor covers only rank 0; therefore, multi-DP supports basic PD forwarding only, without KV affinity. Do not fill in multiple HTTP ports for multiple DPs of the same process (the engine does not listen on them). Multiple endpoints in the same group (comma-separated) are used only when the engine indeed exposes an independent HTTP port for each DP. When multi-DP KV affinity is required, use an independent process/port for each DP, or wait for a later version.

### Registering Through the Management Interface

- The External Deployer can also directly send concise events to `POST /instances/refresh`.
- Coordinator standalone currently supports only a single model. For `set` and `add`, the Coordinator concurrently probes `/v1/models` of all DP endpoints, and removes instances with unreachable DPs. When `model_name` is omitted, each DP of the remaining instances must return the same unique model ID. If no instances remain or model validation fails, the request returns HTTP 400. For `del`, the unique model ID returned by the first reachable endpoint is used when `model_name` is omitted.
- `dispatch_capabilities` and `engine_type` can also be omitted to use the default values. Therefore, each element in `instances[]` needs only `id`, `role`, and `endpoints[]`.

**`set` (SGLang) — the engine is changed to `sglang`, and prefill endpoints carry `bootstrap_port`**:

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

#### Request Templates

**`set` — fully replaces the managed topology** (must be replayed after first deployment or Coordinator restart):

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

**`add` — incrementally joins the management scope**:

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

**`del` — incrementally removes from the management scope** (`id` must be the same as the registered instance):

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
# After saving the preceding set template as topology_set.json, run the following
curl -X POST http://127.0.0.1:1026/instances/refresh \
     -H 'Content-Type: application/json' \
     -d @topology_set.json
```

#### Field Description

| Field | Level | Required | Description |
|------|------|------|------|
| event | Top | Yes | Event type: `set` fully replaces; `add` incrementally joins; `del` incrementally deletes. |
| model_name | Top | No (must be explicitly specified when it cannot be automatically determined) | The automatic discovery and validation rules vary with the `set`, `add`, and `del` events; see above. If the Coordinator has configured `motor_coordinator_config.aigw.id`, it must be consistent with it (case-insensitive). |
| dispatch_capabilities | Top | No | Only `prefill_handoff_decode` (default, handoff) and `concurrent_engine_sync` (trigger/sync) are allowed; other values such as `decode_colocation` are rejected. When `engine_type=sglang`, it is internally unified as `concurrent_engine_sync`, and explicitly passing in other values is rejected. |
| engine_type | Top | No | Default `vllm`; `vllm` and `sglang` are supported, and all instances must use the same engine. For `sglang`, each Endpoint of a prefill instance must carry `bootstrap_port`. |
| instances | Top | Yes | List of instances involved in this batch; for `set`, the complete topology, and for `add`/`del`, the incremental subset. |
| instances[].id | Instance | Yes | Globally unique instance ID, an integer ≥ 1; cannot be duplicated within the same request. |
| instances[].role | Instance | Yes | Instance role: `prefill` or `decode`. |
| instances[].endpoints | Instance | Yes | Reachable engine HTTP endpoints of the instance, at least 1; the current standalone deployment registers one HTTP endpoint per native instance, and KV affinity for multi-DP is not supported yet. |
| endpoints[].id | Endpoint | Yes | DP index within the instance, an integer ≥ 0; cannot be duplicated within the same instance. |
| endpoints[].address | Endpoint | Yes | Engine `host:port`; IPv6 uses `[addr]:port` (for example, `"[2001:db8::1]:8200"`). |
| endpoints[].bootstrap_port | Endpoint | No | SGLang PD bootstrap rendezvous port (engine `disaggregation-bootstrap-port`), 1-65535; required for each Endpoint of prefill instances when `engine_type=sglang`; decode instances must not carry it during `set/add` (carrying it is rejected), while `del` allows carrying it for identity matching; non-SGLang engines must not carry it during `set/add` (`del` also allows carrying it for identity matching). When deleting by endpoint, this port participates in identity matching: 400 is returned if it is missing, and 409 is returned if it is inconsistent with the registered value. |

`set` fully replaces the managed topology, `add` incrementally joins the management scope, and `del` incrementally removes from the management scope. These events change only the in-memory instance pool of the Coordinator, and do not start, stop, or destroy P/D processes. After the Coordinator restarts, the External Deployer must replay the complete `set`.

### Instance Adding, Deleting, and Querying

`set` (default) replaces the entire instance table; `add` / `del` are incremental based on the same `IP:PORT`; `list` queries the current registrations. The instance `id` is derived from `role` + the sorted complete endpoint group; the endpoint input order does not affect the registration result, and no numeric id needs to be remembered for adding and deleting.

If the management-plane API Key is enabled, all the following `register` commands need to append `--mgmt-api-key-file /opt/motor-coord/secrets/mgmt-api-key`; see [Management-Plane API Key](#management-plane-api-key-optional).

#### Querying

```bash
python3 -m motor.coordinator.register list
# Equivalent: curl http://127.0.0.1:1026/instances
```

It returns `count` and `instances[]` (`id` / `role` / `job_name` / `model_name` / `status` / `pool` / `healthy` / `circuit_breaker` / `endpoints`). For the complete fields, see [Instance Query Interface](../../../zh/user_guide/api/management_interfaces.md#实例查询接口).

#### Adding

```bash
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001"
python3 -m motor.coordinator.register add --decode  "10.10.0.18:8000,10.10.0.18:8001"
```

For a single DP, just omit the comma: `--prefill 10.10.0.17:8000`.

#### Deleting

```bash
# The same endpoint group as during add (the order can differ; the actual registration ID is queried before deletion)
python3 -m motor.coordinator.register del --prefill "10.10.0.17:8000,10.10.0.17:8001"

# Or run list first and then delete by id
python3 -m motor.coordinator.register del --id 1234
```

When deleting SGLang prefill instances by endpoint, the `--bootstrap-port` used during registration must be repeated (the Coordinator includes it in the
deletion identity verification: 400 is returned if it is missing, and 409 is returned if it is inconsistent with the registered value); the CLI automatically fills in the
registered port from `GET /instances`, so this parameter can usually be omitted. Deleting by `--id` does not require it:

```bash
python3 -m motor.coordinator.register del --engine-type sglang \
    --prefill "10.10.0.17:8000" --bootstrap-port 9100
```

#### Other Common Parameters

```bash
# Print only the JSON to be submitted, without actually registering
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001" --dry-run

# Explicitly specify when the engine /v1/models is unreachable or has multiple models
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001" \
    --model-name Qwen3-8B --no-health-check

# Remote Coordinator (default http://127.0.0.1:1026)
python3 -m motor.coordinator.register list --coordinator http://10.10.0.1
python3 -m motor.coordinator.register --help
```

## Verifying the Deployment

### End-to-End Inference Verification (Recommended)

```bash
curl http://127.0.0.1:1025/v1/completions \
     -H 'Content-Type: application/json' \
     -d '{"model":"Qwen3-8B","prompt":"Hello, how are you?","max_tokens":16}'
```

HTTP 200 is expected. For `model`, enter the actual external model name of the engine.

## KV Cache Affinity Scheduling (Optional)

This chapter is required only when KV Cache affinity scheduling is enabled (`scheduler_type=kv_cache_affinity`); other deployments can skip it. For the complete fields, see [KV Cache Affinity Scheduling](../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md).

### Configuration Description

Add `kv_conductor_config` to `coordinator.json`:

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

- `npu_endpoint` must be consistent with the P engine `--kv-events-config`; `block_size` must be aligned with the event granularity of the main attention group, which equals the engine `--block-size` for conventional models (default 128), and may differ for DeepSeek V4 / hybrid KV models, see [block_size reference for common models](../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md#model-block-size). Otherwise, the hit rate is always 0.
- By default, KV events are subscribed on the port of `npu_endpoint` plus the DP rank.
- When multiple instances are deployed on the same machine and the DP rank of each instance starts from 0, you can explicitly specify a different starting port for each instance; see [Specifying KV Events and Replay Ports During Registration](#specifying-kv-events-and-replay-ports-during-registration).

### Specifying KV Events and Replay Ports During Registration

`--kv-events-port` can be passed for Prefill groups only, in the `--prefill` group order, or for all P/D groups, in the `--prefill` + `--decode` order; each DP within a group uses the starting port plus the Endpoint id:

```bash
python3 -m motor.coordinator.register add \
    --prefill "10.10.0.11:8000" \
    --prefill "10.10.0.11:9000" \
    --kv-events-port 5557 \
    --kv-events-port 6557 \
    --kv-replay-port 6667 \
    --kv-replay-port 7667
```

- `--kv-replay-port` independently specifies the replay starting port of each instance group, and likewise supports being passed for `--prefill` groups only or overriding all `--prefill` + `--decode` groups, with DP offsets within the group.
- `kv_conductor_config.replay_endpoint` (for example, `tcp://*:6667`) needs to be configured to provide the address template; when not configured, replay is not enabled.
- When this parameter is not passed in, the global replay base address plus rank is used. The engine side must be configured with the matching actual events/replay listening ports respectively.
- This registration command does not modify the engine listening configuration. To change the port of an existing instance, use the default `set`; `add` rejects a port change of the same ID.

### Starting kv-conductor

When starting kv-conductor separately:

```bash
source /opt/motor-coord/venv/bin/activate
python3 -c "from motor.kv_conductor import get_binary_path; p=get_binary_path(); print(p); assert p and p.is_file()"
export RUST_LOG=info,kv_conductor=debug
export MOTOR_LOG_PATH=/opt/motor-coord/logs
nohup python3 -m motor.kv_conductor --host 0.0.0.0 --port 13333 &
```

The local kv-conductor does not need to run `nohup` separately. After `conductor_service` is set to `127.0.0.1`, run directly:

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

The script returns while the process is still running, without waiting for `http://127.0.0.1:13333/health`. When a configuration error causes exit code 2, the script reports that exit code and exits, without restarting. If `conductor_service` is empty, it is not started.

### Verifying Affinity Hits

After startup, curl the `/health` of kv-conductor and the `/liveness` of the Coordinator on your own. Send two requests with the same long prefix; the `matched` value in the hot request log should be greater than 0.

## FAQ

| Symptom | Handling |
|------|------|
| `ImportError` (such as uvicorn / zmq) | Install `requirements.txt` first, and then install motor with `--no-deps` |
| External / Docker mapping cannot curl port 1025 | Configure `coordinator_api_host` as `0.0.0.0` |
| The registration script reports not live | Start the Coordinator first and then register |
| Inference returns 503 after registration (Service is not available) | Check the engine `IP:PORT`; use `--dry-run` to view the payload |
| Incorrect log directory | Set `MOTOR_LOG_PATH` |
