# ModelArts 部署 MindIE Motor PD 分离服务详细说明

本文档是[最简部署步骤](./modelarts_role_discovery_pd_deployment.md)的详细说明与参考，包含适用范围、方案特点、可选配置、健康检查、部署验证、排障与原理说明。

## 1. 适用范围

| 能力 | 是否包含 |
| :--- | :--- |
| PD 分离（Prefill / Decode 独立实例） | ✅ |
| KV 池化（独立 `kv_store` 单元） | ✅ |
| KV 亲和调度（独立 `kv_conductor` 单元） | ✅ |
| Render 分词服务（独立 `render` 单元） | ✅ |
| 多机大 EP（同一实例跨多个 Pod） | ✅ 单副本内多 Pod |
| PD 混部（`union` 角色） | ✅ |

> [!IMPORTANT]
> **配置前提**（不满足时 `docker_deploy.py` 会直接报错退出）：
>
> 1. `motor_deploy_config` 必须显式填写 `image_name`、`hardware_type`、`weight_mount_path`；
> 2. `motor_deploy_config.deploy_mode` 不能是 `single_container`；
> 3. 配置目录（主文档 1.3 节的 OBS `config/`；容器内挂载路径可自定义，由 `--config_dir` 指定，下文以 `/mnt/obs/motor/config/` 为例）内必须同时有 `user_config.json` 和 `env.json`；
> 4. 开启 KV 池化时，`kv_cache_store_config.backend` 与引擎 `AscendStoreConnector` 的 `backend` 必须一致。

## 2. 方案特点

1. **不依赖单元顺序**：对端地址靠「询问对端承担什么角色」得到，不按 `group_id` 或单元编号推算。页面上调整单元顺序、增删单元，都不需要改启动命令。
2. **对端重启后不需要全体重建**：各单元之间通过 `/etc/hosts` 里的固定名字互连。某个单元重启换了 Pod IP 后，其它单元刷新 hosts 即可重新找到它。
3. **不修改 `docker_deploy.py`**：启动参数由发现进程自动补齐后原样交给 `docker_deploy.py`。
4. **零额外组件**：不依赖 CCE、SFS 或自建 DNS。

## 3. 可选配置

### 3.1 多实例部署（2P2D 等）

ModelArts 多角色分离当前只支持通过**增加同角色推理单元**实现多个 Prefill / Decode 实例，暂不支持把单个 Prefill / Decode 单元的副本数设为大于 1。2P2D 在主文档 1.2 节的单元表中增加 `Prefill1`、`Decode1` 两个单元（共 8 个单元），两者的规格和启动命令与 Prefill / Decode 单元相同（分别是 `--role prefill` 和 `--role decode`），各自使用本 Pod 的 IP 向 Controller 注册；更多实例按同样方式继续增加单元。`user_config.json` 中的 `p_instances_num` / `d_instances_num` 按实例总数填写（2P2D 填 `2`）。Coordinator + Controller 合并单元、`kv_store`、`kv_conductor`、`render` 仍各保留 1 个单元。

### 3.2 分开部署 Coordinator 与 Controller（可选）

默认两者合并在一个单元中（`--role coordinator,controller`），共用该单元 IP。也可以拆成 Coordinator 和 Controller 两个独立单元（共 7 个单元）：Coordinator 单元用 `--role coordinator --required controller,kv_store,kv_conductor,render`，Controller 单元用 `--role controller --required coordinator`；其它单元的 `--required` 仍写 `coordinator,controller`（`kv_store` / `kv_conductor` 单元按主文档 1.4 节还要互相列出对方）。分开后两者各占一个 IP、端口互不冲突。

### 3.3 按需裁剪单元

PD 分离是必需的，池化、亲和、分词都是可选的。裁剪时需同时处理三处：**配置开关、单元、启动参数中的 `--required`**。只删单元而不关闭配置，`docker_deploy.py` 会因缺少地址参数报错。

| 能力 | 需要的单元 | 配置开关 | 报错时如何识别 |
| :--- | :--- | :--- | :--- |
| Render 分词 | `render` | `motor_coordinator_config.render_config.enable` | `--render-ip is required when Render is enabled` |
| KV 池化 | `kv_store` | `kv_cache_store_config` 非空，或 `kv_connector == MultiConnector` | `--kv-store-ip is required.` |
| KV 亲和 | `kv_conductor` | `kv_conductor_config.http_server_port` 加 `prefill_scheduler_type: kv_cache_affinity` | `--kv-conductor-ip is required when KV Conductor is enabled` |

| 目标 | 需要的单元 |
| :--- | :--- |
| 纯 PD 分离 | Coordinator + Controller（合并）、Prefill、Decode（3 个） |
| PD + 池化 | Coordinator + Controller（合并）、Prefill、Decode、`kv_store`（4 个） |
| PD + 亲和 | Coordinator + Controller（合并）、Prefill、Decode、`kv_conductor`、`render`（5 个） |
| 全部能力（本文档） | Coordinator + Controller（合并）、Prefill、Decode、`kv_conductor`、`kv_store`、`render`（6 个） |

配置已关闭但 `--required` 里仍列着对应角色时，发现进程会一直等待该角色出现，最终超时退出。此时请把该角色从 `--required` 中去掉。`kv_store` 与 `kv_conductor` 单元互相依赖：两者同时部署时必须互相写进 `--required`，只保留其中一个时要从另一个单元的 `--required` 中去掉对方。

三处容易出错的地方：

1. **开启亲和后 Render 默认启用**。不部署 `render` 单元时，必须显式写 `render_config.enable: false`，不能只删单元。
2. **池化不只看 `kv_cache_store_config`**。`kv_connector == MultiConnector` 同样会要求 KV 存储地址。不部署 `kv_store` 单元时，需要同时把 `kv_connector` 改为单一 connector。
3. **亲和与 KV 调度绑定**。不部署 `kv_conductor` 单元时，必须删除 `kv_conductor_config.http_server_port`，并把 `prefill_scheduler_type` 改回 `load_balance`。

### 3.4 副本数限制

> [!IMPORTANT]
> 所有单元的**副本数均为 `1`**。`coordinator`、`controller`、`kv_conductor`、`kv_store`、`render` 只能各有一个单元（本方案以「一个角色对应一个地址」为前提，多副本会导致同名别名指向多个地址而互相冲突）；Prefill / Decode 的多个实例通过增加单元实现，每个单元副本数仍为 `1`。

### 3.5 OBS 目录与配置补充说明

> [!NOTE]
>
> - 单元镜像内的 `/tmp/motor/examples` 须包含 `deployer/MA_adapter/ma_discover.py`、`probe.py`、`docker_deploy.py`；缺失时按[基于已有镜像安装 MindIE Motor](../../maintenance/build_motor_image_from_vllm_ascend.md)重新制作镜像。
>
> Coordinator 与 Controller 默认**合并部署**在一个单元（`--role coordinator,controller`，见主文档 1.2 节），两者会在同一个 Pod 内启动，共用一张网卡，端口必须错开。此时 `docker_deploy.py` 会自动把 `controller_api_port` / `observability_api_port` 填写为 `2026`/`2027`，请勿在配置中手动设置；如果典配里已经写了别的值，需要确认不与 Coordinator 的端口（`1026`/`1027`）冲突。
>
> 如果选择把两者**分开部署**，各占一个 Pod，端口互不冲突，`2026`/`2027` 这个默认值只是为了让 Controller 的端口与 Coordinator 的 `1026`/`1027` 不同，便于在同一台机器上排查。

### 3.6 启动命令补充说明

> [!NOTE]
>
> - **不要写** `--start`（发现进程会自动添加，写了会被去掉）、`--pod-ip`、`--nic-name`、`--instance-name`（由发现进程自动生成，写了报错退出）。
> - 不要用 `&` 连接多个命令；`exec` 让 `ma_discover.py` 接管进程并接收停止信号，`--role` 为本单元角色，`--required` 为启动前必须就绪的角色，其它 `docker_deploy.py` 参数（如 `--devices`）可原样追加。
> - 多实例部署（如 2P2D）新增的 Prefill1 / Decode1 单元复制主文档 1.4 节对应 Prefill / Decode 单元的命令即可（分别是 `--role prefill` 和 `--role decode`），不需要额外参数。

依赖规则与发现进程自动补齐的参数见附录 C。

## 附录

> 以下为健康检查、部署验证、参考信息与原理说明；按主文档完成部署时可配合使用。

### 附录 A 健康检查

健康检查**不是必须配置的**。不配置时平台不会自动探测组件状态，服务异常可能无法被及时发现；建议按需开启。如需配置，各组件默认绑定 Pod IP 而不是 `0.0.0.0`，且各角色端口不同，因此每个单元的 **「健康检查」** 都选择 **「执行命令检查」**：在「就绪探针」中填入下表对应命令，「存活探针」把 `readiness` 换成 `liveness`（KV 调度、分词使用同一个健康接口命令）。探针直接调用镜像自带的 `probe.py`（自动读取端口、支持 TLS、不依赖 `curl`）。`probe.py` 通过环境变量 `CONFIG_PATH` 找到配置文件（`docker_deploy.py` 生成到 `/usr/local/Ascend/Motor/conf`），并通过平台注入的 `POD_IP` 找到探测地址。探针必须等 `docker_deploy.py` 生成配置之后才能成功，在此之前返回失败属于正常现象。

| 单元 | 就绪探针命令 |
| :--- | :--- |
| Coordinator + Controller | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py coordinator readiness && python3 /tmp/motor/examples/deployer/probe/probe.py controller readiness'` |
| Prefill | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py prefill readiness'` |
| Decode | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py decode readiness'` |
| KV 存储 | `bash -c 'export CONFIG_PATH=/usr/local/Ascend/Motor/conf; python3 /tmp/motor/examples/deployer/probe/probe.py kv_store readiness'` |
| KV 调度 | `python3 -c "import os,sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://%s:13333/health' % os.environ['POD_IP'], timeout=5).status == 200 else 1)"` |
| 分词 | `python3 -c "import os,sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=5).status == 200 else 1)"` |

- 存活探针：把 `readiness` 换成 `liveness`；KV 调度、分词使用上面的健康接口命令。
- `probe.py` 不支持 `kv_conductor` 和 `render`，两者分别直接访问 `13333/health` 和 `8100/health` 接口。Render 监听 `0.0.0.0:8100`（端口可在 `render_config.endpoint.port` 中修改）。
- Prefill 和 Decode 的就绪探针会检查模型是否加载完成，建议直接把 `readiness` 同时用作启动探针，以覆盖完整的权重加载时间。PD 混部（`union`）把命令中的 `decode` 换成 `union`。
- 默认 Coordinator 与 Controller 合并部署，探针需要把两者串起来，两个都通过才算就绪（见上表）；如果选择分开部署，则两个单元分别使用 `probe.py coordinator readiness` 和 `probe.py controller readiness`。

**超时与阈值建议**：

| 探针 | 适用单元 | 检查周期 | 延时 | 超时 | 最大失败次数 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 启动 | Coordinator / Controller | `10s` | `30s` | `30s` | `180` |
| 启动 | Prefill / Decode | `10s` | `30s` | `30s` | `180` |
| 启动 | KV 存储 / KV 调度 / 分词 | `10s` | `20s` | `10s` | `60` |
| 就绪 | 全部 | `10s` | `30s` | `30s` | `5` |
| 存活 | Coordinator / Controller / Prefill / Decode | `10s` | `30s` | `30s` | `10` |
| 存活 | KV 存储 / KV 调度 / 分词 | `10s` | `30s` | `30s` | `5` |

大模型从 OBS 加载权重与 NPU 建链耗时较长，启动探针按上表配置可预留约 30 分钟。请勿使用平台默认的 3 次失败阈值。

> [!IMPORTANT]
> 启动探针必须兼顾「等待对端就绪」的时间。发现进程在等待 `--required` 中的角色时，本单元的服务尚未启动，探针会持续失败。Coordinator + Controller 合并单元需要等待 KV 存储、KV 调度和分词三个单元就绪（分开部署时 Coordinator 还需等待 Controller），启动探针的阈值不要低于 30 分钟。

---

### 附录 B 部署验证

**检查单元状态**：部署完成后，在 ModelArts 页面确认 6 个单元均为 **「运行中」**（如配置了健康检查，就绪探针也应全部通过；2P2D 为 8 个单元，分开部署 Coordinator 与 Controller 时为 7 个单元）。

**检查角色发现与 `/etc/hosts`**：任选一个单元进入容器，确认托管块中的条目与规划一致：

```bash
sed -n '/managed-by-ma-discover:begin/,/managed-by-ma-discover:end/p' /etc/hosts
```

托管块中每个别名各占一行。默认 Coordinator 与 Controller 合并部署时是 5 行但只有 4 个 IP，`motor-coordinator` 和 `motor-controller` 指向同一个地址；分开部署时是 5 行、5 个不同的 IP。再确认能够解析对端：

```bash
getent hosts motor-kvs motor-kvc motor-render motor-coordinator motor-controller
```

默认合并部署时 `motor-coordinator` 和 `motor-controller` 指向同一个 IP 属于正常现象；如果选择了分开部署，两者的 IP 应当不同，如果相同说明两个单元被平台调度到了同一个 Pod，或者 `/etc/hosts` 的托管块还没有刷新。

**检查 KV 调度与分词**：在 KV 调度单元的容器中确认它已存活，并查看已注册的 Worker：

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:13333/health', timeout=5).status)"
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:13333/workers', timeout=5).read().decode())"
```

第一条命令输出 `200` 表示存活。第二条命令返回已注册的 Worker 列表，正常情况下包含全部 Prefill 实例；列表为空说明引擎尚未向 KV 调度注册。

在分词单元的容器中：

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=5).status)"
```

**发送推理请求**：在 Coordinator 所在单元的容器中，先查看模型列表，再发送一条对话请求。将 `<模型名>` 替换为配置中的 `served_model_name`：

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:1025/v1/models', timeout=10).read().decode())"
```

```bash
curl -s http://127.0.0.1:1025/v1/chat/completions -H "Content-Type: application/json" -d '{"model": "<模型名>", "messages": [{"role": "user", "content": "你好"}], "max_tokens": 32}'
```

启用 TLS 时把 `http://` 换成 `https://`，并加上 `-k`。

**验证对端重启后恢复**：在 ModelArts 页面重启 **KV 存储**单元，然后：

1. 在 Coordinator 所在单元的容器中再次执行上面的 `/etc/hosts` 检查命令，确认 `motor-kvs` 已指向新的 Pod IP。
2. 重复上面的推理请求，确认服务恢复可用。

重启后 Pod IP 不一定变化。如果未变化，本次验证不能说明 hosts 刷新是否生效，可以改为重启 **分词**单元并检查 `motor-render`。

---

### 附录 C 依赖关系与自动补齐参数

依赖规则：

- `--required` 中不需要写本单元自己的角色，写了也会被忽略。
- `render` 只能出现在 **Coordinator**（或 Coordinator + Controller 合并单元）的 `--required` 中。`docker_deploy.py` 规定，只有带 Coordinator 的角色可以使用 Render 的地址，Controller 或其它单元写了会报 `--render-ip is only valid on the management role that calls Render.` 而启动失败。
- 分开部署时，`controller` 只需要等 `coordinator` 就绪，不需要等 KV 存储、KV 调度或分词。
- 除本单元自身角色外，`coordinator` 与 `controller` 对**每个单元**都是必需角色（`render` 分词单元除外，它无需 `--required`；分开部署时 Coordinator 单元只写 `controller`、Controller 单元只写 `coordinator`）：未配置 `motor_deploy_config.service_discovery_config.probe_ips` 时，`docker_deploy.py` 会对 `--coordinator-ip` 和 `--controller-ip` 分别做非空校验，两者都无法从本机推断。合并部署时两个角色在同一个单元，但发现进程按角色逐个补地址，`--required` 里少写一个就缺一个参数。
- `kv_store` 单元还需要 `kv_conductor`（配置开启 KV 调度时）：本方案的 `--start` 路径不会为它推断 KV 调度地址，缺少时 `docker_deploy.py` 报 `--kv-conductor-ip is required when KV Conductor is enabled ...`。
- `kv_conductor` 单元还需要 `kv_store`（配置开启池化时）：同理，缺少时报 `--kv-store-ip is required.`。
- 分词单元不依赖其它角色，会和 Coordinator 同时启动。Coordinator 会等待它就绪。
- 裁剪单元时，需要从其它单元的 `--required` 中去掉对应的角色（见 3.3 节）。

发现进程在拉起 `docker_deploy.py` 之前，会补齐以下参数：

| 参数 | 取值 |
| :--- | :--- |
| `--start` | 固定添加 |
| `--pod-ip` | 平台注入的 `POD_IP` |
| `--nic-name` | 拥有该 `POD_IP` 的网卡名 |
| `--instance-name` | 仅引擎角色（`prefill`/`decode`/`union`）需要，取值为 `role-<group_id>`。`group_id` 来自 RankTable 中本 Pod 所在条目 |
| `--coordinator-ip` 等对端地址 | `--required` 中各角色对应的 `/etc/hosts` 别名 |

对端地址参数只在命令行中没有写同名参数时才会补齐。如果手动写了某个地址参数（例如 `--kv-store-ip 10.0.0.5`），该地址保持不变，对端重启后不会跟随更新。

---

### 附录 D 镜像要求

各单元使用的镜像必须已自带 MindIE Motor。推荐直接下载官方完整镜像，或基于 vllm-ascend / SGLang 基础镜像按[基于已有镜像安装 MindIE Motor](../../maintenance/build_motor_image_from_vllm_ascend.md)制作镜像。

部署前请在镜像内确认：

1. `python3 -c "import motor"` 可用；
2. `/tmp/motor/examples/deployer/MA_adapter/ma_discover.py`、`/tmp/motor/examples/deployer/probe/probe.py`、`/tmp/motor/examples/deployer/docker_deploy.py` 已存在。

镜像制作完成后，按主文档 1.3 节准备 OBS 上的 `config/` 目录即可，不需要在 OBS 中准备离线安装包，也不需要在启动命令中额外安装 Motor。

---

### 附录 E 自动重启与对端重启行为

#### E.1 自动重启策略

| 单元 | 建议策略 | 说明 |
| :--- | :--- | :--- |
| 全部单元 | **单元副本重建** | 本方案中各单元通过固定名字互连，任一单元重启后其它单元无需跟着重建 |

与旧方案的区别：旧方案中单元之间使用 Pod IP 互连，Coordinator 重启后地址变化，必须选择「部署副本重建」让全部单元一起重建。本方案下 Coordinator 重启后，其它单元通过刷新 `/etc/hosts` 即可重新找到它，因此所有单元都可以使用「单元副本重建」。

#### E.2 对端重启后的行为

| 重启的单元 | 其它单元的表现 |
| :--- | :--- |
| KV 存储 / KV 调度 / 分词 | 依赖它的单元刷新 hosts 后恢复连接；期间对该单元的请求会失败并重试 |
| Prefill / Decode | Controller 在心跳超时后标记该实例异常；实例重启后以原实例名重新注册 |
| Coordinator + Controller | 其它单元刷新 hosts 后重新连接；期间服务不可用；恢复后 Controller 恢复管理能力，各实例自动重新注册 |

如果选择分开部署，Coordinator 重启期间服务不可用、恢复后各实例自动重新注册；Controller 重启后已注册的实例保持不变，Controller 恢复管理能力。

需要说明的两点：

- **重启不是完全无感知的。** 如果某个单元手中还保持着一条到旧地址的空闲连接，重启后的第一个请求可能失败一次，之后才会解析到新地址。Motor 的心跳和重试机制会处理这次失败。
- **实例之间的通信地址在实例重启后会更新。** 实例重启后会向 Controller 重新注册新的 Pod IP，Controller 随后把新地址下发给其它实例。

#### E.3 等待超时

发现进程等待 `--required` 中角色就绪的时间上限默认为 **30 分钟**，超过后以非零码退出，容器随之退出。此时：

- 平台按「自动重启策略」重建该单元；
- 如果超时的原因是依赖的角色始终没有出现（例如该单元未创建，或 `--required` 中列错了角色），重建后会再次超时。

等待过程是**轮询**：每隔 **10 秒** 重新询问一遍本轮还没应答的对端。每次询问的超时是 1.5 秒，且按顺序逐个询问，所以一轮的实际耗时是「未应答对端数 × 1.5 秒 + 10 秒」。6 个单元的默认部署中，一个单元最多有 5 个对端，一轮最坏约 17.5 秒，30 分钟大约能覆盖 100 轮——对端重启、权重加载这类分钟级等待完全够用。如果集群内网络较慢、1.5 秒不足以完成一次询问，等待轮数会被压缩，此时应调大 `MOTOR_DISCOVERY_WAIT_TIMEOUT`。

等待上限可以通过环境变量 `MOTOR_DISCOVERY_WAIT_TIMEOUT`（单位：秒）调整，见附录 F。

---

### 附录 F 环境变量参考

发现进程 `ma_discover.py` 的行为可以通过环境变量调整。在 ModelArts 单元配置的 **「环境变量」** 中填写即可，不需要修改启动命令。

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `MOTOR_DISCOVERY_PORT` | `18000` | 发现进程之间相互询问的端口。全部单元必须一致 |
| `MOTOR_DISCOVERY_HOSTS_ALIAS` | 见下表 | 自定义 `/etc/hosts` 别名，格式为 `角色=别名`，多个用逗号分隔 |
| `MOTOR_DISCOVERY_REFRESH_INTERVAL` | `10` | Motor 运行期间刷新 `/etc/hosts` 的时间间隔，单位：秒 |
| `MOTOR_DISCOVERY_WAIT_TIMEOUT` | `1800` | 等待 `--required` 中角色就绪的时间上限，单位：秒。超过后进程以非零码退出 |

`MOTOR_DISCOVERY_HOSTS_ALIAS` 的默认别名：

| 角色 | 默认别名 |
| :--- | :--- |
| `coordinator` | `motor-coordinator` |
| `controller` | `motor-controller` |
| `kv_store` | `motor-kvs` |
| `kv_conductor` | `motor-kvc` |
| `render` | `motor-render` |

例如，把 KV 存储的别名改为 `kvs`：

```text
MOTOR_DISCOVERY_HOSTS_ALIAS=kv_store=kvs
```

未给出的角色保持默认别名。别名只能使用字母、数字、`.` 和 `-`，且不能以 `.` 或 `-` 开头；角色名不在上表中时，发现进程启动即报错退出。

> [!NOTE]
>
> - **别名必须在全部单元中保持一致**，否则各单元写入 `/etc/hosts` 的名字不同，无法互相找到。只能修改上表中五个角色的别名。`prefill`、`decode` 等引擎角色不使用别名，因为引擎之间直接按 Pod IP 通信（见附录 I.3）。
> - `MOTOR_DISCOVERY_REFRESH_INTERVAL`、`MOTOR_DISCOVERY_WAIT_TIMEOUT` 只影响本单元，各单元可以不同。`MOTOR_DISCOVERY_PORT` 必须全部单元一致。

以下环境变量由平台或安装脚本使用，**不要在单元配置中覆盖**：

| 环境变量 | 来源 | 说明 |
| :--- | :--- | :--- |
| `POD_IP` | ModelArts 平台注入 | 本单元的 Pod IP。发现进程和 `docker_deploy.py` 都用它确定自身地址 |
| `GLOBAL_RANK_TABLE_FILE_PATH` | ModelArts 平台注入 | RankTable 文件路径，默认 `/user/global/config/global_rank_table.json` |
| `CONFIG_PATH` | 探针命令中设置 | 仅供 `probe.py` 读取配置使用，不是发现进程的参数 |

---

### 附录 G 已知限制

| 限制 | 原因 | 影响 | 处理建议 |
| :--- | :--- | :--- | :--- |
| 同一角色只能有一个单元 | `/etc/hosts` 中一个名字只能对应一个地址 | 无法部署多套 KV 存储、多个 KV 调度或多个分词单元 | 保持 Coordinator + Controller 合并单元（或分开部署时的 Coordinator、Controller 两个单元）、`kv_store`、`kv_conductor`、`render` 的副本数为 1 |
| 推理单元暂不支持多副本 | ModelArts 多角色分离当前只支持通过增加单元实现多个 Prefill / Decode 实例 | 不能把单个 Prefill / Decode 单元的副本数设为大于 1 | 见 3.1 节「多实例部署」说明，为每个额外实例增加对应角色的推理单元 |
| 对端重启后存在短暂中断 | 旧连接可能仍指向旧地址，刷新 `/etc/hosts` 存在延迟（默认 10 秒） | 重启后的第一个请求可能失败一次 | 依赖 Motor 的心跳和重试机制，不需要人工介入 |
| 等待对端存在时间上限 | 默认 30 分钟，超过后进程退出 | 依赖的角色始终未出现时，单元会反复重启 | 通过 `MOTOR_DISCOVERY_WAIT_TIMEOUT` 调整，或检查 `--required` 是否列错 |
| `/etc/hosts` 只在容器内生效 | hosts 文件属于容器文件系统 | 单元内部只能用别名访问对端，别名在容器外无法解析 | 在容器内排查问题时，直接用 Pod IP 或别名均可 |
| 手动指定的对端地址不跟随更新 | 发现进程不覆盖命令行中已写的地址参数 | 手动写了 `--kv-store-ip 10.0.0.5` 时，KV 存储重启后本单元仍指向旧地址 | 不要手动写对端地址参数，交由发现进程补齐 |
| Coordinator 与 Controller 默认合并部署时共用地址 | 一个 Pod 一个 IP，两个角色共用一个地址 | 该单元重启时，Coordinator 与 Controller 同时中断 | 无需处理。重启完成后各实例以原实例名重新注册；也可按 3.2 节分开部署 |
| 不支持按 `group_id` 或单元编号推算地址 | 地址完全来自询问对端 | RankTable 顺序变化不影响本方案 | 无需处理 |
| 执行命令检查依赖 `python3` | 执行命令检查的命令都调用 `python3` | 镜像中没有 `python3` 时探针无法执行 | 使用镜像自带的 `python3` |
| `/etc/hosts` 是挂载点，只能原地写 | 容器里的 `/etc/hosts` 由平台 bind mount 进来 | `rename` 覆盖会报 `Device or resource busy` | 发现进程直接原地写，不做替换，见附录 I.5 |

---

### 附录 H 排障速查表

日志位置（容器内）：

| 内容 | 位置 |
| :--- | :--- |
| 发现进程 `ma_discover.py` 的输出 | 容器标准输出，在 ModelArts 页面的容器日志中查看 |
| `docker_deploy.py` 及 Motor 各组件的输出 | 容器标准输出，以及工作目录下 `log/` 中的日志文件 |
| 工作目录 | `/tmp/motor/examples/motor_workspace/<槽位>/`，槽位见下表 |

| 单元 | 槽位 |
| :--- | :--- |
| Coordinator / Controller | `ctrl` |
| KV 存储 | `kvs` |
| KV 调度 | `kvc` |
| 分词 | `render` |
| Prefill / Decode | 本单元的实例名，即 `role-<group_id>`，可在容器日志的「工作目录」一行中查看 |

| 现象 | 可能原因 | 处理方法 |
| :--- | :--- | :--- |
| 容器日志出现 `POD_IP is not set` | 平台没有注入 `POD_IP` | 确认使用的是 ModelArts「多角色分离」页面 |
| 容器日志出现 `No NIC owns POD_IP=...` | 拥有该 Pod IP 的网卡在本容器内不存在 | 在容器内执行 `ip addr`，确认存在地址等于 `POD_IP` 的网卡 |
| 容器日志出现 `cannot listen on discovery port 18000` | 18000 端口被占用 | 查找占用 18000 端口的进程，或为全部单元统一设置 `MOTOR_DISCOVERY_PORT` |
| 日志持续出现 `still waiting for ...`，最后出现 `timeout waiting for ...` | `--required` 中的角色没有出现 | 见本节末尾的超时排查表 |
| `docker_deploy.py` 报 `--kv-store-ip is required.` | 配置开启了池化，但 `kv_conductor` 单元的 `--required` 没写 `kv_store`（或没有 KV 存储单元） | 在 `kv_conductor` 单元的 `--required` 中补上 `kv_store`；或部署 KV 存储单元，或按 3.3 节关闭池化 |
| `docker_deploy.py` 报 `--kv-conductor-ip is required when KV Conductor is enabled` | 配置开启了 KV 调度，但 `kv_store` 单元的 `--required` 没写 `kv_conductor`（或没有 KV 调度单元） | 在 `kv_store` 单元的 `--required` 中补上 `kv_conductor`；或部署 KV 调度单元，或按 3.3 节关闭亲和 |
| `docker_deploy.py` 报 `--controller-ip is required.` 或 `--coordinator-ip is required.` | 本单元的 `--required` 没写对端的控制面角色，发现进程没有补对应地址参数 | 在该单元的 `--required` 中补上对端控制面角色：`prefill` / `decode` / `union` / `kv_store` / `kv_conductor` 单元写 `coordinator,controller`；分开部署时 Coordinator 单元写 `controller`、Controller 单元写 `coordinator`；`render` 单元不会出现该报错 |
| `docker_deploy.py` 报 `--render-ip is required when Render is enabled` | 配置开启了 Render，但没有分词单元 | 部署分词单元，或显式写 `render_config.enable: false` |
| 启动命令报 `--pod-ip is not accepted`、`--nic-name is not accepted` 或 `--instance-name is not accepted` | 启动命令中写了发现进程自动生成的参数 | 从启动命令中删除这些参数（见主文档 1.4 节） |
| 启动命令报 `No such file or directory`，路径含 `ma_discover.py` | 镜像内 `/tmp/motor/examples` 中没有 `deployer/MA_adapter/ma_discover.py` | 更新到包含该文件的 Motor 镜像，或按附录 D 重新制作镜像 |
| 探针一直失败，但容器日志显示 Motor 已经启动 | 探针命令或 `CONFIG_PATH` 有误 | 对照附录 A 检查探针命令，确认 `CONFIG_PATH=/usr/local/Ascend/Motor/conf` |
| 日志出现 `cannot update /etc/hosts: Device or resource busy` | `/etc/hosts` 被挂成只读，原地写也被拒绝 | 检查平台是否给该单元挂载了可写的 hosts，见附录 I.5 |
| 日志出现 `cannot update /etc/hosts: Permission denied` | 运行发现进程的用户对 `/etc/hosts` 没有写权限 | 确认容器的启动用户，或改用有写权限的用户运行 |

`timeout waiting for ...` 时，同一行日志中的 `discovered [...]` 列出的是已经找到的角色。按下表定位：

| 超时的单元 | 检查项 |
| :--- | :--- |
| Coordinator + Controller | KV 存储、KV 调度、分词三个单元是否已创建，且各自容器中的 `ma_discover.py` 是否已启动；分开部署时 Coordinator 还需确认 Controller 单元已启动 |
| Controller（分开部署时） | Coordinator 单元是否已启动 |
| Prefill / Decode | Coordinator + Controller 单元是否已启动（分开部署时为 Coordinator 和 Controller 两个单元）；`--required` 中是否列了已裁剪的角色 |
| KV 调度 | KV 存储单元、Coordinator + Controller 单元是否已创建并启动 |
| KV 存储 | KV 调度单元、Coordinator + Controller 单元是否已创建并启动 |
| 任何单元 | 本单元的 `--role` 是否填写正确。角色名写错时本单元启动即报错，其它单元会一直等不到它 |

> [!NOTE]
>
> 发现进程只在启动前的等待阶段打印 `still waiting for`。Motor 启动之后对端重启属于正常现象，不会打印这类日志。

---

### 附录 I 原理说明

#### I.1 每个单元启动时发生什么

```text
容器启动
   │
   └─ ① ma_discover.py      角色发现进程
         │
         ├─ 读取平台注入的 POD_IP，反查对应的网卡名
         ├─ 在 18000 端口对外应答「我是哪个角色」
         ├─ 读取 RankTable 拿到所有单元的 Pod IP，逐个询问它们承担的角色
         ├─ 把「角色 → Pod IP」写入 /etc/hosts 的托管块
         ├─ 等待 --required 中列出的角色全部就绪
         │
         └─ ② 拉起 docker_deploy.py --start（参数自动补齐）
               │
               └─ ③ Motor 进程（Coordinator / Controller / 引擎……）
                     运行期间，hosts-refresh 线程每 10 秒刷新一次 /etc/hosts
```

#### I.2 对端地址用固定名字，不用 Pod IP

发现进程为每个角色在 `/etc/hosts` 中维护一条固定别名：

| 角色 | `/etc/hosts` 别名 | 传给 `docker_deploy.py` 的参数 |
| :--- | :--- | :--- |
| `coordinator` | `motor-coordinator` | `--coordinator-ip motor-coordinator` |
| `controller` | `motor-controller` | `--controller-ip motor-controller` |
| `kv_store` | `motor-kvs` | `--kv-store-ip motor-kvs` |
| `kv_conductor` | `motor-kvc` | `--kv-conductor-ip motor-kvc` |
| `render` | `motor-render` | `--render-ip motor-render` |

`/etc/hosts` 中的托管块形如：

```text
# managed-by-ma-discover:begin
10.0.0.1  motor-controller
10.0.0.1  motor-coordinator
10.0.0.4  motor-kvc
10.0.0.3  motor-kvs
10.0.0.5  motor-render
# managed-by-ma-discover:end
```

默认 Coordinator 与 Controller 合并部署、共用一个单元 IP（见主文档 1.2 节），两条记录指向同一个 IP。如果选择分开部署，两者各占一个 IP：

```text
10.0.0.1  motor-controller
10.0.0.2  motor-coordinator
```

托管块之外的内容不会被改动。

`docker_deploy.py` 把这些名字原样写入启动脚本的环境变量（`COORDINATOR_SERVICE`、`CONTROLLER_SERVICE` 等）。Motor 各组件访问对端时按名字解析，因此对端换了 Pod IP，只要 hosts 被刷新，就能重新找到。

#### I.3 一个单元可以运行多个角色

发现进程询问对端时，对方返回的是**角色列表**而不是单个角色，因为一个 Pod 内可能同时运行多个 Motor 角色、它们共用该 Pod 的 IP。目前允许共用一个单元的只有 `coordinator` 和 `controller`：

```json
{"roles": ["coordinator", "controller"], "pod_ip": "10.0.0.1"}
```

收到这样的应答后，发现进程把 `coordinator` 和 `controller` 两个名字都指向 `10.0.0.1`。因此询问 `controller` 的单元能找到这个 Pod，询问 `coordinator` 的单元也能找到同一个 Pod，不需要任何合并角色的特判。

`--role` 因此支持逗号分隔的多个值，**每个值就是一个 Motor 角色**：

```bash
--role coordinator,controller     # 该单元同时运行 Coordinator 和 Controller
--role controller                 # 只运行 Controller
```

引擎角色（`prefill`/`decode`/`union`）和 `kv_store`/`kv_conductor`/`render` 必须各自独占一个单元。哪些组合可以共存由 `docker_deploy.py` 判定，发现进程只如实报告并原样透传 `--role`，不重复校验这条规则。

#### I.4 哪些地址不能用名字

| 地址 | 取值方式 | 原因 |
| :--- | :--- | :--- |
| 自身 Pod IP（`--pod-ip`） | 平台注入的 `POD_IP` | `docker_deploy.py` 要求它是真实 IPv4，且必须等于指定网卡上的地址。发现进程会自动填写 |
| 引擎实例之间的通信地址 | 由 Controller 下发 | 各实例向 Controller 注册的是自己的 `POD_IP`，Controller 按此地址下发连接信息 |

引擎实例之间的通信不经过上述别名，这是有意的设计：实例注册和心跳都按 Pod IP 进行比对，换成名字会导致注册失败。

#### I.5 hosts 的更新规则

发现进程在 Motor 运行期间持续刷新 `/etc/hosts`，规则如下：

| 情况 | 处理 |
| :--- | :--- |
| 某个 IP 出现在当前 RankTable 中并正常应答 | 记录或更新它的角色 |
| 某个 IP 在 RankTable 中，但本轮没有应答（例如正在重启） | 保留上一轮的记录，不删除 |
| 某个 IP 从 RankTable 中消失 | 删除对应条目 |
| 本单元自己的条目 | 始终保留 |

「没有应答」不等于「已下线」：对端重启时，新 Pod 可能已经进入 RankTable，但它的发现进程还没启动。此时若删除条目，依赖它的单元会解析失败。因此只有从 RankTable 中消失的条目才会被删除。

##### 写入方式

容器内的 `/etc/hosts` 由平台以 bind mount 方式挂进来，**它是一个挂载点，不能被替换**：`rename` 作用在挂载点上会返回 `Device or resource busy`（`EBUSY`）。因此发现进程**直接原地写**这个文件，保留挂载点和 inode 不变：

```text
open("/etc/hosts", "w")  →  写入托管块
```

没有采用「写临时文件再 rename 覆盖」的原子写法：那种写法在普通文件上更安全，但在这个文件上一定会失败。原地写不具备原子性，不过托管块只有几行、写入很快，且同一时刻只有本进程在写这个文件。

托管块靠两个标记行识别，与路径、IP 都无关。扫描时**先确认 `begin` 之后能找到配对的 `end`**，只有两者都存在时才丢弃这一段；如果只有 `begin` 而没有 `end`（例如有人手工改过，或上一次写入被中断），就保留文件全部内容、在末尾追加一个新的完整托管块，同时打印一条告警。这样处理的原因是：若把 `begin` 之后的全部内容都当作托管块丢掉，会连带删掉平台自己写入的条目（Pod 主机名等），而那个条目一旦丢失，容器内的本地解析就会出问题。下一轮刷新时配对恢复正常，告警也随之消失。

托管块之外的内容原样保留（见附录 B）。如果 `/etc/hosts` 被挂成**只读**，写入会失败，此时日志是 `cannot update /etc/hosts: ...`，需要检查平台是否给该单元挂载了可写的 hosts。
