# Coordinator 独立部署

## 概述

Coordinator 独立部署指在 Linux 物理机或虚拟机上单独启动 MindIE Motor Coordinator，接入已运行的 vLLM（或 SGLang）Prefill 和 Decode 引擎，支持多 P/D 实例。Coordinator 只使用 CPU，无需部署 Kubernetes、Controller 或 Node Manager。

### 部署架构

Coordinator 作为请求调度与推理入口，对外提供三类端口：

- **推理端口 1025**：接收客户端推理请求。
- **管理端口 1026**：纳管 P/D 实例、查询实例状态和就绪状态。
- **观测端口 1027**：提供性能指标。

Coordinator 按基础负载均衡或 KV Cache 亲和策略，将请求转发到下游 Prefill / Decode 引擎的 HTTP 端口。Prefill、Decode 引擎由用户独立部署并保持运行，Coordinator 只负责调度，不启停引擎进程。

### 相关概念

- **P/D 实例**：一个 `--prefill` 或 `--decode` 表示一个实例。
- **DP Endpoint**：同一实例的多个 DP 端点用逗号分隔，每个端点为一个 `IP:PORT`。
- **注册**：将已运行的 P/D 实例登记到 Coordinator 的实例表，Coordinator 重启后需重放注册。

### 部署流程概览

以下步骤均在 Coordinator 所在机器上执行，默认使用本机监听地址、基础负载均衡和手动注册：

1. **安装**：安装依赖与 MindIE Motor，并编译 Coordinator 所需的共享内存库，见[源码安装（推荐）](#源码安装推荐)。
2. **配置**（可选）：默认无需配置文件；跨主机访问、Docker/K8s 部署或使用 KV Cache 亲和时按需配置，见[配置](#配置)。
3. **启动 Coordinator**：在后台拉起 Coordinator，见[默认配置启动（推荐）](#默认配置启动推荐)。
4. **注册 P/D 实例**：将实际引擎地址登记到 Coordinator，见[手工注册（推荐）](#手工注册推荐)。
5. **验证部署**：发起推理请求确认端到端可用，见[端到端推理验证（推荐）](#端到端推理验证推荐)。

## 环境要求

### 硬件要求

- Linux 物理机或虚拟机（aarch64 / x86_64），glibc 与运行环境一致。
- Coordinator 只使用 CPU，无需 NPU。

### 软件要求

| 类别 | 要求 |
|------|------|
| 操作系统 | Linux（aarch64 / x86_64），glibc 与运行环境一致。 |
| Python | 3.11 或更高版本。 |
| 虚拟环境 | 准备可写的虚拟环境目录（示例使用 `/opt/motor-coord/venv`）。 |
| 源码安装 | 具备可用的 Rust 工具链（`cargo --version` 检查成功）。 |
| wheel 打包 | `curl`、C 编译器（`build-essential` / `gcc`）；未安装 Cargo 时 `build.sh` 通过 rustup 安装。 |
| 编译 kv-conductor（可选） | libzmq（以及 `g++`、`pkg-config`），仅 KV Cache 亲和需要。 |

### 网络与端口要求

- 本机 `1025`（推理）、`1026`（管理）、`1027`（观测）端口空闲。
- 能访问各 P/D 引擎的 HTTP 端口（常见 `8000` / `10000`）。

### 安装前检查

```bash
# 检查 Python 版本（需 3.11 或更高）
python3 --version

# 源码安装需检查 Rust 工具链
cargo --version

# 确认 1025 / 1026 / 1027 端口空闲
ss -lntp 2>/dev/null | grep -E ':(1025|1026|1027)\b' || echo "ports free"
```

## 安装

以下源码安装方式需要可用的 Rust 工具链（可用 `cargo --version` 检查）。安装依赖和 MindIE Motor，并编译 Coordinator 所需的共享内存库。已有 wheel 包、需要自行打包或离线安装时，参见 [使用 wheel 安装](#使用-wheel-安装)和 [离线安装](#离线安装)。

### 源码安装（推荐）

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

主流程的可编辑安装从 `target/release/` 加载共享内存库。修改 Rust 源码后须重新编译。

### 使用 wheel 安装

在主流程创建虚拟环境并安装 `requirements.txt` 后，选择下列一种方式替代生成协议文件、可编辑安装和手动编译步骤。

- **方式一：自打包 whl**

  请准备 `curl` 和 C 编译器。未安装 Cargo 时，`build.sh` 会通过 rustup 安装。检测到 Cargo 和 libzmq 时，脚本会同时构建 kv-conductor。

  ```bash
  bash build.sh
  pip install --no-deps --force-reinstall dist/motor-*.whl
  ```

  显式跳过 kv-conductor 时，需要将 `bash build.sh` 换成 `SKIP_KV_CONDUCTOR_BUILD=1 bash build.sh`。

  >[!NOTE] 说明
  >- 已有 `lib/*.so` / `bin/kv-conductor` 时 `bash build.sh` 默认跳过 cargo；改 `.rs` 后用 `SKIP_WORKLOAD_SHM_BUILD=0` / `SKIP_KV_CONDUCTOR_BUILD=0`。
  >- 不能装 rustup 时用 `WORKLOAD_SHM_PREBUILT=/path/to/libmindie_workload_shm.so`。
  >- 打出的 wheel 包必须含 `libmindie_workload_shm.so`，缺库时 `build.sh` 拒绝出包并打印 `refusing to emit`；缺 conductor 二进制且有 cargo + libzmq 时同时含 `kv-conductor`（`unzip -l dist/motor-*.whl | grep -E 'kv-conductor|libmindie_workload_shm.so'`）。

- **方式二：使用已有 whl 包**

  ```bash
  pip install --no-deps --force-reinstall /path/to/motor-*.whl
  ```

  使用已有 wheel 时，请在仓库根目录记录脚本路径，再切换到仓库外启动，避免 Python 优先加载未编译的源码。确认 `motor` 路径指向虚拟环境的 `site-packages`。

  ```bash
  repo_dir="$(pwd)"
  cd /opt/motor-coord
  python3 -c 'import motor; print(motor.__file__)'
  "$repo_dir/examples/deployer/coordinator-only.sh" --no-register
  ```

  在当前目录按 [默认配置启动](#默认配置启动推荐)检查 `/liveness`，返回 HTTP 200 后继续执行[注册 P/D 实例](#注册-pd-实例)的注册命令。

### 离线安装

```bash
# 有源机：
#   pip download -r requirements.txt -d /tmp/offline_pkgs \
#       --python-version 3.11 --platform manylinux2014_aarch64 --only-binary=:all:
# 目标机：
#   pip install /tmp/offline_pkgs/*.whl
#   pip install --no-deps --force-reinstall /path/to/motor-*.whl
```

含二进制扩展的包须匹配目标机架构与 Python 版本。

### 编译 kv-conductor（可选）

仅使用 KV Cache 亲和性调度（见[KV Cache 亲和性调度](#kv-cache-亲和性调度可选)）时需要本地 kv-conductor。请先安装 libzmq，再执行以下命令：

```bash
cargo build --release --manifest-path motor/kv_conductor/Cargo.toml
```

## 配置

本机使用默认配置时无需创建配置文件。跨主机访问、Docker / Kubernetes 部署、需要自定义调度或开启管理面 API Key 时，按本章对应小节配置。

### 配置文件说明

Coordinator 默认监听 `127.0.0.1`，使用基础负载均衡。需要自定义时，将配置写入 `coordinator.json`，并在启动前通过 `USER_CONFIG_PATH` 环境变量或脚本 `--config` 参数指定，详见[启动 Coordinator](#启动-coordinator)。

### 监听地址配置

`coordinator_api_host` 同时作用于推理端口 `1025`、管理端口 `1026` 和观测端口 `1027`。

#### 裸机 / 虚拟机跨主机访问

`coordinator_api_host` 是 Coordinator 所在机器的本地监听地址，不是 P/D 引擎或客户端地址。建议绑定 Coordinator 的业务网卡 IP：

```json
{
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_host": "10.10.0.20"
    }
  }
}
```

将 `10.10.0.20` 替换为实际业务网卡 IP，并在启动 Coordinator 前指定配置文件：

```bash
export USER_CONFIG_PATH=/opt/motor-coord/coordinator.json
```

远程注册时通过 `--coordinator` 指定该地址。管理端口默认使用 `1026`，无需写入 `--coordinator`：

```bash
python3 -m motor.coordinator.register list --coordinator http://10.10.0.20
```

#### Docker

配置为 `0.0.0.0`，让服务监听容器的所有网卡；不要查询或固定容器 IP，容器 IP 可能变化。客户端通过宿主机端口映射地址或容器网络中的服务名访问。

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

Coordinator 代码不会主动查询 Pod IP，只会读取 `POD_IP` 环境变量。Pod YAML 应通过 Downward API 注入：

```yaml
env:
  - name: POD_IP
    valueFrom:
      fieldRef:
        fieldPath: status.podIP
```

仓库的 Coordinator 部署模板已包含该配置。注入后 Coordinator 默认绑定 Pod IP，客户端通常通过 Service DNS 访问。自定义 YAML 如果未注入 `POD_IP`，也未配置 `coordinator_api_host`，将回退到 `127.0.0.1`，Service 无法访问。

### 配置模板与环境变量替换

仓库提供含 `${VAR}` 占位符的模板 `examples/deployer/coordinator-only.json.template` 与对应的变量示例 `examples/deployer/coordinator-only.env.example`。**默认不替换**；需要显式传入 `--substitute-env`，脚本才会在加载配置前用以下 5 个环境变量渲染：

`MODEL_NAME`、`MODEL_PATH`、`INFER_PORT`、`NPU_ENDPOINT`、`BLOCK_SIZE`

方式一：直接使用 Linux 全局环境变量（不需要 `--env-file`）：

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

方式二：用 `--env-file` 集中管理（变量会导入当前进程后再渲染）：

```bash
cp examples/deployer/coordinator-only.env.example /opt/motor-coord/coordinator.env
# 编辑 coordinator.env
cp examples/deployer/coordinator-only.json.template /opt/motor-coord/coordinator.json
./examples/deployer/coordinator-only.sh \
    --config /opt/motor-coord/coordinator.json \
    --env-file /opt/motor-coord/coordinator.env \
    --substitute-env
```

- 开启 `--substitute-env` 时，上述 5 个变量缺任意一个都会报错并列出缺失项。
- 未开启 `--substitute-env` 时配置文件按原样使用；若其中仍有 `${...}`，脚本打印 warning 提示。
- 整值数值占位符（如 `"block_size": "${BLOCK_SIZE}"`）渲染为 JSON 数字，其余占位符渲染为字符串。
- 未定义或为空的变量直接报错退出，不会把空值写入配置。
- 模板把引擎 `block-size` 和 `kv_conductor_config.block_size` 绑定到 `${BLOCK_SIZE}`，Prefill 的 `kv-events-config.endpoint` 绑定到 `${NPU_ENDPOINT}`，避免手动漏配导致亲和命中率为 0。
- 渲染结果写入 `$MOTOR_LOG_PATH/coordinator.rendered.json`（权限 0600），不覆盖原模板。
- `--env-file` 中的变量覆盖调用进程的同名环境变量。
- 不使用 `${...}` 且不传 `--env-file` 时，行为与原有部署一致。

> `BLOCK_SIZE` 必须与 Prefill 引擎主注意力的 KV event block size 一致，`NPU_ENDPOINT` 必须与引擎 `--kv-events-config` 的监听地址一致，否则亲和命中率恒为 0。

### 管理面 API Key（可选）

默认不开启管理面 API Key，不影响本机启动、注册和推理。管理端口 `1026` 可被本机以外的主体访问时，生产环境应开启独立 API Key。

先生成密钥文件：

```bash
# 创建仅当前用户可访问的密钥目录
install -d -m 700 /opt/motor-coord/secrets

# 生成高强度随机 API Key 并写入文件
python3 -c "import secrets; print(secrets.token_urlsafe(32))" \
    > /opt/motor-coord/secrets/mgmt-api-key

# 密钥文件仅允许属主读写
chmod 600 /opt/motor-coord/secrets/mgmt-api-key
```

执行命令的用户应与 Coordinator 运行用户一致；否则需调整文件属主，确保服务可以读取。然后在 `coordinator.json` 中增加 `mgmt_api_key_config`：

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

启动 Coordinator 前指定配置文件：

```bash
export USER_CONFIG_PATH=/opt/motor-coord/coordinator.json
```

开启后，所有 `register` 命令都需携带同一个密钥文件：

```bash
python3 -m motor.coordinator.register list \
    --coordinator http://10.10.0.20 \
    --mgmt-api-key-file /opt/motor-coord/secrets/mgmt-api-key
```

直接调用受保护的管理接口时，请求头为 `X-Motor-Management-Key`：

```bash
curl http://10.10.0.20:1026/instances \
    -H "X-Motor-Management-Key: $(< /opt/motor-coord/secrets/mgmt-api-key)"
```

管理面 API Key 保护实例查询、实例刷新和精度告警状态清理接口。启动、存活和就绪探针无需提供管理面 API Key。观测服务的性能采集接口（`/profiling/start` 和 `/profiling/stop`）在启用管理面 API Key 认证时也会校验该 Key。API Key 只做身份校验，不加密流量。跨主机访问管理端口时，还应配置 `mgmt_tls_config` 或由受信代理终止 TLS，并通过防火墙、容器网络或 NetworkPolicy 限制访问范围；不要把 `1026` 直接暴露到公网。

## 启动 Coordinator

### 默认配置启动（推荐）

本机使用默认配置时无需创建配置文件。在仓库根目录运行以下命令，脚本在后台启动 Coordinator，并将日志写入 `/tmp/motor-coord/`。

```bash
./examples/deployer/coordinator-only.sh --no-register
curl -fsS http://127.0.0.1:1026/liveness
```

脚本返回时服务可能仍在初始化。等待 `/liveness` 返回 HTTP 200 后再注册，此时 `/readiness` 尚未就绪属于正常现象。

跨主机访问时，请先按 [监听地址配置](#监听地址配置)设置监听地址。生产环境向本机以外开放管理端口 1026 时，须按 [管理面 API Key](#管理面-api-key可选)启用独立 API Key。自定义配置、自动注册和 Python 入口见 [使用配置文件启动](#使用配置文件启动)、[Python 入口启动](#python-入口启动)和 [自动注册 P/D 实例](#自动注册-pd-实例)。

### 使用配置文件启动

指定准备好的配置文件启动（替代默认配置启动的命令）：

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json --no-register
```

脚本用 `CoordinatorConfig.from_json` 读同一份配置（显式传 `--substitute-env` 时才用环境变量渲染 `${VAR}`），不再为 Render / kv-conductor 另加开关。`render_config.enable` 为布尔值 true 时拉起 Render。开启时须在 `render_config.launch_args` 中显式提供当前环境可访问的 `model` 和 `served_model_name`，配置示例见 [Render 分词能力部署](../features/inference_scheduling/render.md)。Render 或 kv-conductor 因配置错误以退出码 2 结束时，脚本不再重启，并以该退出码退出。`kv_conductor_config.http_server_port` 若是 `tcp://地址:端口`，只取其中的端口；值为 0 时不拉起 kv-conductor，脚本继续启动其余进程。开启 Render 时 `render_config.endpoint` 必须是对象，`endpoint.host` 为 `127.0.0.1`、`localhost` 或 `::1`，进程按该地址监听，`localhost` 视为 `127.0.0.1`。`endpoint.port` 缺省为 8100，显式给出的值必须是 1 到 65535 的整数。Ascend `set_env.sh` 执行失败时脚本继续启动。管理端口或 KV 端口为 null 时按未配置处理，不会写成字符串 `None`。`kv_conductor_config.conductor_service` 经配置重定向后非空，且去掉端口后缀后的地址是本机回环地址时拉起 kv-conductor；空字符串表示不启用。探测用的地址和端口就是进程实际绑定的地址和端口，不另读一份环境变量。脚本中途失败时，会停掉本次已经拉起的进程。日志默认在 `/tmp/motor-coord/`（目录权限 700），可用 `MOTOR_LOG_PATH` 改目录。`-h` 只打印帮助，不创建日志目录。

### Python 入口启动

独立包使用 `python3 -m coord`，加装 Motor 后也可使用 `python3 -m motor.coord`。两者均通过 `--prefill` 和 `--decode` 注册实例。省略 `--config` 时使用基础负载均衡。

需要文本分词和 Prefill KV 亲和时，从 `python3 -m coord --help` 查看随包 JSON 的路径，复制为 `./coordinator.json`。模板已开启 Rust Render、本地 Conductor 和亲和调度。将 `launch_args.model` 和 `kv_conductor_config.model_path` 设为容器内模型目录，`served_model_name` 设为引擎对外服务名。确认 Prefill 开启前缀缓存与 KV 事件发布，且 `block_size`、`npu_endpoint` 与引擎一致。

```bash
python3 -m coord --config ./coordinator.json --host 10.0.0.5 \
  --prefill '10.0.0.1:7100,7101' --decode 10.0.0.2:7200
```

### 自动注册 P/D 实例

启动脚本支持在拉起 Coordinator 时自动注册 P/D 实例。传入 `--prefill` / `--decode`（可重复），或使用 `PREFILL_ENDPOINTS` / `DECODE_ENDPOINTS`。每个 `;` 分隔的节点是一个实例，节点格式为 `IP:PORTS`：

- `PORTS` 可以是单个端口、逗号列表或闭区间。
- 端口连续时用 `-` 顺序展开（`7100-7103`），不连续时用 `,` 列举（`7100,7101,7102,7103`），也可混用（`7100-7102,7200`）。
- 多个 IP 之间用 `;` 分隔。

```bash
./examples/deployer/coordinator-only.sh \
    --config /opt/motor-coord/coordinator.json \
    --env-file /opt/motor-coord/coordinator.env \
    --substitute-env \
    --prefill "10.0.0.1:7100-7103;10.0.0.2:7100,7101,7102,7103" \
    --decode  "10.0.0.3:7100-7107"
```

上例会把每个 IP 注册为一个实例，节点内的每个端口作为该实例的一个 DP Endpoint；使用 `PREFILL_ENDPOINTS` 时整个值需加引号。

- 注册命令参数解析失败（退出码 2）时立即停止。其他失败按 `REGISTER_RETRY_INTERVAL`（默认 10s）重试，最多 `REGISTER_MAX_RETRIES`（默认 36000 次），成功即停止。
- 每次探测 Coordinator liveness 的超时由 `REGISTER_LIVENESS_TIMEOUT`（默认 5s）控制。
- 全部重试失败时脚本以非零码退出，并停掉本次已拉起的进程。
- `--no-register` 关闭自动注册，退回手工注册流程。
- 配置了管理面 API Key 时，用 `MGMT_API_KEY_FILE` 传入密钥文件，`MODEL_NAME` 可显式指定注册的模型名。
- 注册日志写入 `$MOTOR_LOG_PATH/register.log`。

自动注册成功后，跳过 [手工注册](#手工注册推荐)的 `register set` 命令，检查实例列表和就绪状态。

## 注册 P/D 实例

### 手工注册（推荐）

将示例地址替换为实际引擎的 HTTP 地址。首次注册使用 `set`，会替换整个实例表。每个 `--prefill` 或 `--decode` 表示一个实例，同一实例的多个 DP 端点用逗号分隔。

```bash
python3 -m motor.coordinator.register set \
    --prefill "10.10.0.11:8000" \
    --decode "10.10.0.12:8000"
curl -fsS http://127.0.0.1:1026/instances
curl -fsS http://127.0.0.1:1026/readiness
```

确认列表包含可用的 Prefill 和 Decode 实例，且 `/readiness` 返回 HTTP 200。增删查命令见 [实例增删查](#实例增删查)。两端开启 `use_layerwise`、使用 SGLang 或通过 `/instances/refresh` 注册时，改用 [CDP 注册](#cdp-注册)、[SGLang 注册](#sglang-注册)或 [通过管理接口注册](#通过管理接口注册)对应的命令。

### CDP 注册

对于以 `MooncakeConnectorV2` 启动的 vLLM 引擎，P/D 两端的 `use_layerwise` 均为 `true` 时，使用 CDP 注册，让 Decode 回调 Coordinator 的 worker 触发 Prefill。跨机时，Decode 必须能访问 worker 的回调地址和端口。

```bash
python3 -m motor.coordinator.register set \
    --prefill 10.10.0.11:8000 --decode 10.10.0.12:8000 \
    --dispatch-capability concurrent_engine_sync
```

- `register set/add` 和 [自动注册 P/D 实例](#自动注册-pd-实例)的 Shell 自动注册使用同一个 `--dispatch-capability` 参数，对本次所有 P/D 实例生效。
- 用 curl 提交外部拓扑时，在请求体顶层填写 `"dispatch_capabilities": "concurrent_engine_sync"`。
- 两端 `use_layerwise` 均为 `false` 的 CPCD 部署可沿用原命令，也可显式指定 `prefill_handoff_decode`。
- 该参数仅声明已启动引擎的调度方式。首次按默认 CPCD 注册时可以省略。
- 对同一 vLLM 实例再次执行 `register set` 时，省略参数会沿用 `GET /instances` 返回的已登记能力，因此切换模式时请显式指定参数。
- 旧版 Coordinator 若未返回此字段，更新已声明能力的实例时请显式指定原模式。重复 `add` 同一实例会保留原能力。

### SGLang 注册

SGLang 引擎注册时需 `--engine-type sglang`，并为**每个** `--prefill` 组指定该引擎 `--disaggregation-bootstrap-port`（PD bootstrap 会合端口）：

```bash
python3 -m motor.coordinator.register \
    --engine-type sglang \
    --prefill "10.10.0.11:8000" --bootstrap-port 9100 \
    --prefill "10.10.0.13:8000" --bootstrap-port 9200 \
    --decode  "10.10.0.12:8000"
```

原生 SGLang 引擎进程只暴露一个业务 HTTP 端口（`--port`），因此同 IP 上的两个独立 Prefill 实例是**两个 `--prefill` 组**，必须使用不同的 bootstrap 端口——每个引擎进程都会各自绑定该监听端口，共用会导致引擎启动端口冲突。

**多 DP 限制（当前版本）**：SGLang `--dp-size > 1` 时多个 DP 共用一个业务 HTTP 端口。

独立部署当前不登记实例级 `dp_size`，Conductor 的 KV 事件订阅只覆盖 rank 0；因此多 DP 仅支持基础 PD 转发，不启用 KV 亲和。不要为同一进程的多个 DP 填写多个 HTTP 端口（引擎没有监听）。同组多 Endpoint（逗号连接）仅在引擎确实为每个 DP 暴露独立 HTTP 端口时使用。需要多 DP KV 亲和时，请每个 DP 使用独立进程/端口，或等待后续版本支持。

### 通过管理接口注册

- External Deployer 也可以直接向 `POST /instances/refresh` 发送精简事件。
- Coordinator standalone 当前只支持单模型。对于 `set` 和 `add`，Coordinator 并发探测所有 DP 端点的 `/v1/models`，剔除存在不可达 DP 的实例。省略 `model_name` 时，剩余实例的各 DP 必须返回同一个唯一模型 ID。若无剩余实例或模型校验失败，请求返回 HTTP 400。对于 `del`，省略 `model_name` 时使用首个可达端点返回的唯一模型 ID。
- `dispatch_capabilities` 和 `engine_type` 也可以省略并使用默认值，因此 `instances[]` 中的每个元素只需提供 `id`、`role` 和 `endpoints[]`。

**`set`（SGLang）— 引擎改用 `sglang` 并为 prefill 端点携带 `bootstrap_port`**：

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

#### 请求模板

**`set` — 全量替换纳管拓扑**（首次部署或 Coordinator 重启后必须重放）：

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

**`add` — 增量加入纳管**：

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

**`del` — 增量踢出纳管**（`id` 须与已登记实例一致）：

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
# 将上方 set 模板保存为 topology_set.json 后执行
curl -X POST http://127.0.0.1:1026/instances/refresh \
     -H 'Content-Type: application/json' \
     -d @topology_set.json
```

#### 字段说明

| 字段 | 层级 | 必填 | 说明 |
|------|------|------|------|
| event | 顶层 | 是 | 事件类型：`set` 全量替换；`add` 增量加入；`del` 增量删除。 |
| model_name | 顶层 | 否（无法自动确定时需显式指定） | 自动发现和校验规则随 `set`、`add` 和 `del` 事件而异，见上文。若 Coordinator 配置了 `motor_coordinator_config.aigw.id`，须与其一致（大小写不敏感）。 |
| dispatch_capabilities | 顶层 | 否 | 仅允许 `prefill_handoff_decode`（默认，handoff）与 `concurrent_engine_sync`（trigger/sync）；`decode_colocation` 等其余值会被拒绝。`engine_type=sglang` 时内部统一为 `concurrent_engine_sync`，显式传入其他值会被拒绝。 |
| engine_type | 顶层 | 否 | 默认 `vllm`；支持 `vllm` 与 `sglang`，所有实例必须同引擎。`sglang` 时 prefill 实例的每个 Endpoint 必须携带 `bootstrap_port`。 |
| instances | 顶层 | 是 | 本批次涉及的实例列表；`set` 时为完整拓扑，`add`/`del` 时为增量子集。 |
| instances[].id | 实例 | 是 | 全局唯一实例 ID，整数 ≥ 1；同一请求内不可重复。 |
| instances[].role | 实例 | 是 | 实例角色：`prefill` 或 `decode`。 |
| instances[].endpoints | 实例 | 是 | 该实例可达的引擎 HTTP 端点，至少 1 个；当前独立部署按每原生实例一个 HTTP 端点登记，多 DP 的 KV 亲和暂不支持。 |
| endpoints[].id | 端点 | 是 | 实例内 DP 序号，整数 ≥ 0；同一实例内不可重复。 |
| endpoints[].address | 端点 | 是 | 引擎 `host:port`；IPv6 使用 `[addr]:port`（如 `"[2001:db8::1]:8200"`）。 |
| endpoints[].bootstrap_port | 端点 | 否 | SGLang PD bootstrap 会合端口（引擎 `disaggregation-bootstrap-port`），1-65535；`engine_type=sglang` 时 prefill 实例每个 Endpoint 必填；`set/add` 时 decode 实例不得携带（携带会被拒绝），`del` 时允许携带以参与身份匹配；非 SGLang 引擎在 `set/add` 时不得携带（`del` 时同样允许携带用于身份匹配）。按端点删除时该端口参与身份匹配：缺失返回 400，与注册值不一致返回 409。 |

`set` 全量替换纳管拓扑，`add` 增量加入纳管，`del` 增量踢出纳管。这些事件只改变 Coordinator 的内存实例池，不会启动、停止或销毁 P/D 进程。Coordinator 重启后，External Deployer 必须重放完整 `set`。

### 实例增删查

`set`（默认）替换整张实例表；`add` / `del` 按同样的 `IP:PORT` 增量；`list` 查询当前登记。实例 `id` 由 `role` + 排序后的完整 Endpoint 组派生，Endpoint 输入顺序不影响注册结果，增删不必另记数字 id。

如果开启了管理面 API Key，以下所有 `register` 命令都需追加 `--mgmt-api-key-file /opt/motor-coord/secrets/mgmt-api-key`，见 [管理面 API Key](#管理面-api-key可选)。

#### 查

```bash
python3 -m motor.coordinator.register list
# 等价：curl http://127.0.0.1:1026/instances
```

返回 `count` 与 `instances[]`（`id` / `role` / `job_name` / `model_name` / `status` / `pool` / `healthy` / `circuit_breaker` / `endpoints`）。完整字段见 [实例查询接口](../api/management_interfaces.md#实例查询接口)。

#### 增

```bash
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001"
python3 -m motor.coordinator.register add --decode  "10.10.0.18:8000,10.10.0.18:8001"
```

单 DP 省略逗号即可：`--prefill 10.10.0.17:8000`。

#### 删

```bash
# 与 add 时相同的 Endpoint 组（顺序可不同，删除前会查询实际注册 ID）
python3 -m motor.coordinator.register del --prefill "10.10.0.17:8000,10.10.0.17:8001"

# 或先 list 再按 id
python3 -m motor.coordinator.register del --id 1234
```

SGLang prefill 实例按端点删除时，须重复注册时的 `--bootstrap-port`（Coordinator 将其纳入
删除身份校验：缺失返回 400，与注册值不一致返回 409）；CLI 会从 `GET /instances` 自动补齐
已登记端口，因此通常省略该参数即可。按 `--id` 删除则无需携带：

```bash
python3 -m motor.coordinator.register del --engine-type sglang \
    --prefill "10.10.0.17:8000" --bootstrap-port 9100
```

#### 其他常用参数

```bash
# 只打印将提交的 JSON，不真正注册
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001" --dry-run

# 引擎 /v1/models 不可达或有多个模型时显式指定
python3 -m motor.coordinator.register add --prefill "10.10.0.17:8000,10.10.0.17:8001" \
    --model-name Qwen3-8B --no-health-check

# 远程 Coordinator（默认 http://127.0.0.1:1026）
python3 -m motor.coordinator.register list --coordinator http://10.10.0.1
python3 -m motor.coordinator.register --help
```

## 验证部署

### 端到端推理验证（推荐）

```bash
curl http://127.0.0.1:1025/v1/completions \
     -H 'Content-Type: application/json' \
     -d '{"model":"Qwen3-8B","prompt":"Hello, how are you?","max_tokens":16}'
```

期望 HTTP 200。`model` 填引擎实际对外的模型名。

## KV Cache 亲和性调度（可选）

本章仅在启用 KV Cache 亲和性调度（`scheduler_type=kv_cache_affinity`）时需要，其余部署可跳过。完整字段见 [KV Cache 亲和性调度](../features/inference_scheduling/kvcache_affinity.md)。

### 配置说明

在 `coordinator.json` 中增加 `kv_conductor_config`：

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

- `npu_endpoint` 与 P 引擎 `--kv-events-config` 一致；`block_size` 必须对齐主注意力组事件粒度，常规模型等于引擎 `--block-size`（默认 128），DeepSeek V4 / 混合 KV 模型可能不同，见 [常见模型的 block_size 参考](../features/inference_scheduling/kvcache_affinity.md#model-block-size)，否则命中率恒为 0。
- 默认按 `npu_endpoint` 的端口加 DP rank 订阅 KV events。
- 同一台机器部署多个实例且各实例的 DP rank 都从 0 开始时，可为每个实例显式指定不同的起始端口，见 [注册时指定 KV events 与 replay 端口](#注册时指定-kv-events-与-replay-端口)。

### 注册时指定 KV events 与 replay 端口

`--kv-events-port` 可按 `--prefill` 组顺序仅传 Prefill 组，或按 `--prefill` + `--decode` 顺序覆盖全部 P/D 组；组内各 DP 使用起始端口加 Endpoint id：

```bash
python3 -m motor.coordinator.register add \
    --prefill "10.10.0.11:8000" \
    --prefill "10.10.0.11:9000" \
    --kv-events-port 5557 \
    --kv-events-port 6557 \
    --kv-replay-port 6667 \
    --kv-replay-port 7667
```

- `--kv-replay-port` 独立指定各实例组的 replay 起始端口，同样支持仅传 `--prefill` 组或覆盖全部 `--prefill` + `--decode` 组，组内按 DP 偏移。
- 需配置 `kv_conductor_config.replay_endpoint`（例如 `tcp://*:6667`）提供地址模板；未配置时不启用 replay。
- 不传该参数时沿用全局 replay 基址加 rank。引擎侧须分别配置匹配的实际 events/replay 监听端口。
- 该注册命令不会修改引擎监听配置。已有实例修改端口请使用默认 `set`，`add` 会拒绝同 ID 的端口变更。

### 启动 kv-conductor

单独启动 kv-conductor 时：

```bash
source /opt/motor-coord/venv/bin/activate
python3 -c "from motor.kv_conductor import get_binary_path; p=get_binary_path(); print(p); assert p and p.is_file()"
export RUST_LOG=info,kv_conductor=debug
export MOTOR_LOG_PATH=/opt/motor-coord/logs
nohup python3 -m motor.kv_conductor --host 0.0.0.0 --port 13333 &
```

本机 kv-conductor 不必单独执行 `nohup`。`conductor_service` 写成 `127.0.0.1` 后，直接执行：

```bash
./examples/deployer/coordinator-only.sh --config /opt/motor-coord/coordinator.json
```

脚本在进程仍运行时返回，不等待 `http://127.0.0.1:13333/health`。配置错误导致退出码 2 时，脚本报告该退出码并退出，不再重启。`conductor_service` 为空则不拉起。

### 验证亲和命中

启动之后自行 curl kv-conductor 的 `/health`，并 curl Coordinator 的 `/liveness`。同一长前缀发两次请求，热请求日志 `matched` 应大于 0。

## 常见问题

| 现象 | 处理 |
|------|------|
| `ImportError`（uvicorn / zmq 等） | 先装 `requirements.txt`，再 `--no-deps` 装 motor |
| 外部 / Docker 映射 curl 不通 1025 | 配置 `coordinator_api_host` 为 `0.0.0.0` |
| 注册脚本报 not live | 先拉起 Coordinator 再注册 |
| 注册后推理 503（Service is not available） | 核对引擎 `IP:PORT`；`--dry-run` 看 payload |
| 日志目录不对 | 设 `MOTOR_LOG_PATH` |
