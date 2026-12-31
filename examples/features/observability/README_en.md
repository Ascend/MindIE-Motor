# MindIE Motor Observability Examples

This directory provides examples of MindIE Motor's observability capabilities, which can be enabled independently as needed:

| Capability | Description | Directory |
|------|------|------|
| **One-click observability stack** | Prometheus + Grafana + Tempo + OTel Collector (minimal includes Loki by default; `--full` additionally includes node-exporter), auto-discovering Motor metric endpoints and generating scrape configurations | [`stack/`](stack/README_en.md) |
| **CCAE Reporter** | collects Motor runtime information (alerts, logs, instance information, metrics) and reports it to Huawei CCAE (Cluster Computing Autonomous Engine) | [`ccae_reporter/`](ccae_reporter/) |
| **K8s collection and HPA integration** | Prometheus Operator (ServiceMonitor) / bare Prometheus / External Metrics Adaptor examples | [`k8s/README_en.md`](k8s/README_en.md) |

This document is organized as **preparation -> run -> view results**, and the commands all stay consistent with the deployment tool paths of `examples/deployer/`.

## 1. Preparation

### 1.1 Runtime Environment

| Item | Requirement |
|----|------|
| Observation machine | Linux, able to run `launch.sh` and `curl` |
| Kubernetes | Motor deployed; `kubectl` available and able to access the cluster (no HTTP proxy during the discovery phase) |
| Container runtime | Docker + Docker Compose; without Docker, `./launch.sh --native` uses native binaries (Prometheus / Grafana / Tempo / OTel Collector only, without Loki and the infra exporters). Native mode automatically downloads the Linux amd64 or arm64 package per the host architecture |
| Python | 3.10+ (CCAE Reporter and the deployer tools) |
| Network | the observation machine can reach the Coordinator metric port and the Engine business `/metrics` port (`launch.sh` defaults to `10000`), or use NodePort; the static Prometheus template additionally uses the management metrics port `10001` |

### 1.2 Deploy MindIE Motor (deployer tools)

Deployment and configuration updates are run uniformly in the `examples/deployer/` directory:

```bash
cd examples/deployer

# First deployment (the configuration directory must contain user_config.json and env.json)
python3 deploy.py --config_dir ../../model_configs/vllm

# Update only the ConfigMap (no redeployment) — run after modifying observability-related configuration
python3 deploy.py --config_dir ../../model_configs/vllm --update_config

# Scale the instance count per the configuration
python3 deploy.py --config_dir ../../model_configs/vllm --update_instance_num
```

If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs.

Docker / Slurm environments use `docker_deploy.py` / `slurm_deploy.py` respectively. For the parameter description, see
[`examples/deployer/README.md`](../../deployer/README_en.md).

### 1.3 Turn On the Observability Capabilities That Need Extra Configuration

| Observability capability | Motor configuration change needed | Notes |
|----------|----------------------|------|
| Coordinator basic metrics | No | The Obs port (default `1027`) exposes `/metrics`, with `?type=instance` / `role` / `dp` / `node` for different views; no extra configuration needed, just make sure the port is reachable (`/instance/metrics` is deprecated and returns HTTP 410) |
| Engine / vLLM metrics | No (on by default) | The native engine exposes `/metrics` on the business port |
| Tracing (Tempo traces) | **Yes** | See below |
| Engine profiling (`vllm_profiling_*`) | **Yes** | See below |

**Tracing**: in the `env.json` used for deployment, add for Coordinator / Prefill / Decode
`OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf`, and
`OTEL_EXPORTER_OTLP_TRACES_INSECURE=true`; in `user_config.json`, point
`motor_coordinator_config.tracer_config.endpoint` and the two engines'
`engine_config.otlp-traces-endpoint` to `http://<obs-host>:4318/v1/traces`.
For the complete fragment, see [`stack/config/tracing.example.json`](stack/config/tracing.example.json),
and the deployment instructions in `docs/en/user_guide/features/maintenance_testing_security/tracing.md`.

**Profiling**: on the Engine side, run `pip install ms_service_metric`, set
`PROMETHEUS_MULTIPROC_DIR=/dev/shm/vllm_metrics` before startup, and run `ms-service-metric on` after the Engine is ready.
When not enabled, the `vllm_profiling_*` metrics are not produced and the "engine profiling" dashboard has no data.

### 1.4 CCAE Reporter Configuration (Optional)

Add the CCAE configuration to `user_config.json`. Controller observability provides alerts and the instance inventory;
the following example uses an unencrypted northbound connection; when enabling TLS in production, fill in the actual certificate paths:

```json
{
  "motor_controller_config": {
    "observability_config": {
      "observability_enable": true
    }
  },
  "motor_deploy_config": {
    "tls_config": {
      "north_tls_config": {
        "enable_tls": false,
        "ca_file": "",
        "cert_file": "",
        "key_file": "",
        "passwd_file": "",
        "crl_file": ""
      }
    }
  },
  "north_config": {
    "name": "ccae_reporter",
    "ip": "192.0.2.1",
    "port": 31948
  }
}
```

> `192.0.2.1` is a documentation placeholder IP; replace it with the actual CCAE platform IP. The Reporter validates `north_config.ip` at startup;
> a placeholder that fails IP address validation makes the Reporter process exit.
> The Reporter can wait for `north_config` to appear before connecting; changing the IP / port after the connection is established does not take effect hot,
> and the Reporter process must be restarted. The Reporter is started by the startup script deployed by the deployer, so no manual start is needed.

Environment variables:

| Environment variable | Description |
|----------|------|
| `CCAE_REPORTER_LOG_LEVEL` | The Reporter's own log level. Options: `DEBUG` / `INFO` / `WARN` / `ERROR` / `CRITICAL` / `NULL` (disables file logs). `INFO` when unset or empty; an illegal non-empty value prints a warning and falls back to `INFO`; `WARNING` is treated as `WARN` |
| `MOTOR_LOG_PATH` | The Reporter's own log root directory and the collection root directory, defaulting to `/root/ascend/log` when unset; its own log files go into the `ccae_reporter/` subdirectory |

Log collection monitors only the Controller / Coordinator logs, with file names matching `*-controller-*.log` /
`*-coordinator-*.log` (the `{HOSTNAME}.log` after the default `logging_config.log_collector_enabled` is on).
The `{HOSTNAME}_{pid}.log` after the collector is turned off is not collected.

After changing the configuration, update in the `examples/deployer` directory:

```bash
cd examples/deployer

# Option 1: specify the configuration directory (recommended)
python3 deploy.py --config_dir ../../model_configs/vllm --update_config

# Option 2: specify the configuration files individually
python3 deploy.py --user_config_path ../../model_configs/vllm/user_config.json --env_config_path ../../model_configs/vllm/env.json --update_config
```

If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

CCAE Reporter is packaged separately: run `bash build.sh` in this directory to build the wheel (entry command `ccae_reporter`).

### 1.5 Image Preparation

The minimal mode needs Prometheus / Grafana / Tempo / OTel Collector / Loki; the full mode additionally needs
node-exporter. The image versions are configured centrally in
[`stack/.env.example`](stack/.env.example). For the pull methods, the proxy division (shell proxy for pulling images,
no proxy during the discovery phase), and the recommended flow, see
[`stack/SERVICE_GUIDE.md` §2](stack/SERVICE_GUIDE_en.md#2-prepare-images-online-pull).

## 2. Run

### 2.1 Start the Observability Stack

The unified entry is `launch.sh` (it does target discovery first, then starts the stack):

```bash
cd examples/features/observability/stack

# Recommended for joint debugging: minimal stack
MOTOR_NAMESPACE=<namespace> ./launch.sh --minimal
```

Common variants:

| Command | Scenario |
|------|------|
| `MOTOR_NAMESPACE=<ns> ./launch.sh --full` | Full stack (additionally includes node-exporter on top of minimal) |
| `MOTOR_NAMESPACE=<ns> ./launch.sh --minimal --node-ip <ip>` | Specify the NodePort access IP |
| `MOTOR_NAMESPACE=<ns> ./launch.sh --discover-only` | Discovery only, writes `generated/*`, does not start the stack |
| `MOTOR_NAMESPACE=<ns> ./launch.sh --dry-run` | Discovers and prints the generated Prometheus configuration |
| `MOTOR_NAMESPACE=<ns> ./launch.sh --native` | Native binary runtime without Docker (no Loki or infra exporters; needs direct access to the discovered metric endpoints) |

For the complete parameters and environment variables, see [`stack/SERVICE_GUIDE.md` §3](stack/SERVICE_GUIDE_en.md#3-start-the-service-launchsh-unified-entry).

### 2.2 Default Ports

| Component | Default port | Purpose |
|------|----------|------|
| Grafana | `3000` | Access dashboards in the browser |
| Prometheus | `9090` | Metric queries and targets |
| Tempo | `3200` | Trace query API |
| OTel Collector gRPC | `4317` | OTLP gRPC reporting |
| OTel Collector HTTP | `4318` | OTLP HTTP `/v1/traces` |
| Loki | `3100` | Log data source (included in Docker minimal / full; not in native) |
| Coordinator observability | `1027` | Coordinator typed metrics |
| Engine business `/metrics` | `10000` | The default scrape port of `launch.sh`, changeable with `MOTOR_ENGINE_BUSINESS_PORT` |
| Engine management `/metrics` | `10001` | The port used by the static Prometheus template |

### 2.3 Stop and Reset

```bash
cd examples/features/observability/stack

# Stop the Docker Compose and native runtime, and clean up the host port forwards
./stop.sh

# Also wipe the data volumes / native data (full reset)
./stop.sh --purge
```

## 3. View Results

### 3.1 Health Checks (expected output sample 1)

```bash
curl -s http://localhost:9090/-/healthy
curl -s -u motor:motor http://localhost:3000/api/health
curl -s http://localhost:3200/ready
```

Expected output (`<...>` is a placeholder that varies with the image version):

```text
$ curl -s http://localhost:9090/-/healthy
Prometheus Server is Healthy.

$ curl -s -u motor:motor http://localhost:3000/api/health
{"commit":"<commit>","database":"ok","version":"<grafana-version>"}

$ curl -s http://localhost:3200/ready
ready
```

### 3.2 Scrape Targets and Metrics (expected output sample 2)

```bash
curl -s http://localhost:9090/api/v1/targets \
  | python3 -c "import json,sys; [print(t['labels'].get('job'), t['health']) for t in json.load(sys.stdin)['data']['activeTargets']]"
```

Expected output excerpt (the Coordinator views and the Engine targets should be `up`; disabled full exporters may be `down`):

```text
prometheus up
motor-coordinator up
motor-coordinator-instance up
motor-coordinator-role-prefill up
motor-coordinator-role-decode up
motor-coordinator-dp up
motor-coordinator-node up
motor-engine up
vllm-profiling up
...
```

Once data is confirmed, query metrics:

```bash
curl -sG http://localhost:9090/api/v1/query \
  --data-urlencode 'query=count(up{motor_component=~"coordinator|engine"})'
```

Expected output (`<ts>` is a Unix timestamp and `<up-target-count>` is the current total of UP Coordinator / Engine scrape targets;
the Coordinator has multiple metric views, the Engine count depends on the discovered instances, and neither is a fixed value):

```json
{"status":"success","data":{"resultType":"vector","result":[{"metric":{},"value":[<ts>,"<up-target-count>"]}]}}
```

### 3.3 Grafana Dashboards

- Visit <http://localhost:3000>, default account `motor` / `motor`.
- Dashboard variables vary by dashboard: `cluster` (metrics overview, engine profiling), `source` (KV cache, engine profiling),
  `role` / `pd_role` / `instance_id`, and so on; select them in each dashboard's top variable bar, and do not apply them to all dashboards.
- Built-in dashboards: `motor-all-metrics` (metrics overview), `motor-kv-cache` (KV cache),
  `motor-vllm-profiling` (engine profiling, requires enabling Profiling per §1.3).
- For the page layout, data sources, and how to add metrics, see [`stack/GRAFANA_GUIDE.md`](stack/GRAFANA_GUIDE_en.md).

You can also write PromQL directly in Grafana **Explore** to verify, for example:

```bash
# List the metric names containing the specified keyword
curl -s http://localhost:9090/api/v1/label/__name__/values | tr ',' '\n' | grep -i motor
```

### 3.4 Traces and Logs

- Traces: the Tempo query API `http://localhost:3200`, or select the Tempo data source in Grafana and query by service name;
  the Tracing integration per §1.3 must be completed first.
- Logs: Docker minimal / full both provide the Loki data source (native does not), at `http://localhost:3100`.
  In Grafana, search with labels such as `{service_name=~"mindie-motor-coordinator|vllm-server-.*"}` (the labels come from the upstream
  `OTEL_SERVICE_NAME`; `mindie-motor-coordinator` is recommended for the Coordinator and `vllm-server-p/d` for the engines,
  plus `deployment.environment`); confirm the actual labels first with `curl -s http://localhost:3100/loki/api/v1/labels`.

### 3.5 Discovery Outputs (for troubleshooting)

| File | Content |
|------|------|
| `stack/generated/discovery-summary.txt` | Discovery summary (namespace, Node IP, identified endpoints) |
| `stack/generated/discovered.env` | `OBS_HOST`, `PORT_FORWARD_*`, and so on |
| `stack/generated/prometheus.yml` | The auto-generated scrape configuration |

### 3.6 CCAE Reporting Confirmation

- The Reporter's own logs are at `${MOTOR_LOG_PATH:-/root/ascend/log}/ccae_reporter/`, with the level controlled by `CCAE_REPORTER_LOG_LEVEL`.
- On the CCAE side, you can see the managed Motor instance information, alerts, logs, and metrics; the collection scope is
  `*-controller-*.log` / `*-coordinator-*.log`.

## 4. Common Troubleshooting

| Symptom | Suggested handling |
|------|----------|
| `kubectl is unavailable` / timeout | No HTTP proxy during the discovery phase; confirm `MOTOR_NAMESPACE` is correct |
| `docker pull` / `compose pull` timeout | Enable the proxy before pulling images; pre-pull on the intranet and set `OBS_COMPOSE_PULL=never` |
| Grafana dashboard 500 / 504 | Confirm the in-container `HTTP_PROXY` is empty (`docker exec pymotor-grafana printenv HTTP_PROXY`) |
| Dashboard has no curves / No Data | Rerun `./launch.sh` to trigger discovery; when switching environments, run `./stop.sh` first and do not reuse the old `generated/discovered.env` |
| `motor-coordinator` / `motor-engine` is DOWN | Check the reachability from the observation machine to the Pod network / NodePort, and the `PORT_FORWARD_*` in `generated/discovered.env` |
| No Docker environment | Use `./launch.sh --native` |
| Dashboard has no `vllm_profiling_*` | Enable `ms_service_metric` and run `ms-service-metric on` per §1.3 |

For the complete troubleshooting table, see [`stack/SERVICE_GUIDE.md` §6](stack/SERVICE_GUIDE_en.md#6-faq-summary).

## 5. Directory Structure and Document Navigation

```text
examples/features/observability/
├── README.md            # This file: preparation -> run -> view results
├── build.sh             # Build the ccae_reporter wheel
├── setup.py
├── ccae_reporter/       # CCAE reporting component source
├── k8s/                 # ServiceMonitor / bare Prometheus / HPA integration examples
└── stack/               # One-click observability stack
    ├── README.md        # Stack overview and document navigation
    ├── SERVICE_GUIDE.md # Prerequisites, image preparation, launch.sh, acceptance, stop, FAQ
    ├── GRAFANA_GUIDE.md # Grafana login, data sources, dashboards, adding metrics
    ├── launch.sh / start.sh / stop.sh
    └── docker-compose.yml
```

| Document | Content |
|------|------|
| [`stack/README.md`](stack/README_en.md) | Observability stack overview and quick start |
| [`stack/SERVICE_GUIDE.md`](stack/SERVICE_GUIDE_en.md) | Service start and stop guide (images, proxy, troubleshooting) |
| [`stack/GRAFANA_GUIDE.md`](stack/GRAFANA_GUIDE_en.md) | Grafana usage and dashboard extension |
| [`k8s/README.md`](k8s/README_en.md) | K8s metrics collection and HPA integration |
| [`examples/deployer/README.md`](../../deployer/README_en.md) | Motor deployment tool description |
