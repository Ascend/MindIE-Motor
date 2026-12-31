# user_config.json配置文件全量参数说明

本文档详细说明user_config.json配置文件中Controller、Coordinator等组件的全量可配置项，其结构与`examples/features/config_sample.json`结构一一对应。
部署时，系统会将user_config.json中对应模块合并至组件运行时配置，未配置的字段采用代码默认值，显式用户配置覆盖默认值。只有[配置参数热更新说明](update_config_whitelist.md)中的配置支持运行时更新；静态候选地址、目标端口和 ETCD 连接配置修改后需重启对应进程。配置文件位于`model_configs/`目录下（如：`model_configs/vllm/user_config.json`），请根据实际使用的引擎类型和模型选择对应配置。

## motor_deploy_config

motor_deploy_config字段包含部署与资源配置，供部署工具和相关运行组件读取。K8s 部署工具使用其中的配置生成资源、注入环境变量；Docker 候选探测配置的读取方式见[服务发现配置](#service-discovery-config)。其配置样例如下所示：

```json
"motor_deploy_config": {
  "deploy_mode": "infer_service_set",
  "p_instances_num": 1,
  "d_instances_num": 1,
  "single_p_instance_pod_num": 1,
  "single_d_instance_pod_num": 1,
  "p_pod_npu_num": 16,
  "d_pod_npu_num": 16,
  "image_name": "",
  "job_id": "mindie-motor",
  "hardware_type": "800I_A3",
  "weight_mount_path": "/mnt/weight/",
  "tls_config": { ...
  }
}
```

**表1** motor_deploy_config字段参数说明

| 配置项 | 类型 | 说明 |
|--------|------|------|
| deploy_mode | string | 部署模式。可配置为`infer_service_set`、`multi_deployment`、`single_container`或`rbg`；默认值为`infer_service_set`。配置为`rbg`时使用RoleBasedGroup作为部署后端，并启用`rbg_config`。不能通过`--update_config`或`--update_instance_num`切换已部署服务的部署模式。|
| p_instances_num | int | P实例个数。InferServiceSet / multi_deployment取值范围为[1,16]；RBG初次部署允许为0，手动扩缩容后至少为1。 |
| d_instances_num | int | D实例个数。InferServiceSet / multi_deployment取值范围为[1,16]；RBG初次部署允许为0，手动扩缩容可缩容到0。 |
| single_p_instance_pod_num | int | 单个P实例对应的Pod数，取值范围：大于等于1。 |
| single_d_instance_pod_num | int | 单个D实例对应的Pod数，取值范围：大于等于1。 |
| p_pod_npu_num | int | 单个P实例Pod占用的NPU卡数，每个Pod最大为16卡。 |
| d_pod_npu_num | int | 单个D实例Pod占用的NPU卡数，每个Pod最大为16卡。 |
| image_name | string | 默认推理镜像（需包含MindIE Motor与vLLM等运行环境）。Controller / Coordinator / Prefill / Decode 未单独配置 `image_name` 时使用此值。Docker与Kubernetes部署填写镜像名；**Slurm部署填写`.sif`镜像在各计算节点上的绝对路径**，不能填写Docker镜像名，见[Slurm服务部署](../deployment/slurm/service_deployment.md#镜像准备)。 |
| job_id | string | 部署任务名，同时作为K8s命名空间使用，例如"mindie-motor"。 |
| hardware_type | string | 硬件类型：<ul><li>Atlas 800I A2推理服务器：`800I_A2`</li><li>Atlas 800I A3超节点服务器：`800I_A3`</li><li>Ascend 950PR&950DT系列产品：`Ascend950`</li></ul> Atlas 800I A2推理服务器/Atlas 800I A3超节点服务器 的 `nodeSelector` 含 `accelerator: huawei-Ascend910` 与 `accelerator-type`（Atlas 800I A2推理服务器、Atlas 800I A3超节点服务器 的 accelerator 相同，须用 accelerator-type 区分产品形态）；Ascend 950PR&950DT系列产品 为 `accelerator: huawei-npu`，不带 accelerator-type。<br>**主备/容错场景建议必填**：未配置时默认按未知硬件处理，linkdown（CardNetworkUnhealthy）故障会按 legacy 行为存储并可能压制 ENGINE_DEAD 故障、阻塞引擎重启；配置为非 Atlas 800I A2推理服务器（如 800I_A3）后，链路误报将作为噪声被忽略，不再影响容错决策。 |
| auto_gen_hccl_root_info | boolean | 仅适用于 `hardware_type` 为 `Ascend950` 的场景。缺省或为 `false` 时，用户需在宿主机上提前准备 `/etc/hccl_rootinfo.json` 文件，Deployer 会将该文件挂载至推理实例容器内。为 `true` 时，该文件由推理实例容器内的 CANN 运行时自动生成，无需从宿主机挂载。A5 典配中已将此配置项设置为 `true`。若当前 CANN 版本不支持自动生成该文件，请将此配置项设置为 `false`。 |
| weight_mount_path | string | 宿主机上模型权重挂载路径，容器内 `model` 路径需与此挂载路径一致，例如 `"/mnt/weight/"`。使用标准 deployer 时，该路径会同时挂载到 P/D（或 Union）引擎和 Coordinator；开启 `context_budget_mode: "on"` 后，Coordinator 也必须能够读取 `engine_config.model` 中的 tokenizer 文件。该字段使用 `hostPath`，因此 Coordinator 可能调度到的节点均需存在该路径，或通过 `coordinator_node_selector` 限制其调度范围。 |
| tls_config | object | 可选；TLS相关配置，包含mgmt_tls_config、infer_tls_config、etcd_tls_config、grpc_tls_config和observability_tls_config五类。 |
| rbg_config | object | 仅当`deploy_mode`为`rbg`时生效的RoleBasedGroup配置，子字段见下表。|
| service_discovery_config | object | 可选；Docker-only 调用方的静态候选与周期探针配置。默认不启用任何目标探测，详见下节。 |

当`deploy_mode`配置为`rbg`时，deployer使用`workloads.x-k8s.io/v1alpha2`的RoleBasedGroup作为部署后端。RBG控制器、CRD、Volcano等前置安装要求及完整限制参见[RBG部署说明](../../../../examples/deployer/lib/rbg/README.md)。`motor_deploy_config.rbg_config`主要字段配置示例如下：

```json
"motor_deploy_config": {
  "deploy_mode": "rbg",
  "rbg_config": {
    "name": "vllm",
    "logical_service_name": "vllm",
    "gang_scheduling": true,
    "scheduler_name": "volcano",
    "restart_policy_by_role": {
      "prefill": "RecreateRoleInstanceOnPodRestart",
      "decode": "RecreateRoleInstanceOnPodRestart"
    }
  }
}
```

`rbg_config`支持以下主要字段：

| 配置项 | 类型 | 说明 |
|--------|------|------|
| name | string | RoleBasedGroup名称，用作Pod名前缀、RBG原生Headless Service前缀和`rbg.workloads.x-k8s.io/group-name`标签值。未配置时使用`logical_service_name`；两者均未配置时最终使用`vllm`。必须是长度不超过63个字符的DNS label。|
| logical_service_name | string | 业务Service名称中缀，默认值为`vllm`；必须是长度不超过63个字符的DNS label。|
| gang_scheduling | bool | 是否启用组级Gang Scheduling，首次部署默认值为`true`。启用时必须使用Volcano；所有启用Role须使用相同scheduler和每实例硬件调度策略，且不能配置Role依赖。|
| scheduler_name | string | 写入Pod模板的`schedulerName`，首次部署默认值为`volcano`。启用Gang Scheduling时必须为`volcano`；关闭Gang Scheduling且未使用昇腾硬件调度注解时可配置为`default-scheduler`。|
| restart_policy_by_role | object | 按引擎Role配置Pod重启后的实例处理策略，键使用完整Role名称（如`prefill`、`decode`），值支持`None`和`RecreateRoleInstanceOnPodRestart`。通常默认为后者；满足DP降级条件的Decode/Union默认且只能使用`None`。|
| coordinated_policy | object | 可选的跨Role协调扩缩容/滚动更新策略，对应`CoordinatedPolicy.spec.policies`。省略时生成默认的`engine-scaling`规则；该字段不等同于顶层的HPA自动扩缩容配置`scaling_policy`。|

RBG当前不支持选择超节点亲和调度策略。Prefill、Decode和Encode角色可分别通过`prefill_node_selector`、`decode_node_selector`和`encode_node_selector`选择目标节点；Union角色可通过`motor_deploy_config.hybrid_node_selector`配置自定义`nodeSelector`。

RBG模式下，`p_instances_num`、`d_instances_num`、`e_instances_num`和`hybrid_instances_num`分别映射为Prefill、Decode、Encode和Union Role的`replicas`；对应的`single_*_instance_pod_num`表示每个RoleInstance包含的Pod数量。初次部署允许副本数为0；手动扩缩容时仅Decode可缩容到0。

HPA自动扩缩容通过`user_config.json`顶层的`scaling_policy`配置；跨Role协调策略通过`rbg_config.coordinated_policy`配置。完整配置和部署示例参见[PD混部部署（RBG 部署说明）](../../../../examples/deployer/lib/rbg/README.md#按硬件场景配置部署与验证)、[vLLM PD分离部署（RBG 部署说明）](../../../../examples/deployer/lib/rbg/README.md#按硬件场景配置部署与验证)、[SGLang PD分离部署（RBG 部署说明）](../../../../examples/deployer/lib/rbg/README.md#按硬件场景配置部署与验证)和[自动弹性扩缩容](../features/scaling_deployment/auto_scaling.md#rbg自动扩缩容)。

### 服务发现配置<a id="service-discovery-config"></a>

配置路径为 `motor_deploy_config.service_discovery_config`，由 Docker-only 调用方在启动时加载，修改后需重启对应进程。省略整个对象或保留 `"probe_ips": {}` 时，各目标沿用原访问方式；填写某个目标的非空列表，只为该目标启用探测。此配置不创建副本、不自动开启组件主备，也不要求调用方连接 ETCD。

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| probe_ips | object | `{}` | 只支持 `controller`、`coordinator` 两个目标。两目标独立配置，未填写的目标保持原访问方式。 |
| probe_ips.controller | array[string] | 未配置 | Controller 候选 IP。填写时必须是非空、不重复的 IP 列表；一个 IP 也启用探测。 |
| probe_ips.coordinator | array[string] | 未配置 | Coordinator 候选 IP；列表规则同上。候选包括主、备实例。 |
| probe_interval_seconds | number | `2.0` | 同一成员一次探测完成后，到下一次探测的间隔，单位秒。 |
| probe_timeout_seconds | number | `1.0` | HTTP 连接和读取等待超时，单位秒；不是整个响应的总时限。 |
| max_staleness_seconds | number | `6.0` | 探测结果允许使用的最长时间，单位秒，从该次探测发起时计算；过期结果不参与选址。 |

三个时间参数均须为有限正数。候选只接受 IP，不接受域名、URL、端口后缀、未指定地址或组播地址；IPv6 使用不带方括号的 IP 字面量。跨宿主机部署应填写调用方可达的宿主机 IP。没有可用候选时，调用方走原错误处理，不回退到固定地址或列表首项。

候选成员共享对应组件的端口。以下字段均从**调用方本地的同一份 user_config.json**读取，不读取其他机器或对端容器的配置文件：

| 启用的候选 | 必须显式配置的字段 | 约束 |
| --- | --- | --- |
| Controller | `motor_controller_config.api_config.controller_api_port` | 所有 Controller 候选使用同一端口，范围 `1–65535`。 |
| Coordinator | `motor_coordinator_config.api_config.coordinator_api_mgmt_port` | 所有 Coordinator 候选使用同一管理端口，范围 `1–65535`；并显式设置 `motor_coordinator_config.port_allocator_config.enable=false`。 |
| Coordinator，且 Controller 开启指标代理 | `motor_coordinator_config.api_config.coordinator_obs_port` | 当 `motor_controller_config.observability_config.observability_enable=true` 时必填；各候选使用同一观测端口。 |

启用探测后，端口不能依赖代码默认值；部署者应保证监听端口、对外端口与调用方配置一致。Controller 与 Coordinator 可以使用不同端口。同节点部署时，监听端口冲突由部署者处理。推理端口仍按原配置管理，不由本配置为外部推理客户端选址。

CLI 候选参数、输入互斥规则及部署步骤见 [Docker 主备部署指南](../deployment/docker/ha.md)。

## Controller / Coordinator 共用的 ETCD 配置规则<a id="etcd-addresses"></a>

连接地址分别配置在两个组件下，TLS 开关和客户端证书共用部署配置。字段归属如下：

| 配置路径 | 内容 | 生效方式 |
| --- | --- | --- |
| `motor_controller_config.etcd_config` | Controller 的 ETCD 地址、端口及服务器身份 | 启动时加载，修改后重启 Controller |
| `motor_coordinator_config.etcd_config` | Coordinator 的 ETCD 地址、端口及服务器身份 | 启动时加载，修改后重启 Coordinator |
| `motor_deploy_config.tls_config.etcd_tls_config` | 两组件共用的 TLS 开关、CA、客户端证书和私钥路径 | 连接协议及证书路径变更后重启相关组件 |

两个组件的 `etcd_config` 遵循同一套规则：

- 新配置使用非空 `etcd_hosts` 数组。只有一个元素时，可填写域名或 IP；多个元素时必须是同一地址族的静态 IP。单地址和多地址均可使用明文或 TLS。
- 兼容旧 `etcd_host` 字符串，加载时转换为单元素列表。同时填写两字段时，只允许 `etcd_hosts` 与 `[etcd_host]` 完全一致，否则报错；建议选择一个字段填写。
- `etcd_port` 对所有地址共用。地址中不带协议和端口；IPv6 可使用带或不带方括号的 IP 字面量。不同 ETCD 地址必须属于同一 ETCD 集群。
- 默认地址为 `["etcd.default.svc.cluster.local"]`，默认端口为 `2379`。静态列表在启动时加载，修改后需重启对应组件。

TLS 开关位于 `motor_deploy_config.tls_config.etcd_tls_config.enable_tls`，与组件管理 API TLS、主备开关和候选探针配置独立。按服务端配置需要开启；关闭时使用明文，无需填写证书、私钥或 `etcd_tls_server_name`，也无需挂载证书文件；开启主备仍按原规则自动启用 ETCD 持久化。

开启 TLS 时，使用同一 `etcd_tls_config` 中的 `ca_file`、`cert_file`、`key_file` 指定 CA、客户端证书和匹配的无密码 PEM 私钥；这些都是容器内路径。ETCD 客户端不使用 `passwd_file` 解密私钥。文件由部署挂载，配置路径不会触发自动挂载。

`etcd_tls_server_name` 位于各组件的 `etcd_config`，默认 `""`。多 IP 开启 TLS 时必须填写一个共同 DNS SAN 名称，例如 `motor-etcd.internal`；ETCD 每个成员的独立服务器证书都须包含该名称，并通过配置 CA 的校验。连接仍使用 IP，该名称只用于 TLS 身份校验，无需 DNS 解析或修改 ETCD `--name`。单地址未填此字段时保留原校验行为，K8s 旧配置无需修改。

ETCD 服务端须与客户端的协议和认证配置匹配。服务端接入要求、客户端文件准备及挂载步骤见 [Docker 主备部署指南](../deployment/docker/ha.md#etcd-mtls)。

## 组件级Kubernetes Labels和Annotations<a id="additional-labels-annotations"></a>

以下组件配置支持在顶层通过 `additional_labels` 和 `additional_annotations` 为生成的Kubernetes资源添加自定义元数据：

| 组件配置 | 生效组件 |
|----------|----------|
| motor_controller_config | Controller |
| motor_coordinator_config | Coordinator |
| motor_engine_prefill_config | Prefill Engine |
| motor_engine_decode_config | Decode Engine |
| motor_engine_encode_config | Encode Engine |
| motor_engine_union_config | Union Engine |
| kv_cache_store_config | KV Cache Store |
| kv_conductor_config | KV Conductor |
| mf_store_config | MF Store |

配置示例如下所示：

```json
"motor_controller_config": {
  "additional_annotations": {
    "motor-component": "controller"
  },
  "additional_labels": {
    "motor-component": "controller"
  }
}
```

| 配置项 | 类型 | 说明 |
|--------|------|------|
| additional_annotations | object | 可选；需要添加到组件工作负载及其Pod模板 `metadata.annotations` 的键值对，默认不添加。自定义键与模板中已有键同名时，以此处配置的值为准。键和值需符合Kubernetes Annotation规范。 |
| additional_labels | object | 可选；需要添加到组件工作负载及其Pod模板 `metadata.labels` 的键值对，默认不添加。除部署器保留标签外，自定义键与模板中已有键同名时，以此处配置的值为准。键和值需符合Kubernetes Label规范。 |

上述字段仅修改工作负载及其Pod模板的元数据，不修改对应Service等其他资源。`single_container` 部署模式下，各组件共享同一个工作负载，自定义元数据通过 `motor_coordinator_config` 配置。

>[!NOTE] 说明
>
>`app` 是部署器保留标签，不能通过 `additional_labels` 配置，部署主流程会在生成资源前拒绝此类配置。请勿覆盖其他由部署器生成的组件标识、工作负载选择器等系统Labels；本功能不会同步修改 `spec.selector`，覆盖此类Labels可能导致工作负载无法创建或无法匹配Pod。

## 组件级模板覆盖（templateSpec）<a id="template-spec"></a>

以下组件配置支持在顶层通过 `template_spec`（兼容 `templateSpec` 写法，`template_spec` 优先）对该角色默认工作负载做任意覆盖：

| 组件配置 | 生效组件 | multi_deployment 模式 | infer_service_set 模式 |
|----------|----------|----------------------|------------------------|
| motor_controller_config | Controller | Deployment | InferServiceSet controller 角色 |
| motor_coordinator_config | Coordinator | Deployment | InferServiceSet coordinator 角色 |
| motor_engine_prefill_config | Prefill Engine | Deployment | InferServiceSet prefill 角色 |
| motor_engine_decode_config | Decode Engine | Deployment | InferServiceSet decode 角色 |
| motor_engine_encode_config | Encode Engine | Deployment | InferServiceSet encode 角色 |
| motor_engine_union_config | Union Engine | Deployment | InferServiceSet union 角色 |
| kv_cache_store_config | KV Cache Store | Deployment | InferServiceSet kv-cache-store 角色 |
| kv_conductor_config | KV Conductor | Deployment | InferServiceSet kv-conductor 角色 |
| mf_store_config | MF Store | Deployment | 不适用 |

配置示例如下所示：

```json
"motor_engine_prefill_config": {
  "template_spec": {
    "metadata": {
      "labels": {
        "custom-label": "prefill"
      }
    },
    "spec": {
      "template": {
        "spec": {
          "terminationGracePeriodSeconds": 120
        }
      }
    }
  }
}
```

| 配置项 | 类型 | 说明 |
|--------|------|------|
| template_spec | object | 可选；角色工作负载的覆盖片段。`multi_deployment` 模式下与 Deployment 结构相同，从顶层字段（`metadata`、`spec` 等）开始；`infer_service_set` 模式下与 InferServiceSet 角色对象结构相同，从角色顶层字段（`spec`、`services` 等）开始。字段无需全部定义，合并规则：字典字段递归合并覆盖模板值；元素全为对象的列表（如 `containers`、`tolerations`）按索引递归合并，覆盖元素中未提到的字段保留模板值，覆盖列表更长时多余元素追加；其余类型（标量列表、混合列表、空列表等）整体替换；未定义的字段保持模板原值。兼容 `templateSpec` 写法，两者同时存在时以 `template_spec` 为准。 |

1. 零散定义的组件字段（如 `image_name`、`additional_labels` 等）；
2. `template_spec`；
3. 默认模板，即部署器生成的镜像、环境变量、调度约束等字段始终以零散字段为准，`template_spec` 不会覆盖它们。

>[!NOTE] 说明
>
>`multi_deployment` 模式下 `template_spec` 仅作用于角色的工作负载（Deployment）文档，不修改模板中已有的 Service、RBAC 等其他资源；`infer_service_set` 模式下作用于 InferServiceSet 中的对应角色对象，不要覆盖角色的 `name`。`single_container` 部署模式下暂不支持该字段。

**api_config 和 template_spec 的 Service 端口配置优先级说明**

Controller 和 Coordinator 的 Service 端口请统一在 `api_config` 中配置：

- Controller：`controller_api_port`、`observability_api_port`
- Coordinator：`coordinator_api_infer_port`、`coordinator_api_mgmt_port`、`coordinator_obs_port`

部署器生成 Service 时，会使用上述 `api_config` 端口值改写对应 Service 的 `port` 和 `targetPort`。如果在 `template_spec` 的 `services[].spec.ports[].port/targetPort` 中也写了这组端口，它只作为模板占位值；当 `api_config` 显式配置对应端口时，最终会被 `api_config` 覆盖。为避免同一组端口在两处维护造成混淆，不建议在 `template_spec` 中重复配置。

如果旧配置曾在 `template_spec.services[].spec.ports` 中修改过端口，请删除重复的 `port/targetPort`，改到 `api_config` 中配置；其他 Service 或工作负载定制可以继续保留在 `template_spec`。注意 `services` 列表按索引合并，迁移前请保留模板中的完整列表顺序。

例如，将 Coordinator 观测端口从模板默认 `1027` 改为 `2127`：

迁移前（在 `template_spec` 中覆盖端口）：

```json
{
  "motor_coordinator_config": {
    "template_spec": {
      "services": [
        {
          "name": "mindie-motor-coordinator-infer",
          "spec": {"ports": [{"port": 1025, "targetPort": 1025}]}
        },
        {
          "name": "mindie-motor-coordinator-mgmt",
          "spec": {"ports": [{"port": 1026, "targetPort": 1026}]}
        },
        {
          "name": "mindie-motor-coordinator-obs",
          "spec": {"ports": [{"port": 2127, "targetPort": 2127}]}
        }
      ]
    }
  }
}
```

迁移后（统一在 `api_config` 中配置）：

```json
{
  "motor_coordinator_config": {
    "api_config": {"coordinator_obs_port": 2127}
  }
}
```

## motor_controller_config

motor_controller_config字段配置样例如下所示：

```json
"motor_controller_config": {
  "logging_config": {
    "log_level": "INFO",
    "log_max_line_length": 8192,
    "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
    "log_date_format": "%m-%d %H:%M:%S",
    "host_log_dir": "/root/ascend/log",
    "log_rotation_size": 20,
    "log_rotation_count": 10,
    "log_compress": false,
    "log_compress_level": 6,
    "log_max_total_size": 200,
    "log_cleanup_interval": 1800,
    "third_party_log_levels": {
      "default": "WARNING"
    }
  },
  "api_config": {
    "controller_api_host": "127.0.0.1",
    "controller_api_dns": "mindie-motor-controller-service.mindie-motor.svc.cluster.local",
    "controller_api_port": 1026,
    "observability_api_port": 1027
  },
  "instance_config": {
    "instance_assemble_timeout": 600,
    "instance_assembler_check_interval": 30,
    "instance_assembler_cmd_send_interval": 30,
    "instance_manager_check_interval": 1,
    "instance_heartbeat_timeout": 10,
    "instance_expired_timeout": 1200,
    "send_cmd_retry_times": 3
  },
  "event_config": {
    "event_consumer_sleep_interval": 1.0,
    "coordinator_heartbeat_interval": 10.0
  },
  "fault_tolerance_config": {
    "enable_fault_tolerance": true,
    "strategy_center_check_interval": 10,
    "configmap_namespace": "kube-system",
    "configmap_prefix": "mindx-dl-deviceinfo-",
    "k8s_cert_path": "",
    "enable_scale_p2d": true,
    "enable_fast_recovery": false,
    "enable_hbm_uce_recovery": true,
    "enable_token_reinference": true,
    "enable_no_fault_code_recovery": true,
    "hbm_uce_clearance_timeout_sec": 60,
    "scale_p2d_d_instance_reinit_wait_timeout": 60,
    "instance_circuit_breaker_window": 0
  },
  "observability_config": {
    "observability_enable": false,
    "metrics_ttl": 5,
    "normalize_http_errors": true
  },
  "standby_config": {
    "enable_master_standby": false,
    "master_standby_check_interval": 5,
    "master_lock_ttl": 15,
    "master_lock_retry_interval": 5,
    "master_lock_max_failures": 3,
    "master_lock_key": "/controller/master_lock"
  },
  "etcd_config": {
    "etcd_host": "etcd.default.svc.cluster.local",
    "etcd_port": 2379,
    "etcd_timeout": 5,
    "etcd_lb_policy": "round_robin",
    "enable_etcd_persistence": false
  },
  "port_allocator_config": {
    "enable": true,
    "scan_range": 100,
    "probe_timeout_seconds": 0.5,
    "remote_check_timeout_seconds": 1.0,
    "bind_host": "0.0.0.0"
  },
  "precision_auto_recovery_enabled": false,
  "additional_annotations": {
    "motor-component": "controller"
  },
  "additional_labels": {
    "motor-component": "controller"
  }
}
```

**表2** motor_controller_config字段参数说明

| 配置项 | 类型 | 说明 |
|--------|------|------------------|
| **logging_config字段** |-|-|
| log_level | string | 日志级别，默认值：INFO。<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul>|
| log_max_line_length | int | 单条日志最大长度，超过则截断。默认值：8192。 |
| log_format | string | 日志格式模板，支持Python logging 占位符。默认值："(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s"。 |
| log_date_format | string | 日志日期格式，默认值："%m-%d %H:%M:%S"。 |
| host_log_dir | string | 日志存储路径，默认值："/root/ascend/log"。|
| log_rotation_size | int | 日志转储文件大小，默认值：20。|
| log_rotation_count | int | 日志转储文件个数，默认值：10。|
| log_compress |bool| 是否启用日志压缩，默认值：false。|
| log_compress_level |int| 日志压缩层级，默认值：6。|
| log_max_total_size |int| 日志文件总大小，单位：MB，默认值：200。|
| log_cleanup_interval |int| 日志清理间隔，单位：秒，默认值：1800。|
| third_party_log_levels | object | 第三方日志级别映射。键为第三方日志记录器名称，值可配置为`DEBUG`、`INFO`、`WARNING`或`ERROR`；`default`指定未单独配置的第三方日志记录器级别。默认值：`{"default": "WARNING"}`。例如：`{"default": "WARNING", "httpx": "ERROR"}`。|
| **api_config字段** |-|-|
| controller_api_host | string | Controller API监听地址（IP 或主机名），默认值：127.0.0.1（或Env.pod_ip）。 |
| controller_api_dns | string | Controller API域名，默认值："mindie-motor-controller-service.mindie-motor.svc.cluster.local"。|
| controller_api_port | int | Controller API端口，默认值：1026。 |
| observability_api_port | int | Controller可观测性API端口，默认值：1027。|
| **instance_config字段** |-|-|
| instance_assemble_timeout | int | 等待实例就绪的最长等待时间，单位：秒，默认值：600。 |
| instance_assembler_check_interval | int | 轮询实例组装状态的间隔，单位：秒，默认值：30。 |
| instance_assembler_cmd_send_interval | int | 向实例下发组装命令的间隔，单位：秒，默认值：30。 |
| instance_manager_check_interval | int | 实例状态巡检间隔，单位：秒，默认值：1。 |
| instance_heartbeat_timeout | int | 超过该时长未收到实例心跳则判定异常，单位：秒，默认值：10。 |
| instance_expired_timeout | int | 实例空闲超过该时长则被清理，单位：秒，默认值：1200。 |
| send_cmd_retry_times | int | 向实例下发命令失败时的重试次数，默认值：3。 |
| **event_config字段** |-|-|
| event_consumer_sleep_interval | float | 事件队列轮询间隔，即每次处理事件后的等待时间，单位：秒，默认值：1.0。 |
| coordinator_heartbeat_interval | float | Controller 与 Coordinator 间心跳上报间隔，单位：秒，默认值：10.0。 |
|<a id="fault_tolerance_config"></a>**fault_tolerance_config字段**|-|-|
| enable_kv_migration | bool | KV 池化迁移总开关。默认值：false。启用后按需开启重配置或主动缩容迁移。修改总开关后，重新部署 Controller 和引擎 Pod。 |
| enable_kv_migration_on_reconfiguration | bool | 整实例故障重配置前尝试迁移。默认值：false。需同时开启迁移总开关和故障容错。快恢或引擎 relaunch 成功时不会触发迁移。仍可读取旧字段 `enable_hw_evacuate_migration`。两个字段都配置时，以本字段为准。 |
| kv_migration_timeout_sec | int / float | 迁移预算，单位为秒。默认值：30秒。取值范围：[1,600]。重配置按实例计时，主动缩容按退出的 Pod 计时。启用主动缩容迁移时，修改预算后需重新生成并应用引擎工作负载，以更新 Pod 的退出宽限期。 |
| enable_fault_tolerance | bool | 是否启用 Motor Controller 故障自愈（高级 RAS），默认值：true。取值如下：<ul><li>true：启用</li><li>false：不启用</li></ul>该字段不等价于、也不会自动透传为 vLLM 开发分支的 `--enable-fault-tolerance`。 |
| strategy_center_check_interval | int | 策略中心轮询间隔，单位：秒，默认值：10。 |
| configmap_namespace |string|ConfigMap命名空间，默认值："kube-system"。|
| configmap_prefix |string|ConfigMap前缀，默认值："mindx-dl-deviceinfo-"。|
| k8s_cert_path |string|安全证书路径，默认为空。|
| enable_scale_p2d | bool | 是否启用ScaleP2D弹性扩缩容，默认值：true。取值如下：<ul><li>true：启用</li><li>false：不启用</li></ul> |
| enable_fast_recovery | bool | 快恢总开关，默认 false；开启后还需 enable_fault_tolerance 与相应分支开关。关闭时直接走常规恢复路径。 |
| enable_hbm_uce_recovery | bool | 默认 true。1801 + 软件 UNHEALTHY；单次 abort retry，独立清码，失败且清码成功转 relaunch，否则重配置。 |
| enable_token_reinference | bool | 默认 true。灵衢 0x00F1FEF5 / 0x08520003 + 软件 UNHEALTHY；复用无故障码快恢两轮及 relaunch 回退，不等待清码。 |
| enable_no_fault_code_recovery | bool | 默认 true。未命中 HBM/灵衢码且无严重硬件阻断的 UNHEALTHY；先无 abort，全 DP 明确失败后才携带 abort 再试一次；失败回退 relaunch。 |
| hbm_uce_clearance_timeout_sec | int | HBM 快恢之后独立等待所在节点全部设备 1801 清除的期限，默认 60 秒，引擎恢复失败也检查。 |
| recovery_round_timeout_sec | int | 每轮等待全部 DP HEALTHY 的超时，默认 120 秒，范围 10–3600。第一轮超时不补发第二轮；无故障码/token 转 relaunch，HBM 按清码结果回退。 |
| recovery_poll_interval_sec | float | 状态轮询间隔，默认 1 秒，范围 0.1–60。 |
| engine_relaunch_stability_sec | int | 无故障码/token relaunch 后连续 NORMAL 的观察窗口，默认 60 秒，范围 1–3600；窗口内复发转重配置。 |
| scale_p2d_d_instance_reinit_wait_timeout |int|ScaleP2D执行抢占前，等待D实例自恢复（重初始化）的最长时间，单位：秒，默认值：60。<br>等待期间若D实例恢复为initial/active，则不再执行ScaleP2D；超时后若D实例仍处于inactive等可抢占状态，则继续后续P实例选择流程。|
| enable_dp_scale_up | bool | DP 扩容开关，默认值：false。必须与缩容开关 `enable_dp_scale_down` 同时开启。两者都为 true 时，扩容接口 `/controller/fault_tolerance/recover` 才可用。|
| enable_dp_scale_down | bool | Controller 统一控制 DP 域缩容的开关，默认值：false。该开关同时适用于 Prefill 和 Decode 实例，不需要在 `motor_engine_prefill_config`、`motor_engine_decode_config` 中重复配置。既有 Controller 总开关 `enable_fault_tolerance` 默认为 true；若显式关闭，总 FT 流程（包括 DP 缩容）均不执行，但不会阻止 Controller 启动。该开关不会自动启用引擎侧 FT、external-lb、MC2 Mask、EP 或 EPLB。引擎能力不足时，FtGate 拒绝缩容并进入原故障恢复流程。<br>DP master 切换时，`engine_config.data-parallel-master-port` 作为 store 基础端口；NodeManager 按“基础端口 + 新 master 的全局 DP rank”生成本轮 `dp_store_port`。例如基础端口为 29500 时，DP1、DP2 成为 master 将分别使用 29501、29502，以避免同一 Pod 内连续切主复用仍被占用的监听端口。该端口仅在当前 master 被移除并发生 master 重选时使用；master 不变的缩容轮次不会重建 TCPStore。启用 DP 缩容时须预留 `[data-parallel-master-port, data-parallel-master-port + dp_size - 1]` 端口区间，配置加载阶段会校验该区间不超过 65535。|
| fault_collection_timeout_seconds | float | Controller 收集同一 DP 域引擎故障状态的超时时间，单位：秒，取值范围 `(0, 600]`，默认值：120.0。快恢和缩容共用此窗口，从首个 `UNHEALTHY` 或 `DEAD` 开始计时，后续上报不续期；状态到齐立即选策略，超时未收齐则重配置。UNHEALTHY 的快恢暂停新调度并保留在途请求，DEAD 走撤下实例流程，不再从引擎 `cpu-distributed-timeout-seconds` 推导。|
| dp_scale_down_config.request_timeout_sec | float | Controller 调用 NodeManager FT 接口的超时，单位：秒，取值范围 `(0, 60]`，默认值：11.0。该值须为 NodeManager 到引擎的默认 5 秒请求留出响应余量。|
| dp_scale_down_config.poll_interval_sec | float | 缩容执行期间查询引擎 FT 状态的间隔，单位：秒，取值范围 `(0, 60]`，默认值：1.0。|
| dp_scale_down_config.execution_deadline_sec | float | 等待引擎完成缩容恢复的 Motor 侧截止时间，单位：秒，取值范围 `[1, 600]`，默认值：30.0。达到截止时间仍为 recovering 时直接进入原故障恢复流程。这些参数仅对缩容阶段生效，扩容阶段各阶段超时时间默认为最大值。|
|**instance_circuit_breaker_window**|int|实例熔断时间窗口，单位为分钟，支持热更新。默认 0 表示关闭，有效窗口为 5-120 分钟。|
| **observability_config字段**|-|-|
| observability_enable |bool|是否启用可观测性，默认值：false。取值如下：<ul><li>true：启用</li><li>false：不启用</li></ul>|
| metrics_ttl |int|metrics查询间隔，单位：秒，默认值：5。|
| normalize_http_errors | bool | 是否统一 Controller 观测查询接口的 HTTP 错误格式，格式见[HTTP 错误响应](../api/README.md#http-错误响应)。默认值：`true`。修改后须重启 Controller。 |
| **standby_config字段**|-|-|
| enable_master_standby | bool | 是否开启 Controller 主备。可选：`true` / `false`，默认值：`false`。 |
| master_standby_check_interval | int | 主备角色探测间隔（秒），默认值：`5`。 |
| master_lock_ttl | int | 主节点在 ETCD 上占锁的租约时长（秒），默认值：`15`。 |
| master_lock_retry_interval | int | 抢主时获取锁的重试间隔（秒），默认值：`5`。 |
| master_lock_max_failures | int | 连续抢主失败超过此次数则放弃并切换，默认值：`3`。 |
| master_lock_key | string | 主节点在 ETCD 中的锁路径；运行时会自动加前缀 `/controller/`，默认值：`/master_lock`（实际为 `/controller/master_lock`）。 |
| **etcd_config字段** |-|-|
| etcd_hosts | array[string] | ETCD 地址列表，默认值：`["etcd.default.svc.cluster.local"]`。单地址支持域名或 IP；多地址支持同地址族静态 IP。详见[ETCD 地址配置](#etcd-addresses)。 |
| etcd_host | string | 兼容旧单地址输入，转换为单元素 `etcd_hosts`。两字段同时配置时，只允许相同单地址，否则报错。 |
| etcd_port | int | ETCD 端口，默认值：`2379`。 |
| etcd_tls_server_name | string | TLS 服务器身份，默认值：`""`。多 IP TLS 必填所有成员服务器证书共有的 DNS SAN 名称；单地址留空保留原校验方式。关闭 TLS 时不使用。 |
| etcd_timeout | int | ETCD 操作超时时间（秒），默认值：`5`。|
| etcd_lb_policy | string | ETCD负载均衡策略，默认值：round_robin。|
| enable_etcd_persistence | bool | 是否启用 ETCD 持久化。可选：`true` / `false`，默认值：`false`。 |
| **port_allocator_config字段** |-|-|
| enable |bool|是否使能端口自动分配，默认值：true。|
| scan_range |int|端口扫描范围，默认值：100。|
| probe_timeout_seconds |float|探测超时时间，默认值：0.5。|
| remote_check_timeout_seconds |float|远程检测超时时间，默认值：1.0。|
| bind_host |string|绑定主机地址，默认值：0.0.0.0。|
|**precision_auto_recovery_enabled**|bool|收到精度异常告警 `0xFC001009` 后是否终止告警中的 Decode 实例。可选：`true` / `false`，默认值：`false`。关闭时只保留告警。|
| **additional_annotations** | object | 可选；Controller工作负载及其Pod模板的自定义Annotations。 |
| **additional_labels** | object | 可选；Controller工作负载及其Pod模板的自定义Labels。 |
| image_name | string | 可选；Controller 容器镜像。不填则使用 `motor_deploy_config.image_name`。**仅 Kubernetes 部署生效**；Docker 部署不支持按组件指定镜像，统一使用 `motor_deploy_config.image_name`。 |

## motor_coordinator_config

motor_coordinator_config字段配置样例如下所示：

```json
"motor_coordinator_config": {
  "logging_config": {
    "log_level": "INFO",
    "log_max_line_length": 8192,
    "log_file": null,
    "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
    "log_date_format": "%m-%d %H:%M:%S",
    "host_log_dir": "/root/ascend/log",
    "log_rotation_size": 20,
    "log_rotation_count": 10,
    "log_compress": false,
    "log_compress_level": 6,
    "log_max_total_size": 200,
    "log_cleanup_interval": 1800,
    "third_party_log_levels": {
      "default": "WARNING"
    }
  },
  "prometheus_metrics_config": {
    "reuse_time": 3,
    "enable_kv_store_metrics": false,
    "kv_store_metrics_endpoint": ""
  },
  "profiling_config": {
    "enable": false,
    "request_timeout_seconds": 10.0,
    "max_targets": 1024
  },
  "exception_config": {
    "reschedule_config": {
      "enable": false
    },
    "max_retry": 5,
    "transport_max_retry": null,
    "retry_delay": 0.2,
    "first_token_timeout": 600,
    "decode_first_token_timeout": 480,
    "infer_timeout": 3600,
    "upstream_error_body_max_bytes": 65536
  },
  "circuit_config": {
    "enable": true,
    "failure_threshold": 3,
    "probe_interval_s": 30.0,
    "probe_timeout_s": 20.0
  },
  "context_budget_mode": "off",
  "render_config": {
    "enable": false,
    "backend": "rust",
    "enable_token_only_decode": false,
    "endpoint": {
      "host": "127.0.0.1",
      "port": 8100
    },
    "timeout_ms": 5000,
    "image_name": "",
    "launch_args": {}
  },
  "token_obfuscation_config": {
    "enable": false,
    "vocab_size": 151936,
    "token_white_list": [151643, 151644, 151645, 151646, 151647, 151648, 151649, 151650, 151651, 151652, 151653, 151654, 151655, 151656, 151657, 151658, 151659, 151660, 151661, 151662, 151663, 151664, 151665, 151666, 151667, 151668, 198, 2610, 525, 264, 10950, 17847, 13, 872, 77091, 8948, 271],
    "seed_content": "",
    "image_config": {
      "enable": false,
      "model_path": "",
      "patch_size": 0,
      "merge_size": 0,
      "longest_edge": 0,
      "shortest_edge": 0,
      "temporal_patch_size": 0
    }
  },
  "scheduler_config": {
    "prefill_scheduler_type": "load_balance",
    "decode_scheduler_type": "load_balance",
    "enable_pd_separation_fallback_to_hybrid": true,
    "endpoint_instance_score_weight": 0.05,
    "dynamic_bucket_length_scales": [],
    "dynamic_bucket_load_scales": [],
    "dynamic_bucket_boundaries": [32768],
    "dynamic_bucket_medians": [],
    "dynamic_bucket_counts": [],
    "dp_stats_window": 60,
    "kv_affinity": {
      "mode": "unified",
      "load_weight": 1.0,
      "overlap_credit": 1.0,
      "prefill_load_scale": 1.0,
      "load_gate_topn": 0,
      "w_npu": 1.0,
      "w_cpu": 1.0,
      "w_disk": 0.0,
      "w_cpu_remote": 0.0,
      "w_disk_remote": 0.0,
      "hit_rate_threshold": 0.0
    },
    "kv_conductor_config": {
      "conductor_service": "",
      "http_server_port": 13333,
      "query_encoding": "msgpack",
      "global_hit": false,
      "block_size": 128,
      "engine_type": "vLLM",
      "model_path": "",
      "store_backend": "",
      "pool_endpoint": "",
      "npu_endpoint": "",
      "cpu_endpoint": "",
      "disk_endpoint": "",
      "endpoint": "",
      "replay_endpoint": "",
      "re_register_interval_sec": 0
    }
  },
  "count_tokens_config": {
    "timeout_seconds": 30.0,
    "max_inflight": 32
  },
  "inference_workers_config": {
    "num_workers": 4,
    "worker_metaserver_base_port": 12000,
    "normalize_http_errors": true
  },
  "timeout_config": {
    "request_timeout": 30,
    "connection_timeout": 10,
    "read_timeout": 15,
    "write_timeout": 15,
    "keep_alive_timeout": 60,
    "engine_client_keepalive_expiry": 3.0
  },
  "api_key_config": {
    "enable_api_key": false,
    "valid_keys": [],
    "header_name": "Authorization",
    "key_prefix": "Bearer ",
    "skip_paths": [
      "/",
      "/docs",
      "/favicon.ico",
      "/instances/refresh",
      "/liveness",
      "/metrics",
      "/openapi.json",
      "/readiness",
      "/redoc",
      "/startup",
      "/v1/metaserver"
    ],
    "encryption_algorithm": "PBKDF2_SHA256"
  },
  "mgmt_api_key_config": {
    "enable_api_key": false,
    "api_key_file": ""
  },
  "rate_limit_config": {
    "enable_rate_limit": false,
    "provider": "simple",
    "max_requests": 1000,
    "window_size": 60,
    "scope": "global",
    "skip_paths": [
      "/docs",
      "/favicon.ico",
      "/liveness",
      "/metrics",
      "/openapi.json",
      "/readiness",
      "/redoc",
      "/startup",
      "/v1/metaserver"
    ],
    "error_message": "too many requests, please try again later",
    "error_status_code": 429,
    "max_request_body_size": 0,
    "olc_config_path": ""
  },
  "dual_active_config": {
    "enable_dual_active": false,
    "peer_port": 1030,
    "peer_discovery_interval_seconds": 5.0,
    "full_sync_interval_ms": 500,
    "enable_incremental_sync": true,
    "enable_staggered_scheduling": true,
    "stagger_score_tolerance": 8.0,
    "sync_window_ms": 10,
    "sync_change_threshold": 8,
    "quiet_window_ms": 40
  },
  "standby_config": {
    "enable_master_standby": false,
    "master_standby_check_interval": 5,
    "master_lock_ttl": 15,
    "master_lock_retry_interval": 5,
    "master_lock_max_failures": 3,
    "master_lock_key": "/coordinator/master_lock"
  },
  "etcd_config": {
    "etcd_host": "etcd.default.svc.cluster.local",
    "etcd_port": 2379,
    "etcd_timeout": 5,
    "etcd_lb_policy": "round_robin",
    "enable_etcd_persistence": false
  },
  "aigw_model": null,
  "api_config": {
    "coordinator_api_host": "127.0.0.1",
    "coordinator_api_dns": "mindie-motor-coordinator-service.mindie-motor.svc.cluster.local",
    "coordinator_api_infer_dns": "mindie-motor-coordinator-service.mindie-motor.svc.cluster.local",
    "coordinator_api_obs_dns": "mindie-motor-coordinator-service.mindie-motor.svc.cluster.local",
    "coordinator_api_infer_port": 1025,
    "coordinator_api_mgmt_port": 1026,
    "coordinator_obs_port": 1027
  },
  "tracer_config": {
    "endpoint": "",
    "root_sampling_rate": 1.0,
    "remote_parent_sampled": 1.0,
    "remote_parent_not_sampled": 1.0,
    "local_parent_sampled": 1.0,
    "local_parent_not_sampled": 1.0
  },
  "precision_detection_config": {
    "precision_clear_threshold": 10
  },
  "port_allocator_config": {
    "enable": true,
    "scan_range": 100,
    "probe_timeout_seconds": 0.5,
    "remote_check_timeout_seconds": 1.0,
    "bind_host": "0.0.0.0"
  },
  "_errors": [],
  "worker_index": null,
  "additional_annotations": {
    "motor-component": "coordinator"
  },
  "additional_labels": {
    "motor-component": "coordinator"
  }
}
```

**表3** motor_coordinator_config字段参数说明

| 配置项 | 类型 | 说明 |
|--------|------|------------------|
| **dual_active_config字段** |-|-|
| enable_dual_active | bool | 默认 `false`。启用后两个 Kubernetes 副本同时接流。与主备同时开启时主备优先。修改后需重启。 |
| peer_port | int | 副本间 ZMQ 负载同步端口，默认 TCP `1030`。通道无身份认证，须使用可信 Pod 网络并通过 NetworkPolicy 限制访问。 |
| peer_discovery_interval_seconds | float | 通过 Headless Service 更新对端地址的周期，默认 `5.0` 秒，最小 `1` 秒。 |
| full_sync_interval_ms | int | 全量同步周期，默认 `500` 毫秒，最小 `50` 毫秒。超过两个周期未收到有效全量或增量更新，下一次检查时清除对端负载并停止错峰。 |
| enable_incremental_sync | bool | 默认 `true`。关闭后仅在启动时和每个全量周期同步，不发送也不应用增量。 |
| sync_window_ms | int | 从本轮首次负载变更通知到首次检查的时间，默认 `10` 毫秒，取正整数。 |
| sync_change_threshold | int | 首次检查时累计通知数达到该值就发送有变化的端点。默认 `8` 次，取正整数。预留和释放都可触发通知。 |
| quiet_window_ms | int | 未达阈值时，推迟到本轮首次通知后的指定时间再检查。默认 `40` 毫秒，不小于 `sync_window_ms`。 |
| enable_staggered_scheduling | bool | 默认 `true`。关闭错峰后仍将对端负载计入打分。 |
| stagger_score_tolerance | float | 错峰候选与最低分的最大分差，默认 `8.0`，取非负有限数。按实例和端点 ID 排序后，双方从各自半区抽样。候选为奇数时共享中间端点，各按一半权重抽取。 |
| context_budget_mode | string | 请求路由前使用模型 tokenizer 计算 prompt token 数，并将实际生效的 `max_tokens` / `max_completion_tokens` 裁剪到模型剩余上下文。适用于 `load_balance`、`round_robin`、`kv_cache_affinity`。可选值：`off`（默认）或 `on`；开启 `on` 时，P/D 引擎配置必须提供 `model` 与 `max_model_len`。 |
| **render_config字段** |-|-|
| enable | bool | 是否启用 vLLM Render。显式配置时以该值为准；未配置时，vLLM 部署的 Prefill 使用 `kv_cache_affinity` 调度则默认启用，其他场景默认关闭。启用后，Coordinator 优先调用 Render；Render 不可用、超时或接口不支持时回退本地 tokenizer，请求校验错误（400/422，以及带结构化错误响应的 404）直接返回客户端。vLLM 0.30+ 对 token-only Generate 新增了 `--enable-scale-out` 门禁，Motor 会在支持时为 P/D/Union 引擎自动开启，无需手动配置。 |
| backend | string | Render 后端：`rust`（默认，运行 `vllm-rs render`）或 `python`（运行 `vllm launch render`）。所选镜像或本地环境必须提供对应可执行程序。Rust 不提供独立 Derender。 |
| enable_token_only_decode | bool | 是否让流式和非流式请求的 Decode 统一使用 token-only Generate 与 Derender。默认值：`false`；此时 Render 仍参与路由前分词和 PD Prefill，Decode 使用 vLLM 原生 OpenAI 接口。设置为 `true` 时必须显式选择 `backend=python`，两种请求均切换为 token-only，版本要求见“Render 使用限制”。数据混淆要求设置为 `true`。 |
| endpoint | object | Coordinator 连接 Render 的地址。默认 `127.0.0.1:8100`。K8s sidecar 和 coordinator-only 仅允许 `127.0.0.1`、`localhost`、`::1`；Docker 独立容器可使用远程地址，监听地址由部署方式确定。 |
| timeout_ms | int | Render、Derender 与健康检查的 HTTP 超时时间，单位：毫秒。默认值：`5000`。 |
| image_name | string | Render Sidecar 镜像。配置后使用该独立镜像；为空时复用 `motor_deploy_config.image_name`。默认值为空。 |
| launch_args | object | 所选后端的启动参数，默认 `{}`，模型目录和服务名也在其中配置。完整部署只继承该后端支持的引擎参数，显式参数覆盖默认值；用户显式填写不受支持的参数会在启动命令生成时报错。Python 后端额外默认 `renderer_num_workers=4`、`hf_overrides.quantization_config=null`；Rust 不注入这些默认值。地址和端口仍通过 `endpoint` 配置。继承规则、部署差异和示例见 [Render 分词能力部署](../features/inference_scheduling/render.md)。 |
| launch_args.model | string | Render 环境内的模型目录。完整部署缺省继承 Prefill/Union，可显式覆盖；coordinator-only 开启 Render 时必填，不读取引擎配置补值。启动时转换为模型位置参数。 |
| launch_args.served_model_name | string/array | Render 接受的服务模型名。完整部署缺省继承引擎，显式填写须与引擎一致；coordinator-only 必填。 |
| **token_obfuscation_config字段** |-|-|
| enable | bool | 是否启用与数据混淆权重配套的 token 混淆。默认值：`false`。要求 `render_config.enable=true` 且 `render_config.enable_token_only_decode=true`。开启后支持流式和非流式 vLLM Render token-only 请求，任何混淆或 Render 失败都会拒绝请求，不回退原生 OpenAI 推理。 |
| model_path | string | 可选，显式指定被服务的权重目录（用于从其中读取 `vocab_size`）。默认值为空，此时使用 `motor_engine_{prefill,decode,encode,union}_config.engine_config.model`（多模型共存时必须显式指定）。 |
| vocab_size | int | 混淆词表大小。**默认值：`0`（未配置）**，未配置时从权重目录 `config.json` 读取（多模态模型取 `text_config.vocab_size`，纯文本模型取顶层 `vocab_size`），显式配置始终优先。必须与权重混淆参数一致（Qwen3-32B / Qwen3-VL 为 `151936`）。 |
| token_white_list | list[int] | 不参与置换的 token ID（特殊 token 等）。默认值为空，启用 token 混淆时必须显式配置，且必须与权重混淆参数一致；Qwen3-32B / Qwen3-VL 验证权重使用的 37 个允许列表内的 token 见 [数据混淆推理（PMCC）](../features/maintenance_testing_security/data_obfuscation.md#使用样例)。该参数**无法从模型目录推导**，只能由权重混淆方提供。 |
| seed_content | string | 数据混淆因子。默认值为空；启用 token 混淆时必须显式配置。该值可还原词表置换，必须与混淆权重同权限保管，通过受控配置注入，禁止提交到代码仓库或写入日志。 |
| **token_obfuscation_config.image_config字段** |-|-|
| enable | bool | 是否对 Render 返回的多模态图像张量做数据混淆（与数据混淆权重的视觉部分配套）。默认值：`false`。开启后 Coordinator 对 `features.kwargs_data` 中每个模态的张量载荷调用 SDK 的 `image_render_obf`，再把混淆后的载荷转发给引擎；Render 未启用或 SDK 抛错时请求失败（fail closed），不会把明文张量送进引擎。混淆结果的正确性（置换内容与载荷格式）由 SDK 保证，Coordinator 不做解析与结构校验。**要求 `render_config.enable=true` 且 `render_config.enable_token_only_decode=true`**，与 `token_obfuscation_config.enable` 相互独立，共用同一个 `seed_content`。 |
| model_path | string | 可选，显式指定被服务的权重目录（用于从其中读取几何参数）。默认值为空，此时使用 `motor_engine_{prefill,decode,encode,union}_config.engine_config.model`（多模型共存时必须显式指定）。 |
| patch_size | int | 视觉 patch 边长。**默认值：`0`（未配置）**，未配置时从权重目录的 `preprocessor_config.json` 读取，显式配置始终优先。必须与权重混淆时使用的 `patch_size` 一致（Qwen3-VL 为 `16`）。 |
| merge_size | int | patch 合并倍数。**默认值：`0`（未配置）**，未配置时从权重目录读取，显式配置优先。与图像处理器的 `merge_size` 一致（Qwen3-VL 为 `2`）。 |
| longest_edge | int | 图像最大像素数。**默认值：`0`（未配置）**，未配置时从权重目录读取（支持 `size.longest_edge` 与旧版 `max_pixels`），显式配置优先。Qwen3-VL 为 `16777216`。 |
| shortest_edge | int | 图像最小像素数。**默认值：`0`（未配置）**，未配置时从权重目录读取（支持 `size.shortest_edge` 与旧版 `min_pixels`），显式配置优先。Qwen3-VL 为 `65536`。 |
| temporal_patch_size | int | 时间维 patch 长度。**默认值：`0`（未配置）**，未配置时从权重目录读取，显式配置优先。与视频/图像处理器的 `temporal_patch_size` 一致（Qwen3-VL 为 `2`）。 |
| log_level | string | 日志级别。默认值：INFO<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul> |
| log_max_line_length | int | 单行日志最大长度，超过则截断。默认值：8192。 |
| log_format | string | 日志格式模板，支持 Python logging 占位符。默认值："(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s"。 |
| log_date_format | string | 日志日期格式。默认值："%m-%d %H:%M:%S"。 |
| host_log_dir| string | 日志存储路径，默认值："/root/ascend/log"。|
| log_rotation_size | int | 日志转储文件大小，默认值：20。|
| log_rotation_count | int |日志转储文件个数，默认值：10。|
| log_compress |bool| 是否启用日志压缩，默认值：false。|
| log_compress_level |int|日志压缩层级，默认值：6。|
| log_max_total_size |int|日志文件总大小，单位：MB，默认值：200。|
| log_cleanup_interval |int|日志清理间隔，单位：秒，默认值：1800。|
| third_party_log_levels |object|第三方日志级别映射。键为第三方日志记录器名称，值可配置为`DEBUG`、`INFO`、`WARNING`或`ERROR`；`default`指定未单独配置的第三方日志记录器级别。默认值：`{"default": "WARNING"}`。例如：`{"default": "WARNING", "httpx": "ERROR"}`。|
| **prometheus_metrics_config字段** |-|-|
| reuse_time | int | 后台采集周期，单位为秒，默认值：3。 |
| enable_kv_store_metrics |bool|是否拉取 KV 池化后端（MemCache / Mooncake）的 metrics。配置了 `kv_cache_store_config` 时自动启用，无需手动开启；该字段仅在需要显式覆盖自动行为时使用，默认值：false。|
| kv_store_metrics_endpoint |string|KV 池化 metrics 的 URL。配置了 `kv_cache_store_config` 时自动拼接（`http://{KVS_MASTER_SERVICE}:{KV_CACHE_STORE_PORT}/metrics`），无需手动配置；该字段仅在需要显式覆盖自动生成的 URL 时使用，默认值为空。|
| **profiling_config字段** |-|Coordinator 统一 Profiling（性能采集）接口配置，接口说明见 [性能采集接口](../api/profiling_interface.md)。|
| enable |bool|是否开启 Coordinator 统一 Profiling 接口，默认值：false。为 false 时 `/profiling/start`、`/profiling/stop` 返回 HTTP 404。开启后引擎仍需配置 `engine_config.profiler-config`。|
| request_timeout_seconds |float|Coordinator 调用单个引擎 `/start_profile`、`/stop_profile` 的超时时间（秒），默认值：10.0。|
| max_targets |int|单次 Profiling 请求允许解析出的最大目标（实例-DP）数，默认值：1024；超过时返回 HTTP 400。|
| **exception_config字段** |-|-|
| max_retry | int | 请求失败后的最大重试次数。默认值：`5`。 |
| transport_max_retry | int/null | Coordinator 传输失败的最大尝试次数；`null` 时使用 `max_retry`。默认值：`null`。 |
| retry_delay | float | 每次重试前的等待时间（秒）。默认值：`0.2`。 |
| first_token_timeout | int | 等待首 token 返回的超时时间（秒）。默认值：`600`。 |
| decode_first_token_timeout | int | 流式 Decode 请求等待首 token 返回的超时时间（秒）。默认值：`480`。仅作用于 Decode 流式转发，其他场景仍使用原有超时配置。使用 `deploy.py` 部署时，本字段会自动使用 Prefill 最终生效的 `VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT`：`motor_engine_prefill_env` 优先，否则回退到 `motor_common_env`。 |
| infer_timeout | int | 单次推理请求的总超时时间（秒）。非流式场景作用于单次转发；流式场景作为整个流式请求的整体墙钟超时（从请求到达算起，超时后中断并返回 504）。默认：`3600`。 |
| upstream_error_body_max_bytes | int | 向客户端透传引擎 HTTP 错误体的最大字节数，同时作为推理接口 HTTP 错误格式归一化的缓冲上限（不低于 64 KiB），避免返回超大错误响应。默认值：`65536`。 |
| **reschedule_config字段** |-|-|
| enable | bool | 请求重调度功能开关。默认值：`false`。<br>模型重计算由引擎侧负责，该配置不控制引擎侧重计算；`recompute_enabled`仅作为`reschedule_enabled`的旧配置兼容别名；`recompute_max_retry`已移除并会被忽略。 |
| **circuit_config字段** |-|-|
| enable | bool | Coordinator 自熔断总开关。关闭后请求失败不再计数、实例永不熔断。默认值：`true`。配置变更需重启 Coordinator 生效。 |
| failure_threshold | int | 连续失败达到该次数后触发熔断（期间任意成功会清零重新计数）。默认值：`3`。 |
| probe_interval_s | float | 正常实例按此周期主动探活。实例熔断或恢复探测失败后，等待该间隔再发起下一次恢复探测。单位为秒，取值为正数。默认值：`30.0`。 |
| probe_timeout_s | float | 主动探活和恢复探测时，等待引擎完成单次生成探测的超时时间，单位为秒，取值为正数。默认值：`20.0`。 |
| **scheduler_config字段** |-|-|
| prefill_scheduler_type | string | Prefill / Encode / Union 实例的调度类型，默认值：load_balance。可选 `load_balance` / `round_robin` / `kv_cache_affinity` / `dynamic_bucket`。选择 `dynamic_bucket` 时，Prefill / Union 按输入 token 数分桶，Encode 回退为 `load_balance`。 |
| decode_scheduler_type | string | Decode 实例的调度类型，默认值：load_balance。可选 `load_balance` / `round_robin` / `dynamic_bucket`，动态分桶详见[动态分桶调度](../features/inference_scheduling/dynamic_bucket.md)。枚举也接受 `kv_cache_affinity`，但 Decode 实例仍按 load_balance 选择并在启动时打印 warning。 |
| policy_plugin | list[object] | 可选的统一调度策略插件，默认 `[]`。按角色配置插件名称和参数，支持 API v3 对会话亲和 `pin`、新 pin 放置 `placement` 和 endpoint 排序 `ranked` 做局部或全部覆盖；未配置、返回 `None`、不可用或输出被拒绝时由 Motor 内置能力补齐。仍兼容 API v2 的 `rank()` 选点插件。配置方法和重启要求详见[自定义调度策略插件](../features/inference_scheduling/scheduler_policy_plugin.md)。 |
| scheduler_type | string | **已废弃**。存量配置仍可使用，读取时把值迁移到未单独配置的 `prefill_scheduler_type` 和 `decode_scheduler_type` 并打 warning。建议分别配置 `prefill_scheduler_type` 和 `decode_scheduler_type`；历史 `scheduler_type=dynamic_bucket` 会为两个调度平面启用动态分桶。 |
| enable_pd_separation_fallback_to_hybrid | bool | PD 分离场景下，当不存在兼容且未熔断的 P/D pair 时，是否允许降级使用混部路由，默认值为 `true`。读取配置时，若 Prefill/Decode 任一侧 PP > 1，或 Decode 开启 `additional_config.recompute_scheduler_enable`（也支持嵌套在 `scheduler_config` 中），则强制置为 `false` 并输出警告。配置文件不含引擎配置时，须根据实际引擎参数手动关闭。候选优先级为 Union → Prefill → Decode；Decode 兜底仅适用于上报 `decode_colocation` capability 的 vLLM 实例，关闭后无兼容 pair 时返回 503。 |
| endpoint_instance_score_weight | float | endpoint 优先负载均衡时实例平均负载权重。默认值：`0.05`。 |
| dynamic_bucket_length_scales | list[float] | 各桶长度因子的缩放系数列表。省略或为空时每个桶取 `1.0`；否则长度必须等于桶数，每项为大于 `0` 的有限数值。第 `i` 项控制桶 `i` 在特征长度附近的切换斜率。 |
| dynamic_bucket_load_scales | list[float] | 各桶负载因子的缩放系数列表。省略或为空时每个桶取 `4.0`；否则长度必须等于桶数，每项为大于 `0` 的有限数值。切换到桶 `j` 时使用第 `j` 项，并令向更长桶切换的负载比中点为 `1 / dynamic_bucket_load_scales[j]`。 |
| dynamic_bucket_boundaries | list[int] | 桶上界（token），默认 `[32768]`，不能为空。长度加一即为桶数，要求严格递增且均为正整数；最后一个桶无上界。例如 `[32768, 65536, 131072]` 表示 `0-32K`、`32K-64K`、`64K-128K`、`128K+` 四个桶；只配置一个元素时即为 `0-32K` 与 `32K+` 两个桶。 |
| dynamic_bucket_medians | list[int] | 各桶特征长度（token），默认 `[]`。长度必须等于桶数；每项必须大于对应桶下界且严格递增。省略时有界桶取区间中点，最后一个桶取“下界 + 2 × 前一桶宽度”；默认单一边界 `[32768]` 时为 `[16384, 98304]`。 |
| dynamic_bucket_counts | list[int] | 各桶**实例**数量或比例权重，默认 `[]`。长度必须等于桶数，每项不小于 `0`。总和等于实例总数时按精确数量分配，否则按比例分配；全为 `0` 或省略时均分，余数优先给靠后的桶。同一实例的全部 Endpoint 跟随该实例所在桶。隔离粒度是实例数而不是卡数 / DP rank；单实例多 endpoint 时无法拆到多个桶。详见[动态分桶调度](../features/inference_scheduling/dynamic_bucket.md)与[旧字段兼容](#scheduler_config-动态分桶旧字段兼容)。 |
| dp_stats_window | int | worker 0 周期性打印 per-DP 成功提交请求数与 SHM `active_tokens` 的窗口（秒），同一行输出（`dp_stats` 日志）。独立于 KV 亲和命中统计，所有部署与调度类型下均生效；默认 `60`；`0` 禁用。 |
| kv_affinity | object | KV Cache 亲和性调度参数（见下表） |
| **kv_affinity 字段** |-|-|
| mode | string | 任一 role 使用 `kv_cache_affinity` 时的子策略：`unified`（默认）或 `load_gated`。 |
| load_weight | float | unified 模式下 endpoint 实时负载权重。默认值：`1.0`。 |
| overlap_credit | float | 缓存前缀对 prefill 成本的折扣系数。默认值：`1.0`。 |
| prefill_load_scale | float | unified 模式下（经亲和折扣后的）prefill 成本权重。默认值：`1.0`。 |
| load_gate_topn | int | load_gated 模式下先保留负载最低的 N 个 endpoint 再做亲和择优；`0` 时回退为 `2`。默认值：`0`。 |
| w_npu | float | 互斥 NPU 命中块权重。默认值：`1.0`。 |
| w_cpu | float | 本地互斥 CPU 命中块权重。默认值：`1.0`。 |
| w_disk | float | 本地互斥 Disk 命中块权重。默认值：`0.0`。 |
| w_cpu_remote | float | 共享池全局 CPU 命中中超出本地覆盖部分的远端权重；`0` 表示不计跨节点命中（即便开启 `global_hit=true`，本地 CPU 评分也会自动收敛回严格本地连续块数），`1.0` 表示视同本地复用（建议先用 `0.5` 验证）。默认值：`0.0`。设为正数时**必须**同时设置 `kv_conductor_config.global_hit=true`（否则配置校验报错）；仅在所有节点可访问同一共享池时启用。 |
| w_disk_remote | float | 共享池全局 Disk 命中中超出本地覆盖与远端 CPU 部分的远端权重；`0` 表示不计跨节点 Disk 命中，且本地 Disk 评分保持严格本地连续口径（不采纳分散块）。默认值：`0.0`。设为正数时须同时设置 `kv_conductor_config.global_hit=true`；节点隔离本地 SSD 必须保持 `0.0`。 |
| hit_rate_threshold | float | 亲和性命中率门槛，取值 `[0, 1]`。默认 `0` 只关闭该门槛，其他回退仍生效。大于 0 时，全部候选的最大加权前缀命中率必须 **严格大于** 该阈值；相等也回退 `load_balance`，`1` 始终回退。门槛在 `load_gated` 筛选之前计算，不保证最终 endpoint 自身超过阈值。 |
| **scheduler_config 动态分桶旧字段（已废弃，仍兼容）** |-|-|
| dynamic_bucket_border | int | **已废弃**。旧双桶请求初选分界（token）。仅存在旧字段时迁移为 `dynamic_bucket_boundaries=[border]`，缺省 `32768`。 |
| dynamic_bucket_short_median | int | **已废弃**。旧短桶特征长度。仅存在旧字段时写入 `dynamic_bucket_medians[0]`，缺省 `16384`。 |
| dynamic_bucket_long_median | int | **已废弃**。旧长桶特征长度。仅存在旧字段时写入 `dynamic_bucket_medians[1]`，缺省 `98304`。 |
| dynamic_bucket_length_scale | float | **已废弃**。旧长度因子缩放。仅存在旧字段时广播到 `dynamic_bucket_length_scales` 两个桶，缺省 `1.0`。 |
| dynamic_bucket_load_scale | float | **已废弃**。旧负载因子缩放。仅存在旧字段时广播到 `dynamic_bucket_load_scales` 两个桶，缺省 `4.0`。 |
| dynamic_bucket_short_bucket_count | int | **已废弃**。旧短桶数量或比例分子。仅存在旧字段时写入 `dynamic_bucket_counts[0]`，缺省 `0`。当前按实例计数。 |
| dynamic_bucket_long_bucket_count | int | **已废弃**。旧长桶数量或比例分子。仅存在旧字段时写入 `dynamic_bucket_counts[1]`，缺省 `0`。当前按实例计数。 |
| **count_tokens_config字段** |-|-|
| timeout_seconds | float | Anthropic Count Tokens 从读取请求体到完成转发的总时限（秒），须为有限正数。默认值：`30.0`。 |
| max_inflight | int | 每个 Inference Worker 同时处理的计数转发上限，须为正整数。默认值：`32`。达到上限时返回 HTTP 429。 |
| **inference_workers_config字段** |-|-|
| num_workers | int | Coordinator中业务面Worker个数，默认值：4。 |
| worker_metaserver_base_port | int | vLLM layerwise/trigger PD 时每个 Inference Worker 的 metaserver 起始端口。默认值：`12000`。Worker `i` 监听 `base+i`，仅暴露 `POST /v1/metaserver`。设为 `0` 关闭。须保证 `base+num_workers-1 <= 65535`。同一集群不可混部 handoff 与 trigger。监听地址优先 `POD_IP`，否则用 `coordinator_api_host`（不绑 loopback）。`coordinator_api_host=0.0.0.0`/`::` 仍可启动；走 trigger 时须有 `POD_IP` 或可达的 `coordinator_api_host`，否则该请求返回 503。端口占用或 metaserver 启动失败时推理口继续服务，该 Worker 的 trigger 请求返回 503。 |
| normalize_http_errors | bool | 是否统一推理接口的 HTTP 错误格式，格式见[HTTP 错误响应](../api/README.md#http-错误响应)。默认值：`true`。修改后须重启 Coordinator。 |
| **count_tokens_config字段** |-|-|
| timeout_seconds | float | Anthropic Count Tokens 从读取请求体到完成转发的总时限（秒），须为有限正数。默认值：`30.0`。 |
| max_inflight | int | 每个 Inference Worker 同时处理的计数转发上限，须为正整数。默认值：`32`。达到上限时返回 HTTP 429。 |
| **timeout_config字段** |-|-|
| request_timeout | int | 单次 HTTP 请求超时时间（秒）。默认值：`30`。 |
| connection_timeout | int | 建立连接的超时时间（秒）。默认值：`10`。 |
| read_timeout | int | 读操作超时时间（秒）。默认值：`15`。 |
| write_timeout | int | 写操作超时时间（秒）。默认值：`15`。 |
| keep_alive_timeout | int | 连接保活时长，超时无活动则关闭（秒）。默认值：`60`。 |
| engine_client_keepalive_expiry | float | Coordinator 到推理引擎的 HTTP 客户端空闲连接过期时间（秒）。默认值：`3.0`，应小于推理引擎服务端的 keep-alive 超时时间（vLLM/uvicorn 默认 `5` 秒）。 |
| **api_key_config字段** |-|-|
| enable_api_key | bool | 是否开启 API Key 鉴权。可选：`true` / `false`。默认值：`false`。 |
| valid_keys | array | 合法的 API Key 字符串列表。默认值：`[]`。 |
| header_name | string | 携带 API Key 的 HTTP 头名称。默认值：`Authorization`。 |
| key_prefix | string | 头中 Key 的前缀，如`Bearer`。默认值：`Bearer`。|
| skip_paths | array | 不校验 API Key 的路径列表（如 `/metrics`、`/liveness`、`/docs`、`/v1/metaserver` 等），可自定义。代码默认包含 `/v1/metaserver`（Decode layerwise 回调不带 Key）。 |
| encryption_algorithm | string | Key 校验使用的加密算法，如 `PBKDF2_SHA256`。默认值：`PBKDF2_SHA256` |
| **mgmt_api_key_config字段** |-|管理面独立 API Key 配置，仅保护实例查询、实例刷新、精度告警状态清理和性能采集接口。启动、存活和就绪探针不鉴权。请求头固定为 `X-Motor-Management-Key`。|
| enable_api_key | bool | 是否开启管理面 API Key 鉴权。可选：`true` / `false`。默认值：`false`。|
| api_key_file | string | API Key 文件路径。开启鉴权时必填；文件必须仅含一行非空密钥。Controller 与 Coordinator 分开部署时需挂载内容相同的密钥文件。|
| **rate_limit_config字段** |-|行为与示例见 [服务限流](../features/fault_tolerance/rate_limiting.md)。|
| enable_rate_limit | bool | 是否开启请求限流。可选：`true` / `false`。默认值：`false` |
| provider |string|限流提供者。simple使用内置令牌桶；OLC使用过载控制库（需额外安装及配置），默认值：`simple`。|
| max_requests | int | 限流时间窗口内允许的最大请求数。默认值：`1000`。 |
| window_size | int | 限流统计的时间窗口长度（秒）。默认值：`60`。 |
| scope | string | 限流生效范围，如 `global`（全局）。默认值：`global`。 |
| skip_paths | array | 不参与限流统计的路径列表（如 `/liveness`、`/readiness`、`/metrics`），可自定义。 |
| error_message | string | 触发限流时返回给客户端的提示文案。默认值：`too many requests, please try again later`。 |
| error_status_code | int | 触发限流时返回的 HTTP 状态码，通常为 4xx（如 429）。默认值：`429`。 |
| max_request_body_size | float | 请求体最大大小（MB），超过则直接拒绝并返回 413，不消耗限流令牌。`= 0` 表示不限制。支持小数（如 `0.5` 表示 0.5MB，1MB = 1024\*1024 字节）。默认值：`0`（不限制）。 |
| olc_config_path |string|OLC规则配置目录的绝对路径或相对于服务启动目录的相对路径。目录下需包含overload-config.properties和olc.json。|
| **standby_config字段** |-|-|
| enable_master_standby | bool | 是否开启 Coordinator 主备。可选：`true` / `false`。默认值：`false`。 |
| master_standby_check_interval | int | 主备角色探测间隔（秒）。默认值：`5`；Coordinator 运行时会自动限制为不超过 `2`。 |
| master_lock_ttl | int | 主节点在 ETCD 上占锁的租约时长（秒）。默认值：`15`；Coordinator 运行时会自动限制为不超过 `8`，以保证主备倒换能在 30 秒内完成。 |
| master_lock_retry_interval | int | 抢主时获取锁的重试间隔（秒）。默认值：`5`。 |
| master_lock_max_failures | int | 连续抢主失败超过此次数则放弃并切换。默认值：`3`。 |
| master_lock_key | string | 主节点在 ETCD 中的锁路径；运行时会自动加前缀 `/coordinator/`。默认值：`/master_lock`（实际为 `/coordinator/master_lock`）。 |
| **etcd_config字段** |-|-|
| etcd_hosts | array[string] | ETCD 地址列表，默认值：`["etcd.default.svc.cluster.local"]`。地址和 TLS 限制与 Controller 相同，详见[ETCD 地址配置](#etcd-addresses)。 |
| etcd_host | string | 兼容旧单地址输入，转换为单元素 `etcd_hosts`。两字段同时配置时，只允许相同单地址，否则报错。 |
| etcd_port | int | ETCD 端口。默认值：2379。 |
| etcd_tls_server_name | string | TLS 服务器身份，默认值：`""`。多 IP TLS 必填所有成员服务器证书共有的 DNS SAN 名称；单地址留空保留原校验方式。关闭 TLS 时不使用。 |
| etcd_timeout | int | ETCD 操作超时时间（秒）。默认值：`5`。 |
| etcd_lb_policy | string| ETCD负载均衡策略，默认值：round_robin。|
| enable_etcd_persistence | bool | 是否启用 ETCD 持久化。可选：`true` / `false`。默认值：false。 |
| **aigw_model字段** |-|该参数是AIGW模型元数据的集中配置，用于/v1/models等接口返回的模型信息。在user_config.json中对应motor_coordinator_config下的aigw_model对象；未使用时为null，其内部可配置项如下所示。启动时若存在完整 Prefill/Decode 配置，或 PD 混部的 `motor_engine_union_config`，会**仅填充未显式配置的字段**（P+D 优先于 union）；混部场景下缺失的 `p_max_seqlen` 与 `d_max_seqlen` 均取自 union 的 `max_model_len`。|
| id | string | 模型 ID，与 OpenAI 兼容接口中的模型名一致。未配置时从 Prefill（或混部 union）的 model_name 自动填充；已显式配置则保留。 |
| object | string | 对象类型，固定为 `model`。未配置则自动填充。 |
| owned_by | string | 模型归属标识，如 `motor`。未配置则自动填充。 |
| p_max_seqlen | int | Prefill 端最大序列长度（正整数）。未配置时从 Prefill（或混部 union）的 `engine_config.max_model_len` 自动填充。 |
| d_max_seqlen | int | Decode 端最大序列长度（正整数）。未配置时从 Decode（或混部 union）的 `engine_config.max_model_len` 自动填充。 |
| slo_ttft | int | 首 token 时延 SLO（毫秒），用于调度/监控。默认值：`1000`。 |
| slo_tpot | int | 每 token 时延 SLO（毫秒），用于调度/监控。默认值：`50`。 |
| **api_config字段** |-|-|
| coordinator_api_host | string | Coordinator API 监听地址（IP 或主机名），默认值：`127.0.0.1`（或 Env.pod_ip）。 |
| coordinator_api_dns | string | Coordinator管理面 API 域名，默认值：mindie-motor-coordinator-service.mindie-motor.svc.cluster.local。 |
| coordinator_api_infer_dns | string | Coordinator业务面 API 域名，默认值：mindie-motor-coordinator-service.mindie-motor.svc.cluster.local。 |
| coordinator_api_obs_dns | string | Coordinator可观测性 API 域名，默认值：mindie-motor-coordinator-service.mindie-motor.svc.cluster.local。 |
| coordinator_api_infer_port | int | 推理面端口。默认值：`1025`。 |
| coordinator_api_mgmt_port | int | 管理面端口。默认值：`1026`。 |
| coordinator_obs_port | int | Observability 端口，承载 `/metrics` 等可观测性接口。默认值：`1027`。 |
| **tracer_config字段** |-|-|
| endpoint |string|链路追踪数据的上报地址或后端服务的接入点，默认值为空。|
| root_sampling_rate |float|根采样率，针对没有父Span（即请求的入口点，如HTTP请求的第一次进入）的追踪数据的采样概率。默认值为1.0，表示所有新的根请求都会被记录。如果设置为0.5，则只有一半的新请求会被记录，另一半则会被丢弃。|
| remote_parent_sampled |float|远程父采样率（当父Span被采样时），当前Span的父Span来自另一个服务（远程调用），且远程的父Span已经被采样时，当前Span的采样概率。默认值：1.0，表示当前调用100%被记录。|
| remote_parent_not_sampled |float|远程父采样率（当父Span未被采样时），当前Span的父Span来自另一个服务（远程调用），但远程的父Span没有被采样时，当前Span的采样概率。默认值：1.0，表示当前调用100%被记录。可配置为0，表示当前调用完全不记录。|
| local_parent_sampled |float|本地父采样率（当父Span被采样时），当前Span的父Span来自同一个服务实例内（本地调用），且父Span已经被采样时，当前Span的采样概率。默认值：1.0，表示当前调用100%被记录。|
| local_parent_not_sampled |float|本地父采样率（当父Span未被采样时），当前Span的父Span来自同一个服务实例内（本地调用），但父Span未被采样时，当前Span的采样概率。默认值：1.0，表示当前调用100%被记录。可配置为0，表示当前调用完全不记录。|
| **scheduler_config.kv_conductor_config字段** |-|完整 `user_config.json` 推荐配置在顶层 `kv_conductor_config`，Coordinator 加载时合并至本节所列的运行时路径；deployer 启用服务仍要求顶层显式配置 `http_server_port`。旧 `prefill_kv_event_config` 仅保留部分字段兼容，见[自动推导与兼容](#kv_conductor_config-自动推导与兼容)。|
| conductor_service |string|Conductor服务IP或域名，默认为空。|
| http_server_port |int|KV Conductor的HTTP服务端口，默认值：13333，取值范围：[1024,65535]。|
| query_encoding |string|Conductor `/query` 请求编码，默认 `msgpack`，合法值为 `msgpack` / `json`。响应按服务器 Content-Type 解码，请求不自动降级。先升级 Conductor 再升级 Coordinator；新 Coordinator 对接仅支持 JSON 的旧 Conductor 时显式设为 `json`。不要写在旧 `prefill_kv_event_config` 下，该字段不在旧配置迁移列表中。|
| global_hit |bool|是否在 `/query` 中计算共享池全局命中（`cpu_global_hit` / `disk_global_hit`）并在有效全局前缀内统计本节点真实持有的 `cpu_blocks` / `disk_blocks`。默认 `false`（跳过全局走查，全局字段为 0，无额外开销）；MemCache/Mooncake 共享池跨节点调度或多机 `random` 打散池需显式设为 `true`（并配合正数 `w_cpu_remote` / `w_disk_remote`）。若 `global_hit=false` 与任一正数远端权重同时出现，配置校验会报错；若 `global_hit=true` 而某介质远端权重为 `0`，该介质评分仍自动收敛回严格本地连续块数。旧版 Conductor 不认识该查询字段，仍按自身行为处理。|
| block_size |int|正整数，默认 `128`。必须对齐主注意力组 KV 事件的粒度；DeepSeek V4 / 混合 KV 不一定等于引擎 `--block-size`，也不固定为 512。各模型参考值见[常见模型的 block_size 参考](../features/inference_scheduling/kvcache_affinity.md#model-block-size)，排查步骤见[混合 KV 配置](../features/inference_scheduling/kvcache_affinity.md#deepseek-v4)。|
| endpoint |string|HBM 事件端口的回退模式，默认为空；从 Prefill 或 Union 的 `kv-events-config.endpoint` 推导。格式 `tcp://*:<port>`，注册 HBM 时替换 IP 并加 DP 秩。|
| replay_endpoint |string|引擎回放端口模式，默认为空；从 Prefill 或 Union 事件配置推导。格式 `tcp://*:<port>`，注册 HBM 时替换 IP 并加 DP 秩。同一实例内首次注册或切换为新的独立 `replay_endpoint` URL 时触发一次启动回放（重注册相同地址或同实例多 DP 共享同一回放地址自动去重），但受引擎历史缓冲限制，不保证全量自动恢复。|
| engine_type |string|引擎类型，默认值：vLLM。|
| model_path |string|Coordinator 本地 tokenizer 模型目录，默认空，可从引擎模型配置推导；中心 pool 注册优先使用此值，留空时回退到 KVA 实例（P/D/U）的 `model_name`。P/D/U DP 的注册模型名取实例 `model_name`。|
| store_backend |string|池化事件后端类型；支持 `Mooncake` / `Memcache` / `YuanRong`（大小写不敏感）。默认空，**省略或留空时 Coordinator 默认按 `Mooncake` 处理**：若已配置 `pool_endpoint` 会以 `mooncake-pool`（`backend=Mooncake`）注册导致 `/workers` 与日志中的后端标识不符，若同时未配置 `pool_endpoint`（或未注入 `KVS_MASTER_SERVICE`）则会输出 `No pool_endpoint for Mooncake, skipping pool registration` 并跳过中心 pool 注册、导致 `cpu_blocks` 始终为 `0`；使用 MemCache 共享池时须同时显式填写 `"Memcache"` 与 `pool_endpoint`。|
| pool_endpoint |string|Mooncake/Memcache 中心 pool 的 ZMQ KV 事件广播地址，默认空；典型值为 `"tcp://*:5557"`，`*` 在部署时自动替换为 `KVS_MASTER_SERVICE`（外接存储池可直接填写域名或 IP）。端口须与 MetaService（如 `memcache_meta_service.py` 的 `kv_events_endpoint`）及 K8s Service `kv-events` 端口一致，切勿填写存储读写端口；留空将跳过中心 pool 注册。完整 3 文件配置见[PD 分离 + MemCache 共享池 L2 亲和最小配置清单](../features/inference_scheduling/kvcache_affinity.md#memcache-l2-checklist)。|
| npu_endpoint |string|HBM 事件端口覆盖模式，默认空；格式 `tcp://*:<port>`，端口加 DP 秩。旧别名 `xpu_endpoint` 在本项为空时使用。|
| cpu_endpoint / disk_endpoint |string|YuanRong 节点级 CPU/Disk 事件端口，默认空。按 `(IP, model_name)` 注册，使用基础端口，不加 DP 秩；建议显式配置，避免回退到 HBM 事件端口。|
| re_register_interval_sec |int|周期检查缺失注册的间隔（秒），默认 `0`，小于等于 0 关闭。开启后自动对账并补注册缺失的 P/D/U DP、YuanRong 节点池以及 Mooncake/Memcache 中心 pool；不等于全量缓存恢复。详见[注册与恢复说明](../../design/kv_conductor.md#registration-lifecycle)。|
| **precision_detection_config字段** |-|-|
| precision_clear_threshold |int|活动精度告警下，Decode 各 endpoint 连续无新增达到该次数后上报清除。默认值：10。检测器开关在引擎 `additional_config.runtime_config.detector.<name>.enabled`，不在本配置中。|
| **port_allocator_config字段** |-|-|
| enable |bool|是否使能端口自动分配，默认值：true。|
| scan_range |int|端口扫描范围，默认值：100。|
| probe_timeout_seconds |float|探测超时时间，默认值：0.5。|
| remote_check_timeout_seconds |float|远程检测超时时间，默认值：1.0。|
| bind_host |string|绑定主机地址，默认值：0.0.0.0。|
| **request_limit字段** |-|config_sample.json中未包含此字段，但PD部署时常用，合并到运行时配置后生效。|
| single_node_max_requests | int | 单节点允许的最大并发请求数，由 user_config 配置。 |
| max_requests | int | 集群全局最大并发请求数，由 user_config 配置。 |
| additional_annotations | object | 可选；Coordinator工作负载及其Pod模板的自定义Annotations。 |
| additional_labels | object | 可选；Coordinator工作负载及其Pod模板的自定义Labels。 |
| image_name | string | 可选；Coordinator 容器镜像。不填则使用 `motor_deploy_config.image_name`。**仅 Kubernetes 部署生效**；Docker 部署统一使用 `motor_deploy_config.image_name`。 |

>[!NOTE] 说明
>
>**Render 使用限制**
>
>- **配置一致性**：Render 必须与推理引擎使用兼容的模型和前端处理配置。Deployer 会按请求处理阶段继承常用参数；手动覆盖 `render_config.launch_args` 时，需确保覆盖值与推理引擎兼容，否则可能出现精度异常或响应字段解析错误。
>- **版本要求**：普通非流式 Derender 要求 vLLM ≥ 0.24，普通流式 Derender 要求 vLLM ≥ 0.27；使用 Tool Call 或 Reasoning 时，非流式要求 vLLM ≥ 0.25，流式要求 vLLM ≥ 0.30。建议 Render 与推理引擎使用相同的 vLLM 版本。
>- **流式性能**：vLLM 0.30 的 streaming Derender 在高并发场景可能造成 TPOT 劣化，部署前应结合实际并发和输出长度进行性能测试。该限制仅影响 `enable_token_only_decode=true` 的流式请求；默认关闭时 Decode 使用原生 OpenAI 接口，不受影响。

<a id="scheduler_config-动态分桶旧字段兼容"></a>

### scheduler_config 动态分桶旧字段兼容

`scheduler_config` 的动态分桶布局以列表字段为准：`dynamic_bucket_boundaries`、
`dynamic_bucket_medians`、`dynamic_bucket_counts`、`dynamic_bucket_length_scales`、
`dynamic_bucket_load_scales`。旧双桶标量仍可出现在存量 `user_config.json` 中，
Coordinator `from_json` 会迁移并打印 deprecated warning；建议改为列表配置。

任一列表型新字段存在时，旧标量被忽略（仍告警）。否则按缺省补齐后写入：

| 旧字段 | 迁入 |
|--------|------|
| `dynamic_bucket_border` | `dynamic_bucket_boundaries=[border]`，缺省 `32768` |
| `dynamic_bucket_short_median` / `dynamic_bucket_long_median` | `dynamic_bucket_medians=[short, long]`，缺省 `[16384, 98304]` |
| `dynamic_bucket_length_scale` | `dynamic_bucket_length_scales` 两个桶同值，缺省 `1.0` |
| `dynamic_bucket_load_scale` | `dynamic_bucket_load_scales` 两个桶同值，缺省 `4.0` |
| `dynamic_bucket_short_bucket_count` / `dynamic_bucket_long_bucket_count` | `dynamic_bucket_counts=[short, long]`，缺省 `[0, 0]`（均分） |

`dynamic_bucket_counts` 现在按**实例**计数，不再按 endpoint 计数。只配一侧旧 count、另一侧为 `0` 时，
迁移后保留“指定侧为固定数量、另一侧取剩余实例”的规则；例如 8 个实例只配短桶数量 2 时分为 `[2, 6]`，
只配长桶数量 2 时分为 `[6, 2]`。实例数不少于 2 时，指定数量最多取 `N - 1`，保证双桶非空。
两侧 count 均大于 0 时按总实例数计算比例配额，仅对空桶补足 1 个实例；均为 0 时均分。
旧 median 保留 `short > 0`、`long > border` 的约束，不要求两者递增；新列表配置仍要求递增。算法与隔离粒度见[动态分桶调度](../features/inference_scheduling/dynamic_bucket.md)。

## motor_engine_union_config

motor_engine_union_config字段用于**PD混部场景**，配置同一类 Union 原生引擎实例。其结构与motor_engine_prefill_config/motor_engine_decode_config类似，但不区分P/D两套引擎配置，也无需配置 kv_transfer_config的producer/consumer角色，其配置样例如下所示。

```json
"motor_engine_union_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "data_parallel_rpc_port": 9000,
    "enable_expert_parallel": false,
    "enforce-eager": false,
    "max_model_len": 2048,
    "kv_transfer_config": {
      "kv_connector": "MooncakeConnectorV1",
      "kv_buffer_device": "npu",
      "kv_port": "30001",
      "kv_connector_extra_config": {}
    }
  },
  "motor_nodemanger_config": {
    "api_config": {
      "pod_ip": "127.0.0.1",
      "node_manager_port": 1026
    },
    "endpoint_config": {
      "endpoint_num": 0,
      "base_port": 10000,
      "service_ports": []
    },
    "basic_config": {...
    },
    "snapshot_config": {
      "enable_snapshot": false,
      "snapshot_metadata_path": ""
    },
    "vllm_startup_acceleration_config": {
      "enable_startup_plan": true,
      "enable_graph_reuse": true,
      "cache_root": "/mnt/vllm-cache/union"
    },
    "logging_config": {
      "log_level": "INFO",
      "log_max_line_length": 8192,
      "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
      "log_date_format": "%m-%d %H:%M:%S",
      "host_log_dir": "/root/ascend/log",
      "log_rotation_size": 20,
      "log_rotation_count": 10,
      "log_compress": false,
      "log_compress_level": 6,
      "log_max_total_size": 200,
      "log_cleanup_interval": 1800,
      "log_collector_enabled": true,
      "third_party_log_levels": {
        "default": "WARNING"
      }
    },
    "single_container_config": {...
    },
    "fault_tolerance_config": {
      "enable_fault_tolerance": false,
      "poll_interval_sec": 1.0,
      "poll_timeout_sec": 5.0,
      "max_poll_failures": 3
    },
    "port_allocator_config": {
      "enable": true,
      "scan_range": 100,
      "probe_timeout_seconds": 0.5,
      "remote_check_timeout_seconds": 1.0,
      "bind_host": "0.0.0.0"
    }
  },
  "additional_annotations": {
    "motor-component": "union-engine"
  },
  "additional_labels": {
    "motor-component": "union-engine"
  }
}
```

**表4** <a id="motor_nodemanger_config"></a>motor_engine_union_config字段参数说明

| 配置项 | 类型 | 说明 |
|--------|------|------------------|
| engine_type | string | 引擎类型，如 `vllm`。 |
| additional_annotations | object | 可选；Union Engine工作负载及其Pod模板的自定义Annotations。 |
| additional_labels | object | 可选；Union Engine工作负载及其Pod模板的自定义Labels。 |
| image_name | string | 可选；Union 引擎容器镜像。不填则使用 `motor_deploy_config.image_name`。**仅 Kubernetes 部署生效**；Docker 部署统一使用 `motor_deploy_config.image_name`。 |
| **engine_config字段** | - | `engine_config` 直接映射所选引擎的原生启动参数；请参阅对应 vLLM/SGLang 版本的官方参数文档。 |
| engine_config.served_model_name | string/array | vLLM 可选服务名。数组首项作为实例注册名，全部别名传给引擎。支持 `served-model-name` 写法。各别名不能为空或仅含空白字符。P/D 及启用的 E 角色须使用相同的服务名和顺序，加载配置时会校验。Coordinator 的 `/v1/models` 展示服务模型元数据，不逐个列出引擎别名。显式配置为空时使用 `engine_config.model`。字段缺失时保留旧版 `model_config.model_name` 兼容，旧配置也未提供时使用 `engine_config.model`。 |
| **motor_nodemanger_config字段** |-|-|
| api_config.pod_ip |string | Pod IP（由环境或部署注入）。默认值：`127.0.0.1`（或 Env.pod_ip）。 |
| api_config.node_manager_port |int | NodeManager 端口。默认值：`1026`。 |
| endpoint_config.endpoint_num |int | 引擎端点数量，通常由 HCCL/并行配置推导。默认值：`0`。 |
| endpoint_config.base_port |int | 端点端口起始号。默认值：`10000`。 |
| endpoint_config.service_ports |array | 各端点推理服务端口列表（整数数组）。默认值：`[]`。 |
| endpoint_config.bootstrap_port |int/null | SGLang PD 原生 bootstrap 端口。由所选引擎配置中的 `engine_config.disaggregation_bootstrap_port`（兼容 `disaggregation-bootstrap-port`）派生；vLLM 或未配置时为空。 |
| fault_tolerance_config.enable_fault_tolerance |bool|是否显式开启引擎软件故障轮询，默认值：false。<br>引擎 user config 检测到 FT 开关时自动开启，无需显式配置。|
| fault_tolerance_config.poll_interval_sec |float|轮询引擎 FT 状态的时间间隔，单位：秒，默认值：1.0。|
| fault_tolerance_config.poll_timeout_sec |float|单次轮询的 HTTP 超时，单位：秒，默认值：5.0。|
| fault_tolerance_config.max_poll_failures |int|连续轮询失败阈值，达到后按 DEAD 上报，默认值：3。|
| snapshot_config.enable_snapshot |bool|是否使能容器快照功能总开关，默认值：false。<br>开启后，用户可对实例容器制作快照镜像，并支持由快照恢复的实例向控制面注册。|
| snapshot_config.snapshot_metadata_path |string|容器快照元数据文件路径，包含容器快照制作与恢复过程中依赖的元数据，默认值为空。|
| vllm_startup_acceleration_config.enable_startup_plan |bool|是否启用 vLLM StartPlan，默认值：false。命中已有 StartPlan 时由 vLLM 跳过 memory profiling。|
| vllm_startup_acceleration_config.enable_graph_reuse |bool|是否启用 vLLM-Ascend 后端完整图复用，默认值：false。|
| vllm_startup_acceleration_config.cache_root |string|可选的 vLLM StartPlan 与编译缓存绝对路径。缺省时继承 `VLLM_CACHE_ROOT`，再缺省时使用 vLLM 默认目录；生产环境建议显式配置持久化路径。|
| logging_config.log_level | string | 日志级别，默认值：INFO<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul>|
| logging_config.log_max_line_length | int | 单条日志最大长度，超过则截断。默认值：8192。 |
| logging_config.log_format | string | 日志格式模板，支持Python logging 占位符。默认值："(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s"。 |
| logging_config.log_date_format | string | 日志日期格式，默认值："%m-%d %H:%M:%S"。 |
| logging_config.host_log_dir | string | 日志存储路径，默认值："/root/ascend/log"。|
| logging_config.log_rotation_size | int | 日志转储文件大小，默认值：20。|
| logging_config.log_rotation_count | int |日志转储文件个数，默认值：10。|
| logging_config.log_compress |bool| 是否启用日志压缩，默认值：false。|
| logging_config.log_compress_level |int|日志压缩层级，默认值：6。|
| logging_config.log_max_total_size |int|日志文件总大小，单位：MB，默认值：200。|
| logging_config.log_cleanup_interval |int|日志清理间隔，单位：秒，默认值：1800。|
| logging_config.log_collector_enabled |bool|是否使能Collector日志，默认值：true。|
| logging_config.third_party_log_levels |object|第三方日志级别映射。键为第三方日志记录器名称，值可配置为`DEBUG`、`INFO`、`WARNING`或`ERROR`；`default`指定未单独配置的第三方日志记录器级别。默认值：`{"default": "WARNING"}`。例如：`{"default": "WARNING", "httpx": "ERROR"}`。|
| port_allocator_config.enable |bool|是否使能端口自动分配，默认值：true。|
| port_allocator_config.scan_range |int|端口扫描范围，默认值：100。|
| port_allocator_config.probe_timeout_seconds |float|探测超时时间，默认值：0.5。|
| port_allocator_config.remote_check_timeout_seconds |float|远程检测超时时间，默认值：1.0。|
| port_allocator_config.bind_host |string|绑定主机地址，默认值：0.0.0.0。|
| **kv_cache_store_config字段** |-|-|
| kv_cache_store_config | object | KV 池化配置（`enable`/`backend`/`store_mode`/`global_segment_size`/`local_buffer_size`/`store_http_port`/`master_server_address` 等），未配置则不启用池化。完整字段与默认值见 [KV 池化 README — kv_cache_store_config](../features/inference_scheduling/kv_cache_store/README.md)；Mooncake `standalone` 部署模式说明见 [Mooncake 后端文档](../features/inference_scheduling/kv_cache_store/mooncake.md#场景二standalone-模式配置)。 |
| kv_cache_store_config.enable_kv_drain_on_scale_in | bool | 主动缩容前尝试迁移。默认值：false。与迁移总开关同时开启时，后端须为 `memcache`，并显式设置 `local_service_mode` 为 `standalone`。修改后需重新生成并应用引擎工作负载。支持的部署方式见[KV 池化迁移能力](../features/inference_scheduling/kv_cache_store/kv_migration.md)。 |
| kv_cache_store_config.drain_api_url | string | 可选。MetaService 的 drain 管理地址，默认 `http://<kv-store Service>:<metrics_port>`。`metrics_port` 默认值：50090。 |

## motor_engine_prefill_config/motor_engine_decode_config

motor_engine_prefill_config和motor_engine_decode_config字段用于**PD分离部署场景**，这两个字段分别配置Prefill与Decode引擎。两者结构相同，均需指定engine_type与engine_config；`health_check_config` 用于配置原生 `/health` 超时与模型加载启动窗口，配置示例如下所示。

DP 域缩容不在 P/D 配置中增加 Motor 特性开关。若希望某一侧实例具备缩容能力，只需在该侧 `engine_config` 中开启 vLLM 原生 FT，并配置 external-lb、MC2 Mask、EP/EPLB 等实际所需能力；Prefill 和 Decode 分别生成能力快照、独立通过 FtGate，不要求两侧同时开启。P/D 顶层的 `fault_tolerance_config.enable_fault_tolerance` 只是 NodeManager 引擎状态轮询开关，检测到 `engine_config.enable_fault_tolerance=true` 时会自动开启，无需用户重复配置。

Token 重推由 Motor 的首轮恢复命令控制：在 `motor_engine_prefill_config.engine_config` 和 `motor_engine_decode_config.engine_config` 中开启 `enable_fault_tolerance`，并配置 `cpu_distributed_timeout_seconds` 与 `additional-config.npu_op_timeout_seconds`；首轮 `retry` 省略 `abort`，引擎保留并重算在途请求。引擎 `fault_tolerance_config.engine_recovery_timeout_sec` 由 Motor 按快恢预算自动注入，无需手工配置；当前配套引擎不支持 `request_failure_policy`，请勿配置。完整示例见[引擎快恢用户指南](../features/fault_tolerance/fast_recovery.md)。

```json
"motor_engine_prefill_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "data_parallel_rpc_port": 9000,
    "enable_expert_parallel": false,
    "enforce-eager": false,
    "enable_fault_tolerance": true,
    "max_model_len": 2048,
    "kv_transfer_config": {
      "kv_connector": "MooncakeConnectorV1",
      "kv_buffer_device": "npu",
      "kv_role": "kv_consumer",
      "kv_port": "30001",
      "engine_id": "0",
      "kv_connector_extra_config": {}
    }
  },
  "motor_nodemanger_config": {
    "api_config": {
      "pod_ip": "127.0.0.1",
      "node_manager_port": 1026
    },
    "endpoint_config": {
      "endpoint_num": 0,
      "base_port": 10000,
      "service_ports": []
    },
    "basic_config": {...
    },
    "snapshot_config": {
      "enable_snapshot": false,
      "snapshot_metadata_path": ""
    },
    "vllm_startup_acceleration_config": {
      "enable_startup_plan": true,
      "enable_graph_reuse": true,
      "cache_root": "/mnt/vllm-cache/prefill"
    },
    "logging_config": {
      "log_level": "INFO",
      "log_max_line_length": 8192,
      "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
      "log_date_format": "%m-%d %H:%M:%S",
      "host_log_dir": "/root/ascend/log",
      "log_rotation_size": 20,
      "log_rotation_count": 10,
      "log_compress": false,
      "log_compress_level": 6,
      "log_max_total_size": 200,
      "log_cleanup_interval": 1800,
      "log_collector_enabled": true,
      "third_party_log_levels": {
        "default": "WARNING"
      }
    },
    "single_container_config": {...
    },
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "poll_interval_sec": 1.0,
      "poll_timeout_sec": 5.0,
      "max_poll_failures": 3
    },
    "port_allocator_config": {
      "enable": true,
      "scan_range": 100,
      "probe_timeout_seconds": 0.5,
      "remote_check_timeout_seconds": 1.0,
      "bind_host": "0.0.0.0"
    }
  },
  "additional_annotations": {
    "motor-component": "prefill-engine"
  },
  "additional_labels": {
    "motor-component": "prefill-engine"
  }
},
"motor_engine_decode_config": {
  "engine_type": "vllm",
  "engine_config": {
    "served_model_name": "qwen3-8B",
    "model": "/mnt/weight/qwen3_8B",
    "gpu_memory_utilization": 0.9,
    "data_parallel_size": 1,
    "tensor_parallel_size": 1,
    "pipeline_parallel_size": 1,
    "data_parallel_rpc_port": 9000,
    "enable_expert_parallel": false,
    "enforce-eager": false,
    "enable_fault_tolerance": true,
    "max_model_len": 2048,
    "kv_transfer_config": {
      "kv_connector": "MooncakeConnectorV1",
      "kv_buffer_device": "npu",
      "kv_role": "kv_producer",
      "kv_port": "30001",
      "engine_id": "0",
      "kv_connector_extra_config": {}
    }
  },
  "motor_nodemanger_config": {
    "api_config": {
      "pod_ip": "127.0.0.1",
      "node_manager_port": 1026
    },
    "endpoint_config": {
      "endpoint_num": 0,
      "base_port": 10000,
      "service_ports": []
    },
    "basic_config": {...
    },
    "snapshot_config": {
      "enable_snapshot": false,
      "snapshot_metadata_path": ""
    },
    "vllm_startup_acceleration_config": {
      "enable_startup_plan": true,
      "enable_graph_reuse": true,
      "cache_root": "/mnt/vllm-cache/decode"
    },
    "logging_config": {
      "log_level": "INFO",
      "log_max_line_length": 8192,
      "log_format": "(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s [%(name)s][%(fileinfo)s:%(lineno)d] %(message)s",
      "log_date_format": "%m-%d %H:%M:%S",
      "host_log_dir": "/root/ascend/log",
      "log_rotation_size": 20,
      "log_rotation_count": 10,
      "log_compress": false,
      "log_compress_level": 6,
      "log_max_total_size": 200,
      "log_cleanup_interval": 1800,
      "log_collector_enabled": true,
      "third_party_log_levels": {
        "default": "WARNING"
      }
    },
    "single_container_config": {...
    },
    "fault_tolerance_config": {
      "enable_fault_tolerance": true,
      "poll_interval_sec": 1.0,
      "poll_timeout_sec": 5.0,
      "max_poll_failures": 3
    },
    "port_allocator_config": {
      "enable": true,
      "scan_range": 100,
      "probe_timeout_seconds": 0.5,
      "remote_check_timeout_seconds": 1.0,
      "bind_host": "0.0.0.0"
    }
  },
  "additional_annotations": {
    "motor-component": "decode-engine"
  },
  "additional_labels": {
    "motor-component": "decode-engine"
  }
}

```

**表5** motor_engine_prefill_config/motor_engine_decode_config字段参数说明

| 配置项 | 类型 | 说明 |
|--------|------|------------------|
| engine_type | string | 引擎类型，如 `vllm`。 |
| additional_annotations | object | 可选；Prefill/Decode Engine工作负载及其Pod模板的自定义Annotations。 |
| additional_labels | object | 可选；Prefill/Decode Engine工作负载及其Pod模板的自定义Labels。 |
| image_name | string | 可选；Prefill/Decode 引擎容器镜像。不填则使用 `motor_deploy_config.image_name`。**仅 Kubernetes 部署生效**；Docker 部署统一使用 `motor_deploy_config.image_name`。 |
| npu_chip_name | string | 仅 `motor_engine_prefill_config`。可选；填写后在 Prefill `nodeSelector` 增加 `huawei.com/npu.chip.name`，例如 `Ascend950PR`。不填不加该条。**仅 Kubernetes 部署生效**，Docker 部署下不生效（Docker 无调度器，由人工按机器形态分配容器，见 [宿主机部署：PD 分离](../deployment/docker/host/pd_disaggregation_deployment.md)）。见 [PD 分离服务部署](../deployment/README.md#k8s-pd-disaggregation)。 |
| npu_chip_name | string | 仅 `motor_engine_decode_config`。可选；填写后在 Decode `nodeSelector` 增加 `huawei.com/npu.chip.name`，例如 `Ascend950DT`。不填不加该条。**仅 Kubernetes 部署生效**，Docker 部署下不生效。 |
| **engine_config字段** | - | `engine_config` 直接映射所选引擎的原生启动参数；请参阅对应 vLLM/SGLang 版本的官方参数文档。 |
| engine_config.served_model_name | string/array | vLLM 可选服务名。数组首项作为实例注册名，全部别名传给引擎。支持 `served-model-name` 写法。各别名不能为空或仅含空白字符。P/D 及启用的 E 角色须使用相同的服务名和顺序，加载配置时会校验。Coordinator 的 `/v1/models` 展示服务模型元数据，不逐个列出引擎别名。显式配置为空时使用 `engine_config.model`。字段缺失时保留旧版 `model_config.model_name` 兼容，旧配置也未提供时使用 `engine_config.model`。 |
| **motor_nodemanger_config字段** |-|-|
| api_config.pod_ip |string | Pod IP（由环境或部署注入）。默认值：`127.0.0.1`（或 Env.pod_ip）。 |
| api_config.node_manager_port |int | NodeManager 端口。默认值：`1026`。 |
| endpoint_config.endpoint_num |int | 引擎端点数量，通常由 HCCL/并行配置推导。默认值：`0`。 |
| endpoint_config.base_port |int | 端点端口起始号。默认值：`10000`。 |
| endpoint_config.service_ports |array | 各端点推理服务端口列表（整数数组）。默认值：`[]`。 |
| endpoint_config.bootstrap_port |int/null | SGLang PD 原生 bootstrap 端口。由所选引擎配置中的 `engine_config.disaggregation_bootstrap_port`（兼容 `disaggregation-bootstrap-port`）派生；vLLM 或未配置时为空。 |
| fault_tolerance_config.enable_fault_tolerance |bool|是否显式开启引擎软件故障轮询，默认值：false。<br>引擎 user config 检测到 FT 开关时自动开启，无需显式配置。|
| fault_tolerance_config.poll_interval_sec |float|轮询引擎 FT 状态的时间间隔，单位：秒，默认值：1.0。|
| fault_tolerance_config.poll_timeout_sec |float|单次轮询的 HTTP 超时，单位：秒，默认值：5.0。|
| fault_tolerance_config.max_poll_failures |int|连续轮询失败阈值，达到后按 DEAD 上报，默认值：3。|
| snapshot_config.enable_snapshot |bool|是否使能容器快照功能总开关，默认值：false。<br>开启后，用户可对实例容器制作快照镜像，并支持由快照恢复的实例向控制面注册。|
| snapshot_config.snapshot_metadata_path |string|容器快照元数据文件路径，包含容器快照制作与恢复过程中依赖的元数据，默认值为空。|
| vllm_startup_acceleration_config.enable_startup_plan |bool|是否启用 vLLM StartPlan，默认值：false。命中已有 StartPlan 时由 vLLM 跳过 memory profiling。|
| vllm_startup_acceleration_config.enable_graph_reuse |bool|是否启用 vLLM-Ascend 后端完整图复用，默认值：false。|
| vllm_startup_acceleration_config.cache_root |string|可选的 vLLM StartPlan 与编译缓存绝对路径。缺省时继承 `VLLM_CACHE_ROOT`，再缺省时使用 vLLM 默认目录；生产环境建议显式配置持久化路径。|
| logging_config.log_level | string | 日志级别，默认值：INFO<ul><li>DEBUG</li><li>INFO</li><li>WARNING</li><li>ERROR</li></ul>|
| logging_config.log_max_line_length | int | 单条日志最大长度，超过则截断。默认值：8192。 |
| logging_config.log_format | string | 日志格式模板，支持Python logging 占位符。默认值："(%(processName)s pid=%(process)d) %(levelname)s %(asctime)s \[%(name)s][%(fileinfo)s:%(lineno)d] %(message)s"。 |
| logging_config.log_date_format | string | 日志日期格式，默认值："%m-%d %H:%M:%S"。 |
| logging_config.host_log_dir | string | 日志存储路径，默认值："/root/ascend/log"。|
| logging_config.log_rotation_size | int | 日志转储文件大小，默认值：20。|
| logging_config.log_rotation_count | int |日志转储文件个数，默认值：10。|
| logging_config.log_compress |bool| 是否启用日志压缩，默认值：false。|
| logging_config.log_compress_level |int|日志压缩层级，默认值：6。|
| logging_config.log_max_total_size |int|日志文件总大小，单位：MB，默认值：200。|
| logging_config.log_cleanup_interval |int|日志清理间隔，单位：秒，默认值：1800。|
| logging_config.log_collector_enabled |bool|是否使能Collector日志，默认值：true。|
| logging_config.third_party_log_levels |object|第三方日志级别映射。键为第三方日志记录器名称，值可配置为`DEBUG`、`INFO`、`WARNING`或`ERROR`；`default`指定未单独配置的第三方日志记录器级别。默认值：`{"default": "WARNING"}`。例如：`{"default": "WARNING", "httpx": "ERROR"}`。|
| port_allocator_config.enable |bool|是否使能端口自动分配，默认值：true。|
| port_allocator_config.scan_range |int|端口扫描范围，默认值：100。|
| port_allocator_config.probe_timeout_seconds |float|探测超时时间，默认值：0.5。|
| port_allocator_config.remote_check_timeout_seconds |float|远程检测超时时间，默认值：1.0。|
| port_allocator_config.bind_host |string|绑定主机地址，默认值：0.0.0.0。|
| **kv_cache_store_config字段** |-|-|
| kv_cache_store_config | object | KV 池化配置（`enable`/`backend`/`store_mode`/`global_segment_size`/`local_buffer_size`/`store_http_port`/`master_server_address` 等），未配置则不启用池化。完整字段与默认值见 [KV 池化 README — kv_cache_store_config](../features/inference_scheduling/kv_cache_store/README.md)；Mooncake `standalone` 部署模式说明见 [Mooncake 后端文档](../features/inference_scheduling/kv_cache_store/mooncake.md#场景二standalone-模式配置)。 |
| kv_cache_store_config.enable_kv_drain_on_scale_in | bool | 主动缩容前尝试迁移。默认值：false。与迁移总开关同时开启时，后端须为 `memcache`，并显式设置 `local_service_mode` 为 `standalone`。修改后需重新生成并应用引擎工作负载。支持的部署方式见[KV 池化迁移能力](../features/inference_scheduling/kv_cache_store/kv_migration.md)。 |
| kv_cache_store_config.drain_api_url | string | 可选。MetaService 的 drain 管理地址，默认 `http://<kv-store Service>:<metrics_port>`。`metrics_port` 默认值：50090。 |

PD模式下P与D**各自独立配置**"health_check_config"，未配置时使用代码默认值。

### vLLM 启动加速

`vllm_startup_acceleration_config` 仅适用于 `engine_type` 为 `vllm` 的引擎配置。

- `enable_startup_plan=true`：启用 vLLM StartPlan。Profile 命中并通过安全检查后跳过 memory profiling。
- `enable_startup_plan=false`：不生成或加载 StartPlan。
- `enable_startup_plan=true` 需要配套的 vLLM/vLLM-Ascend 版本已经接入 StartPlan；Motor 不修改运行时源码。
- `enable_graph_reuse=true`：启用 vLLM-Ascend 后端完整图复用，并以该配置为准设置 `enable_npugraph_ex=true`、`enforce_eager=false` 和角色对应的 `cudagraph_mode`。
- `enable_graph_reuse=false`：关闭 vLLM-Ascend 后端完整图复用，不强制关闭普通图捕获或 AOT 缓存。
- `cache_root`：vLLM 缓存根目录，用于保存 StartPlan、AOT 和后端编译图缓存。PD 分离场景建议为 Prefill、Decode 配置各自可持久化且对 vLLM 进程可读写的目录。

### dispatch_profile

当 `engine_config.kv_transfer_config.kv_connector` 不在内置识别的允许列表内时，可在 `motor_engine_prefill_config` / `motor_engine_decode_config` 顶层显式声明 P/D 协同语义。NodeManager 根据该字段推导兼容元数据，并在构造原生 vLLM 启动命令时校验其语义。

| 配置项 | 类型 | 说明 |
|--------|------|------|
| dispatch_profile | string | 可选值为 `handoff` 或 `trigger`。原生 vLLM P/D 同时接受二者：`handoff` 为 Prefill 完成后交给 Decode；`trigger` 为 Decode 先启动并经 Worker metaserver 触发 Prefill（`MooncakeLayerwiseConnector` 自动推导为 `trigger`）。SGLang 使用自身 bootstrap 协议。Prefill 与 Decode 两端应保持一致。 |

>[!NOTE] 说明
> `dispatch_profile` 写在 `motor_engine_*_config` 顶层，不是在 `engine_config` 内部。`dispatch_capabilities` 为内部兼容字段，不支持用户直接填写。

### health_check_config

可选虚推（虚拟推理）健康探测配置，位于 `motor_engine_prefill_config` / `motor_engine_decode_config` / `motor_engine_union_config` 模块，默认关闭，机制说明见 [虚推健康探测](../features/fault_tolerance/sim_inference.md)。

**表7** health_check_config字段参数说明

| 配置项 | 类型 | 说明 |
|--------|------|------|
| enable_virtual_inference | bool | vLLM 虚推总开关，默认 `false`，关闭时仅做基础健康检查。SGLang 始终使用生成式 `GET /health`。 |
| use_native_health_generate | bool | 默认 `false`。启用虚推后，`false` 使用 DP Master 上的 Motor 虚推（要求最终环境 `ASCEND_GLOBAL_LOG_LEVEL=3`，未配置时默认 ERROR），`true` 在每个非 headless DP Rank 就绪后独立调用 `GET /health_generate`，基础心跳不变。需引擎及设备后端支持，不自动回退。 |
| health_generate_grace_seconds | number | 默认 120 秒。每个 Rank 首次探测超时时开始计时，忽略该次及宽限期内的后续超时。探测成功不会重置或延长宽限期。每个监控器只触发一次，设为 0 可关闭。首次启动按此配置执行。同一 NodeManager 重拉引擎时，若引擎环境中的 `TRITON_CACHE_AUTOTUNING` 为 `1`（vLLM 默认值），则跳过宽限期，首次超时即计入失败次数。设为 `0` 时仍保留宽限期。 |
| npu_usage_threshold | int | AI Cube 利用率阈值（%），默认值：3。仅 vLLM Motor 虚推使用，且须满足 `0 < npu_usage_threshold <= 100`。 |
| max_failure_count | int | 连续虚推失败次数上限，默认值：6。两种 vLLM 虚推模式均使用；达到阈值后 endpoint 降级为 ABNORMAL，但不触发进程重启。 |
| virtual_inference_timeout | float | Motor 周期虚推和全部原生探测的请求超时（秒），默认 5.0，必须为正数。原生模式从首个请求起就用此值设置 `timeout_s`，HTTP 客户端额外预留 1 秒。 |
| virtual_inference_warmup_timeout | float | 仅用于 Motor 首次虚推请求（秒），默认 300.0，必须为正数。原生探测不使用此配置。 |
| health_collector_timeout | int | 推理面 `GET /health` 探测超时（秒），默认值：5。vLLM 与 SGLang 心跳均使用。 |
| health_collector_timeout_retry_attempts | int | 单次 `GET /health` 超时后的最大尝试次数（包含首次请求），默认值：3；仅超时重试。 |
| startup_timeout | int | 原生引擎模型加载启动窗口（秒），默认值：1800。窗口内连接失败保持 STARTING，不判定实例异常。 |

## 其他参数说明

### motor_engine_union_env字段

PD混部场景下，union 原生引擎的环境变量配置在 `env.json` 的 `motor_engine_union_env` 中。示例可参考 `model_configs/vllm/pd_hybrid/qwen3_8b/A3/env.json`。

**配置示例**：

```json
"motor_engine_union_env": {
  "HCCL_BUFFSIZE": 200,
  "PYTORCH_NPU_ALLOC_CONF": "expandable_segments:True",
  "HCCL_OP_EXPANSION_MODE": "AIV",
  "OMP_PROC_BIND": "false",
  "OMP_NUM_THREADS": 100,
  "ASCEND_BUFFER_POOL": "0:0"
}
```

**表8** motor_engine_union_env字段参数说明

| 配置项 | 说明 |
|--------|------|
| motor_common_env | 所有组件共用环境变量，如CANN安装路径、日志根目录。 |
| motor_engine_union_env | PD混部union实例的NPU、HCCL、OMP等环境变量，可按机型与模型进行调优。 |

`motor_common_env.MOTOR_LOG_ROOT_PATH` 是容器内 Motor 管理的原生日志、诊断文件和缓存的公共根，默认 `/root/ascend/log`；目录规则及持久化边界见[日志与诊断文件目录](../maintenance/log_directory.md)。

<a id="prefill_kv_event_config-自动推导"></a>

### kv_conductor_config 自动推导与兼容

Coordinator 的运行时入口为 `motor_coordinator_config.scheduler_config.kv_conductor_config`。完整部署配置推荐在 `user_config.json` 顶层配置 `kv_conductor_config`，由加载器合并。Deployer 只读取顶层配置决定 Conductor 服务是否启用及服务端口，嵌套配置不能代替它。

同一字段建议只写一处。当前合并按嵌套配置 → 顶层配置 → 旧字段 → 引擎推导的顺序补齐；已有非空、非零值保留，空值或 0 会被后续来源补齐，不应依靠跨层重复配置表达覆盖关系。旧 `prefill_kv_event_config` 迁移仅覆盖 `conductor_service`、`http_server_port`、`engine_type`、`model_path`、`block_size`、`endpoint`、`replay_endpoint` 和 `re_register_interval_sec`，不包含 `query_encoding` 及介质端口等新增字段。

Coordinator 会根据实例角色自动识别 P/D 分离或 union 混部拓扑，并根据 `engine_type` 选择 vLLM handoff 或 SGLang bootstrap Adapter。vLLM Connector 允许列表、`MultiConnector` 取 `connectors[0]` 的规则，以及未知 Connector 在启动期 fail-closed 的处理，详情请参见[PD 分离特性说明](../../design/pd_disaggregation.md#vllm-connector-识别允许列表)与[PD 分离服务部署](../deployment/README.md#k8s-pd-disaggregation)。

**表8** kv_conductor_config 自动推导来源

| 来源 | 说明 |
|------|------|
| PD 分离 | 优先读取 `motor_engine_prefill_config`，事件配置提供 `endpoint` / `replay_endpoint`，模型配置提供 `model_path`。 |
| PD 混部 | 无 Prefill 段时读取 `motor_engine_union_config`，推导字段相同；不从 Decode 段推导。|
| block_size | 未显式配置时从选中引擎段的 `block-size` 推导，缺省 `128`；混合 KV 必须核对主组实际事件粒度并显式覆盖。 |
| kv_conductor_config | 顶层字段合并进 `scheduler_config.kv_conductor_config`；HTTP 端口缺省 `13333`，部署启用条件仍需显式配置。 |
