# Docker-only Controller / Coordinator 主备部署

一体机使用 Docker-only 部署时，可将 Controller 和 Coordinator 的主备实例放在不同物理节点，使控制面在某个实例或节点故障后由备用实例接管。本文指导部署这套控制面，并验证内部调用和推理业务的恢复。

在配置文件中分别填写 Controller、Coordinator 各副本的 IP，并开启主备功能。主实例故障后，备用实例自动接管，Motor 内部组件自动切换访问地址，无需手工指定新的主实例。

部署脚本不会自动创建第二个副本，需要分别启动两个 Controller 和两个 Coordinator。外部推理客户端负责选择业务就绪的 Coordinator，并在倒换后更新地址；Motor 不提供统一的外部推理入口。控制面主备不包含模型权重复制、故障节点引擎接管或其他配套服务的主备能力。

本文以两台物理机部署控制面为例：先在 `user_config.json` 中填写实例 IP 和 ETCD 连接信息，再分别在两台宿主机上执行部署命令，创建并启动容器。ETCD 服务需提前准备；是否开启 TLS 根据环境确定。

通过命令行传入候选 IP 的方法见[第 6 节](#alternatives)。K8s 部署请使用[主备倒换特性指南](../../features/fault_tolerance/standby.md)。

## 1. 准备资源与地址

先按 [Docker PD 混部](host/pd_aggregation_deployment.md)或 [Docker PD 分离](host/pd_disaggregation_deployment.md)完成镜像、完整模型配置、权重和网络准备。本文在这些配置上增加主备功能；ETCD 由环境提供，部署器不负责创建集群。

```mermaid
flowchart TB
    subgraph Control["控制面：两个节点各启动两个容器"]
        A["节点 A · 192.0.2.11<br/>Controller A + Coordinator A"]
        B["节点 B · 192.0.2.12<br/>Controller B + Coordinator B"]
    end
    E["同一 ETCD 集群<br/>192.0.2.21 / .22 / .23"]
    N["引擎节点 · 192.0.2.13<br/>NodeManager + 推理引擎"]
    A & B -. 选主与持久化 .-> E
    N -->|注册与心跳：访问当前主 Controller| Control
```

图中地址仅用于演示，不要求引擎、ETCD 与 Motor 控制面分别独占物理节点；它们可按资源情况部署在相同节点。为应对物理节点故障，同一组件的主备副本应部署在不同物理节点。

| 对象 | 示例地址 | 端口与要求 |
| --- | --- | --- |
| Controller 副本 | `192.0.2.11`、`192.0.2.12` | API `2026`，观测 `2027`；API 端口供注册、心跳及 `/readiness` 使用 |
| Coordinator 副本 | `192.0.2.11`、`192.0.2.12` | 推理 `1025`，管理 `1026`，观测 `1027`；内部探测使用管理端口 |
| ETCD 成员 | `192.0.2.21`、`192.0.2.22`、`192.0.2.23` | 客户端端口 `32379`；属于同一健康集群，协议与证书由提供方确认 |
| 引擎节点 | `192.0.2.13` | 沿用模型典配；能访问控制面候选，控制面能访问其 NodeManager 和引擎 |

示例 IP 均需替换。多容器使用 host 网络，候选填写调用方可达的宿主机 IP。同一组件的副本使用相同端口；Controller 和 Coordinator 同机时端口必须错开，上表已错开。

## 2. 准备并分发配置

### 2.1 在现有配置中添加主备配置

在完整模型配置的 `user_config.json` 中，按字段合并下面片段。保留原有镜像、模型、实例数量、引擎参数以及 `env.json`；不要用片段替换整个文件或整个 `motor_deploy_config`。也可从[功能示例](../../../../../examples/features/ha_probe_discovery/user_config.json)获取同一片段。

本例在 JSON 中填写 Controller、Coordinator 的候选 IP，不再通过启动参数重复填写同一目标的地址。Controller、Coordinator 开启主备或 ETCD 持久化时需要配置 ETCD；NodeManager 的候选探测不需要连接 ETCD。

K8s 部署通常通过 Service 域名访问 ETCD；本例使用 `etcd_hosts` 填写环境提供的 ETCD 静态 IP 列表。示例未开启 ETCD TLS，无需证书或私钥；若环境已开启 TLS，按第 3 节补充配置。未使用 ETCD 的非主备部署也无需配置这些证书信息。

下面列出配置片段中需要关注的字段。表中的组件配置分别填写在 `motor_controller_config` 和 `motor_coordinator_config` 下；JSON 保持无注释格式，便于复制使用。

| 配置项 | 含义与填写要求 |
| --- | --- |
| `motor_deploy_config.service_discovery_config.probe_ips` | `controller`、`coordinator` 分别填写对应组件所有副本的可达宿主机 IP；无需指定哪个是主实例 |
| 组件的 `standby_config.enable_master_standby` | 设为 `true` 开启主备功能；仅填写 IP 列表不会开启主备 |
| Controller、Coordinator 的 `etcd_config.etcd_hosts`、`etcd_port` | 开启主备或 ETCD 持久化时，填写环境提供的 ETCD 地址列表和客户端端口；同一组件的主备副本连接同一集群 |
| `motor_deploy_config.tls_config.etcd_tls_config.enable_tls` | 与 ETCD 服务端协议一致；未开启 TLS 时设为 `false`，无需证书配置 |
| 组件的 `api_config` | 指定管理、推理和观测端口，具体用途见第 1 节；同组件副本使用相同端口，各调用方填写一致 |
| 组件的 `port_allocator_config.enable` | 本例设为 `false`，关闭自动端口分配，使用配置中指定的端口 |
| 组件的 `etcd_config.enable_etcd_persistence` | 设为 `true` 开启 ETCD 持久化；开启主备时也会自动启用 |

```json
{
  "motor_deploy_config": {
    "service_discovery_config": {
      "probe_ips": {
        "controller": ["192.0.2.11", "192.0.2.12"],
        "coordinator": ["192.0.2.11", "192.0.2.12"]
      }
    },
    "tls_config": {
      "etcd_tls_config": {
        "enable_tls": false
      }
    }
  },
  "motor_controller_config": {
    "api_config": {
      "controller_api_port": 2026,
      "observability_api_port": 2027
    },
    "port_allocator_config": {"enable": false},
    "standby_config": {"enable_master_standby": true},
    "etcd_config": {
      "etcd_hosts": ["192.0.2.21", "192.0.2.22", "192.0.2.23"],
      "etcd_port": 32379,
      "enable_etcd_persistence": true
    }
  },
  "motor_coordinator_config": {
    "api_config": {
      "coordinator_api_infer_port": 1025,
      "coordinator_api_mgmt_port": 1026,
      "coordinator_obs_port": 1027
    },
    "port_allocator_config": {"enable": false},
    "standby_config": {"enable_master_standby": true},
    "etcd_config": {
      "etcd_hosts": ["192.0.2.21", "192.0.2.22", "192.0.2.23"],
      "etcd_port": 32379,
      "enable_etcd_persistence": true
    }
  }
}
```

如果原配置使用旧 `etcd_host` 字段，替换为 `etcd_hosts`；新旧字段的兼容规则见[配置参考](../../configuration/config_reference.md#etcd-addresses)。

同一选主组的副本保持相同 ETCD 集群、`standby_config.master_lock_key` 和选主键环境前缀。使用下文标准管理角色命令时，不传 `--instance-name`，不为区分副本而修改 `JOB_NAME` 或 `POD_NAMESPACE`；使用不同容器名区分副本即可。

### 2.2 分发到各节点

每个节点准备自己的 `/home/examples` 部署副本，将完整 `user_config.json`、`env.json` 放在 `/home/examples/config/`。本例将上述功能片段合并到三个节点的本地配置。

| 项目 | 控制面 A、B | 引擎节点 |
| --- | --- | --- |
| 本地配置文件 | `user_config.json`、`env.json` | `user_config.json`、`env.json` |
| 候选 IP 与目标端口 | 使用同一套服务的成员和端口 | 保持相同；NodeManager 需要据此寻找主 Controller |
| 主备、ETCD 配置 | 两副本的配置保持一致 | 可以保留片段，但 NodeManager 的候选探测不需要连接 ETCD |
| ETCD 证书（仅开启 TLS 时） | 挂载到每个 Controller、Coordinator 容器 | 仅运行 NodeManager 和引擎时，无需 ETCD 证书挂载 |
| 本机 IP、网卡、设备及引擎参数 | 按本机和所运行角色设置 | 按本机模型典配设置，不要求整份 JSON 与控制面相同 |

目标端口从调用方本地 JSON 的 `motor_controller_config.api_config`、`motor_coordinator_config.api_config` 读取，不读取其他容器的文件。片段已显式填写所需端口并关闭自动端口分配；各调用方和服务端须保持一致。管理 API 的 TLS／鉴权也须一致，与 ETCD TLS 分别配置。

若基础配置显式设置了 `controller_api_host` 或 `coordinator_api_host`，按实例所在节点修改，或删除以使用 `--pod-ip` 对应的默认监听地址。静态候选、端口、ETCD 地址修改后，需重启受影响的进程。

## 3. 按需开启 ETCD TLS<a id="etcd-mtls"></a>

**未开启 ETCD TLS 时，保持 `etcd_tls_config.enable_tls: false`，无需配置或挂载证书、私钥，直接进入第 4 节。** 此时也无需填写 `etcd_tls_server_name`。Motor 的开关必须匹配服务端协议，不会改变 ETCD 服务端设置。

需要接入双向 TLS 时，将 `motor_deploy_config.tls_config.etcd_tls_config` 更新为：

```json
{
  "enable_tls": true,
  "ca_file": "/data/motor/etcd-tls/ca.crt",
  "cert_file": "/data/motor/etcd-tls/client.crt",
  "key_file": "/data/motor/etcd-tls/client.key"
}
```

并在 `motor_controller_config.etcd_config`、`motor_coordinator_config.etcd_config` 中分别添加 `"etcd_tls_server_name": "motor-etcd.internal"`，替换为实际证书身份。Motor 验证 ETCD 服务器身份，ETCD 验证 Motor 客户端身份。部署前向 ETCD 提供方确认以下信息：

| 所需信息或文件 | 要求与用途 |
| --- | --- |
| 客户端 IP、端口及协议 | 与 `etcd_hosts`、`etcd_port` 一致；客户端接口使用 HTTPS 并验证客户端证书 |
| 共同服务器身份 | 所有成员的服务器证书均包含同一个 DNS SAN，本例为 `motor-etcd.internal`，填写到两组件的 `etcd_tls_server_name` |
| `ca.crt` | 能验证所有成员服务器证书的 CA |
| `client.crt` | ETCD 信任的 Motor 客户端证书，包含所需证书链 |
| `client.key` | 与客户端证书匹配的无密码 PEM 私钥；ETCD 客户端不使用 `passwd_file` 解密 |

Motor 仍直连 IP，共同 SAN 仅用于证书身份校验，不需要 DNS 解析或修改 ETCD 成员名。各成员可使用独立证书和私钥。部署方只接收上述客户端文件，不接收 CA 私钥或 ETCD 服务器私钥。

在 A、B 两个控制面节点分别准备 `/data/motor/etcd-tls/`，将上述三个客户端文件放入该目录，并限制宿主机目录及私钥的访问权限。确认各节点的 `/data` 目录存在。上述配置路径同时是宿主机和容器内的路径。

本文使用的宿主机一键部署会将 `/data` 挂载到控制面容器的同一路径，因此无需修改部署脚本或额外配置挂载。部署器不会签发证书，须在启动服务前准备好证书和私钥。

## 4. 启动服务

以下命令在宿主机执行，使用 JSON 候选。替换本机网卡名，确保与 `--pod-ip` 对应。命令前台运行，每个容器使用独立终端或已有进程托管方式。

在节点 A（`192.0.2.11`）分别执行：

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-controller-a --role controller \
  --pod-ip 192.0.2.11 --nic-name "<节点A网卡>"
```

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-coordinator-a --role coordinator \
  --pod-ip 192.0.2.11 --nic-name "<节点A网卡>"
```

在节点 B（`192.0.2.12`）分别执行：

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-controller-b --role controller \
  --pod-ip 192.0.2.12 --nic-name "<节点B网卡>"
```

```bash
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-coordinator-b --role coordinator \
  --pod-ip 192.0.2.12 --nic-name "<节点B网卡>"
```

主备角色由选主结果决定。仅在开启 ETCD TLS 时，容器创建后需在对应宿主机检查证书绑定及可读性；以 A 的 Controller 为例，其他三个管理容器同样检查：

```bash
docker inspect motor-controller-a --format '{{json .Mounts}}'
docker exec motor-controller-a sh -c \
  'test -r /data/motor/etcd-tls/ca.crt && test -r /data/motor/etcd-tls/client.crt && test -r /data/motor/etcd-tls/client.key && echo "TLS files readable"'
```

预期可看到 `/data` 到 `/data` 的挂载，通常 `RW=true`，文件检查输出 `TLS files readable`；这只确认挂载和可读性，不代替 TLS 连接验证。

随后启动引擎。本例命令对应混部实例 `u0`，其卡数、实例数量和引擎参数须与第 1 节准备的完整混部配置一致：

```bash
# 在引擎节点 192.0.2.13 执行
python3 /home/examples/deployer/docker_deploy.py \
  --config_dir /home/examples/config \
  --container-name motor-u0 --role union --instance-name u0 \
  --pod-ip 192.0.2.13 --nic-name "<引擎节点网卡>"
```

PD 分离使用原 `prefill`、`decode` 角色和实例名。启用 KV 池化、Render 等能力时，仍按其部署指南准备配套服务。

## 5. 验证启动与主备倒换

### 5.1 确认主备和实际推理

从调用方可达的节点执行以下命令。示例使用 HTTP；管理或推理 API 启用 TLS／鉴权时，使用实际 HTTPS 地址、证书及请求头。ETCD TLS 开关不决定这些 API 的协议。

```bash
curl --max-time 3 -i http://192.0.2.11:2026/readiness
curl --max-time 3 -i http://192.0.2.12:2026/readiness
curl --max-time 3 -i http://192.0.2.11:1026/readiness
curl --max-time 3 -i http://192.0.2.12:1026/readiness
```

| 检查项 | 稳定后的预期结果 |
| --- | --- |
| Controller | 一主一备；主 API `/readiness` 返回 200，备返回非 200 |
| Coordinator | 一主一备；正常提供推理的主实例返回 HTTP 200 且 `ready=true`，备实例返回 HTTP 503；具体状态见下表 |
| NodeManager | 已向主 Controller 注册并持续发送有效心跳；日志定位见[日志与诊断目录](../../maintenance/log_directory.md) |

开启主备时，Coordinator 管理接口 `/readiness` 的状态含义如下：

| Coordinator 状态 | `/readiness` 预期 | 推理调用方处理 |
| --- | --- | --- |
| 主实例，推理资源已就绪 | HTTP 200，正文 `ready=true` | 可作为推理目标，并验证实际请求 |
| 主实例，推理资源尚未就绪 | HTTP 200，正文 `ready=false` | 暂不作为推理目标 |
| 备实例 | HTTP 503 | 不作为推理目标 |

选择 HTTP 200 且 `ready=true` 的 Coordinator，将其 IP 填入下面命令，模型名使用实际服务模型名。确认返回正常推理内容：

```bash
ACTIVE_COORDINATOR_IP="<当前业务就绪的Coordinator_IP>"
curl --max-time 60 "http://${ACTIVE_COORDINATOR_IP}:1025/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"<服务模型名>","messages":[{"role":"user","content":"你好"}],"max_tokens":32}'
```

### 5.2 分别验证两个组件倒换

在允许中断的验证环境中，每次只停止一个当前主组件的容器，另一个组件和引擎保持运行。先记录第 5.1 节识别的主备 IP；不要假定 A 始终为主。

```bash
# 在当前主组件所在宿主机执行，仅填写本次验证的容器名
TARGET_CONTAINER="<当前主Controller或Coordinator容器名>"
docker stop --time 10 "$TARGET_CONTAINER"
```

重复第 5.1 节的探针和推理检查，按下表判断。两种情况分开执行，每次结束后先恢复容器并确认基线正常，再测试另一组件。

| 停止对象 | 必须观察到的结果 |
| --- | --- |
| 主 Controller | 原备 Controller 返回 200；NodeManager 后续注册／心跳改向新主且成功；实际推理正常。推理可能始终成功，不能单凭推理成功判断 Controller 已接管 |
| 主 Coordinator | 原备 Coordinator 返回 200 且 `ready=true`；将推理命令中的 IP 更新为新主后，请求成功。期间可能短暂无可用目标或请求失败 |

主备倒换期间可能出现请求失败。Motor 内部组件自动切换访问地址，外部推理客户端须自行更新 Coordinator 地址；已有请求不会迁移到新主，失败请求按客户端自己的策略处理。

### 5.3 恢复原实例

对于第 4 节由宿主机一键命令创建的容器，在原宿主机恢复同一容器；命令会重新执行其启动入口并附着终端：

```bash
docker start -ai "$TARGET_CONTAINER"
```

恢复后再次检查两个组件的主备状态和实际推理，预期恢复实例作为备运行。恢复实例的状态同步可能需要等待，期间当前主实例应持续提供推理服务。

## 6. 通过命令行配置候选 IP<a id="alternatives"></a>

使用 CLI 时，删除 JSON 中对应目标的候选列表，在第 4 节的启动命令中增加以下参数。端口仍从本地 JSON 读取：

```text
--controller-probe-ips 192.0.2.11,192.0.2.12
--coordinator-probe-ips 192.0.2.11,192.0.2.12
```

同一目标的 JSON 候选、CLI 候选、旧固定 IP 参数（`--controller-ip`／`--coordinator-ip`）只能选择一种，即使值相同也不能重复提供。两个目标可分别选择固定地址或候选探测。`--pod-ip` 是本机身份，仍须填写。

CLI 候选写入生成的配置副本，不修改输入 JSON。`--show-commands` 只支持 JSON 候选，不能与 CLI 候选组合；它也不会按主备开关生成第二套控制面副本。

字段默认值和校验规则见[配置参考](../../configuration/config_reference.md#service-discovery-config)。
