# ModelArts 部署 MindIE Motor PD 分离服务指南

本文档只保留最简部署步骤：按「进入部署页面 → 规划推理单元 → 准备 OBS 目录与配置 → 启动命令 → 部署管理配置」依次完成即可。适用范围、可选配置、健康检查、部署验证、排障与原理说明见[详细说明与参考](./modelarts_role_discovery_pd_deployment_details.md)。

---

## 1. 部署步骤

### 1.1 进入部署页面

1. 在 ModelArts 左侧导航选择 **「模型推理」→「在线推理」**，点击右上角 **「部署」**：

   ![在线推理 → 服务列表，点击右上角「部署」](./imgs/modelarts_entry.png)

2. 步骤 1 **「服务信息」**：填写服务名称，服务类型选择「其他」，服务接入方式和认证方式按实际需要选择；服务协议（HTTP/HTTPS）由用户自行选择，须与 1.3 节 `user_config.json` 中的 `motor_deploy_config.tls_config.infer_tls_config` 保持一致。填写完成后点击右下角 **「下一步」**：

   ![步骤 1 服务信息：填写后点击右下角「下一步」](./imgs/modelarts_step1_service.png)

3. 步骤 2 **「部署配置」**：填写部署名称，资源池类型选择实际资源池并填写相关资源信息（图中红字处），部署副本数保持 `1`；模型配置按实际情况选择。继续向下滚动到 **「单元配置」**，按 1.2 节配置：

   ![步骤 2 部署配置：选择资源池并填写资源信息；向下滚动到「单元配置」](./imgs/modelarts_step2_deploy.png)

> [!NOTE]
> 单元配置完成后，页面下方还有「部署管理配置」（见 1.5 节），完成启动命令配置后记得填写并点击「确认部署」。健康检查不是必须配置的（见详细说明）。

### 1.2 规划推理单元

在步骤 2 页面下方的 **「单元配置」** 中选择 **「多角色分离」**，按下表配置 **6 个单元**；如果是 **2P2D**，再按表增加 `Prefill1`、`Decode1` 两个单元（共 8 个单元）。**第一个单元必须是 Coordinator + Controller**（1.5 节的部署探测使用它的 `1025` 端口），其余单元顺序没有要求。

| 推理单元 | Motor 角色 | 规格类型 | 副本数 | 关键说明 |
| :--- | :--- | :--- | :--- | :--- |
| Coordinator + Controller | `coordinator,controller` | CPU | `1` | 合并部署，两个角色共用该单元 IP；对外暴露 `1025`，管理端口 `2026`/`2027` |
| Prefill | `prefill` | 昇腾 NPU | `1` | 单副本资源实例数对应 `single_p_instance_pod_num` |
| Decode | `decode` | 昇腾 NPU | `1` | 单副本资源实例数对应 `single_d_instance_pod_num` |
| KV 调度 | `kv_conductor` | CPU（建议 ≥8C/16Gi） | `1` | HTTP `13333`；只维护索引，不搬运 KV 数据 |
| KV 存储 | `kv_store` | CPU（规格可小） | `1` | `50088`/`50089`/`50090`；只持有 KV 块元数据，KV 数据在引擎侧 |
| 分词 | `render` | CPU（4C/8Gi 起，上限 16C/32Gi） | `1` | HTTP `8100`；纯 CPU 分词服务，不占 NPU |
| Prefill1 | `prefill` | 昇腾 NPU | `1` | **仅 2P2D 部署需要**；规格与启动命令同 Prefill 单元 |
| Decode1 | `decode` | 昇腾 NPU | `1` | **仅 2P2D 部署需要**；规格与启动命令同 Decode 单元 |

![ModelArts 单元配置示例：多角色分离（图中为 2P2D 的 8 个单元，默认 1P1D 只需配置前 6 个单元）](./imgs/modelarts_unit_config.png)

所有单元的**副本数均填 `1`**。`user_config.json` 中的 `p_instances_num` / `d_instances_num` 按 Prefill / Decode 的**实例总数**填写（1P1D 填 `1`，2P2D 填 `2`）；`single_p_instance_pod_num` / `single_d_instance_pod_num` 为每个实例包含的 Pod 数（单机单 Pod 填 `1`）。

### 1.3 准备镜像、OBS 目录与配置

> [!NOTE]
> 各单元使用的镜像必须已自带 MindIE Motor：可直接下载官方完整镜像，或基于已有镜像按[基于已有镜像安装 MindIE Motor](../../maintenance/build_motor_image_from_vllm_ascend.md)制作镜像。判断条件：镜像内 `python3 -c "import motor"` 可用，且 `/tmp/motor/examples/deployer/MA_adapter/ma_discover.py`（以及 `probe.py`、`docker_deploy.py`）已存在。

**上传并选择镜像**

本文以「自定义镜像 → 容器镜像服务 SWR」为例：

1. 登录华为云控制台，搜索并进入「容器镜像服务 SWR」，将准备好的镜像上传到 SWR。

   ![华为云控制台中搜索并进入「容器镜像服务 SWR」](./imgs/modelarts_swr_service.png)

2. 在 ModelArts 单元配置的「镜像类型」中选择「自定义镜像」，在弹出的「选择镜像」窗口中选择「容器镜像服务 SWR」和已上传的镜像；如果列表为空，按页面提示先前往 SWR 上传镜像。

   ![ModelArts 单元配置中选择「自定义镜像」，并在「选择镜像」窗口选择「容器镜像服务 SWR」](./imgs/modelarts_custom_image_swr.png)

在 OBS 中准备以下目录结构，并在各单元的「文件存储挂载」中将其挂载到容器内（只读即可，挂载路径可以自定义）。下文以挂载到 `/mnt/obs/motor`、配置位于 `/mnt/obs/motor/config` 为例；如果挂载到其它路径（例如把存放 `user_config.json`、`env.json` 的 OBS 目录直接挂载到 `/mnt/obs/motor/config`），只要启动命令中的 `--config_dir` 指向实际配置目录即可。模型权重目录由用户单独挂载（不在此目录下），`weight_mount_path` 与引擎 `model` 按实际挂载路径填写：

```text
/mnt/obs/motor/                     # 示例：OBS 目录挂载到容器内的路径
└── config/                         # Motor 配置（含 user_config.json、env.json）
    ├── user_config.json
    └── env.json
```

![文件存储挂载示例：存储类型选择「对象存储 OBS - 对象桶」，存储地址填写 user_config.json 和 env.json 所在的 OBS 目录，挂载路径可填 `/mnt/obs/motor/config`（挂载路径可自定义，与启动命令 `--config_dir` 一致即可）](./imgs/modelarts_obs_mount.png)

`user_config.json` 和 `env.json` 的来源：选择与模型及机型匹配的仓库典配目录 `model_configs/vllm/models/<模型>/<机型>/`，将其中的 `user_config.json` 与 `env.json` 一并复制到 OBS 的 `config/` 目录（挂载后为 `/mnt/obs/motor/config/`）。常用模型的典配入口见[常用模型配置](../README.md#常用模型)；没有对应典配时，参考 [MindIE Motor 配置自动生成指导](../../../../../model_configs/vllm/models/README.md) 生成 `user_config.json` 与 `env.json`。

以所选典配的 `user_config.json` 为基线修改，确认以下片段（合并进典配，不要整体替换）：

```json
{
  "motor_deploy_config": {
    "image_name": "<镜像名>",
    "hardware_type": "<机型，例如 800I_A3>",
    "weight_mount_path": "<模型权重挂载目录>",
    "deploy_mode": "infer_service_set"
  },

  "motor_coordinator_config": {
    "scheduler_config": { "prefill_scheduler_type": "kv_cache_affinity" },
    "render_config": { "enable": true }
  },

  "kv_cache_store_config": { "backend": "memcache", "local_service_mode": "standalone" },

  "kv_conductor_config": { "http_server_port": 13333, "block_size": 128 }
}
```

| 配置项 | 说明 |
| :--- | :--- |
| `weight_mount_path` 与引擎 `model` | 按用户实际单独挂载的模型权重目录填写（例如 `/mnt/weight/<模型目录>`）；`weight_mount_path` 与 Prefill / Decode 的 `engine_config.model` 必须填同一路径 |
| `render_config.enable` | 必须显式写在 `motor_coordinator_config` 下，写在顶层不生效。不部署 `render` 单元时必须显式写 `false` |
| `kv_conductor_config.http_server_port` | KV 调度的启用开关，必须显式填写 |
| `kv_conductor_config.block_size` | 必须与引擎的 `block-size` 一致 |
| `kv-events-config` | 只需配置在 Prefill 段 |
| P/D 的 `served_model_name` | 两者必须完全一致，否则 Render 启动失败 |
| `controller_api_port` / `observability_api_port` | **不需要填写**。未填写时 `docker_deploy.py` 会自动填为 `2026`/`2027` |

### 1.4 启动命令

在对应单元的 **「启动命令」** 栏中复制填入下面对应的一条完整命令（镜像需已自带 MindIE Motor，要求见 1.3 节）。命令中的 `/mnt/obs/motor/config` 按 1.3 节实际挂载路径替换。

![在单元配置中展开对应单元，将命令填入「启动命令」栏（图中为 Coordinator + Controller 单元示例）](./imgs/modelarts_unit_command.png)

**Coordinator + Controller 单元**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role coordinator,controller --required kv_store,kv_conductor,render
```

**Prefill 单元**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role prefill --required coordinator,controller,kv_store,kv_conductor
```

**Decode 单元**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role decode --required coordinator,controller,kv_store,kv_conductor
```

**KV 调度单元（`kv_conductor`）**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role kv_conductor --required coordinator,controller,kv_store
```

**KV 存储单元（`kv_store`）**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role kv_store --required coordinator,controller,kv_conductor
```

**分词单元（`render`）**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role render
```

**PD 混部单元（可选，`union`）**

```bash
exec python3 /tmp/motor/examples/deployer/MA_adapter/ma_discover.py --config_dir /mnt/obs/motor/config --role union --required coordinator,controller,kv_store,kv_conductor
```

> [!NOTE]
>
> - **不要写** `--start`（会自动添加，写了会被去掉）、`--pod-ip`、`--nic-name`、`--instance-name`（由发现进程自动生成，写了报错退出）。
> - 2P2D 新增的 Prefill1 / Decode1 单元复制 Prefill / Decode 单元的命令即可。
> - `--required` 中每个角色对应一个地址参数，发现进程只补 `--required` 里列出的角色，少写一个就缺一个参数：除本单元自身角色外，`coordinator`、`controller` 对每个单元都必须写（分词单元除外，`render` 单元无需 `--required`；合并部署时两者同属一个单元，但 `docker_deploy.py` 对 `--coordinator-ip` 和 `--controller-ip` 分别做非空校验）；开启 KV 调度时 `kv_store` 单元必须写 `kv_conductor`，开启池化时 `kv_conductor` 单元必须写 `kv_store`。
> - 其它参数与依赖规则见[详细说明](./modelarts_role_discovery_pd_deployment_details.md)。

### 1.5 部署管理配置

在页面底部的 **「部署管理配置」** 中填写：

- **容器协议**：`HTTP` 或 `HTTPS`，须与 `motor_deploy_config.tls_config.infer_tls_config` 一致。
- **容器端口**：`1025`（Coordinator 对外推理端口，即第一个单元 Coordinator + Controller 的端口）。
- **部署超时时间**：建议 `10` 分钟。平台只探测第一个角色单元（Coordinator + Controller）的端口，该端口可用即视为部署完成，因此不需要覆盖「等待对端 + 权重加载」的完整时长。

![部署管理配置中的端口设置示例：主端口容器内监听端口 1025，协议类型 HTTP](./imgs/modelarts_deploy_port.png)

点击 **「确认部署」**。健康检查不是必须配置的，可按[详细说明](./modelarts_role_discovery_pd_deployment_details.md)按需配置；部署完成后按详细说明验证。
