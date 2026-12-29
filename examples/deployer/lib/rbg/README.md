# RBG 部署模板与配置说明

本文适用于包含 RBG 适配实现的 Motor（deployer 镜像必须基于同一代码构建），面向需要在 Kubernetes + Ascend NPU 集群上以 RBG 形态（`deploy_mode: rbg`）部署 Motor 的部署与运维人员：首次部署时按章节顺序完成前置安装、配置、部署与验收，部署成功后可在本文查阅日常运维操作（扩缩容、配置更新与清理）。整体执行顺序见[部署流程概览](#部署流程概览)。本文用 A2、A3、A5 分别代指 Atlas 800I A2 推理服务器（`hardware_type` 为 `800I_A2`，参考配置目录 `A2`）、Atlas 800I A3 超节点服务器（`800I_A3`，目录 `A3`）和 Ascend 950PR&950DT系列产品（`Ascend950`，目录 `A5`）。

RBG 部署方式将 Motor 的 Controller、Coordinator 以及 Prefill、Decode 等推理角色作为一个整体进行编排，由 RBG 控制器统一管理各角色实例的调度、创建与生命周期。主要特性如下：

| 特性 | 说明 |
|------|------|
| 多种部署形态 | 支持 PD 分离（`prefill` / `decode`）、PD 混部（`union`）、多模态编码（`encode`）等形态，以及 KV Store、KV Conductor、MF Store（SGLang）等可选角色，角色说明见[模板中的角色](#模板中的角色) |
| 组级调度 | 默认启用 Volcano 组级 Gang 调度；关闭组调度时各 Pod 独立调度，见[rbg_config 字段](#rbg_config-字段) |
| 实例故障重建 | 通过 `restart_policy_by_role` 配置 Pod 重启时是否重建整个实例，可选 `RecreateRoleInstanceOnPodRestart` 或 `None` |
| 扩缩容 | 支持手动扩缩容与 HPA 自动扩缩容，并可通过 `rbg_config.coordinated_policy` 实现跨角色的协调扩缩容与滚动更新，见[扩缩容](#扩缩容) |
| 多机多卡 | 支持每实例多个 Pod，也支持以 `leaderWorkerPattern` 组织实例 |
| 部署后运维 | 支持运行配置热更新与清理，见[配置更新与清理](#配置更新与清理) |

RBG 部署方式不支持 P2D 和容器快照，完整限制见[支持范围](#支持范围)与[调度规格限制](#调度规格限制)。

## 软件版本依赖

| 软件 | 版本要求 | 说明 |
|------|----------|------|
| Motor | 包含 RBG 适配实现 | deployer 镜像须基于同一代码构建 |
| RBG | v0.8.0 | 提供 RoleBasedGroup 等 CRD 与控制器，安装见[前置组件安装](#前置组件安装) |
| Kubernetes | 不低于 1.28 | RBG v0.8.0 的运行要求 |
| Volcano | MindCluster 配套版本 | 默认组调度使用；Ascend NPU 场景需 MindCluster 的 Ascend-volcano-plugin |
| Helm | 3.x | 使用 Helm 安装 RBG 或部署 Motor 时需要 |
| kubectl | 能访问目标集群 | 前置组件安装、验证与部署 |
| git | 能克隆仓库 | 获取 RBG 源码；没有 git 时使用 RBG 发布包 |
| Python | 不低于 3.11 | 直接运行 `deploy.py` 时需要，并安装 `examples/deployer/requirements.txt` 中的依赖 |
| Docker | 无特定版本要求 | 构建 deployer 镜像、导入离线镜像 |

> [!NOTE] 说明
> Ascend Volcano 调度策略按 mind-cluster v26.2.0 源码核对；Volcano 镜像 tag 以 MindCluster 配套版本为准（示例为 `v1.9.0`，Ascend 镜像 tag 形如 `v1.9.0-v26.x.x`）。各镜像的默认名称见[镜像准备](#镜像准备)。

## 部署流程概览

首次部署按以下顺序执行，每一步的具体操作见对应章节；部署完成后的扩缩容见[扩缩容](#扩缩容)，配置更新与清理及常见问题见[附录](#附录)。

1. 核对环境、工具与镜像，见[前置条件](#前置条件)。
2. 安装 Volcano 与 RBG v0.8.0 控制器及 CRD，并验证安装结果，见[前置组件安装](#前置组件安装)。
3. 按所用硬件（A2、A3 或 A5）准备配置：复制参考配置、设置 `deploy_mode` 与 `rbg_config` 的步骤见[公共配置](#公共配置)，硬件数值、引擎参数与调度注解的差异见[三类硬件参考配置差异](#三类硬件参考配置差异)和对应场景的配置小节（[A2 配置](#a2-配置)、[A3 配置](#a3-配置)、[A5 配置](#a5-配置)）。
4. 创建业务 namespace，先预览、再部署，见 [A2 部署](#部署)。
5. 逐项验收：确认调度结果符合预期、工作负载就绪，并发送实际推理请求，见[部署后验收](#部署后验收)。

部署完成后产生的资源见[部署资源](#部署资源)。

## 模板中的角色

`rbg_template.yaml` 固定包含 9 个角色；未启用的角色保留在模板中，`replicas` 置 0。

| 角色 | 作用 | 默认实例形态 |
|------|------|--------------|
| `controller` | 实例生命周期管理 | `standalonePattern` |
| `coordinator` | 请求调度、推理入口、观测入口 | `standalonePattern` |
| `prefill` / `decode` | PD 分离的引擎角色 | `customComponentsPattern`（`size` 由实例 Pod 数决定） |
| `encode` | 多模态编码（可选） | `customComponentsPattern` |
| `union` | PD 混部（可选） | `customComponentsPattern` |
| `kv-store` | KV Store（可选） | `standalonePattern` |
| `kv-conductor` | KV 亲和（可选） | `standalonePattern` |
| `mf-store` | SGLang MF Store（可选） | `standalonePattern` |

实例形态与对应的配置字段：

- 默认引擎模板的每实例 Pod 数写入 `customComponentsPattern.components[0].size`，配置字段分别为 `single_p_instance_pod_num`、`single_d_instance_pod_num`、`single_e_instance_pod_num` 和 `single_hybrid_instance_pod_num`。
- 引擎角色也支持在模板中使用 `leaderWorkerPattern`；此时每实例 Pod 数写入其 `size`，该值包含 leader。

命名规则：

- 默认引擎 Pod 名为 `{rbg_name}-{role}-{实例序号}-engine-{Pod序号}`。
- `leaderWorkerPattern` 的 Pod 名为 `{rbg_name}-{role}-{实例序号}-{Pod序号}`。
- 业务 Service 命名为 `{模板名}-{logical_service_name}-0-{role}`（`mf-store` 例外，保留模板名），例如 `mindie-motor-coordinator-obs-vllm-0-coordinator`。

## 部署资源

部署完成后，RBG 控制器按 `RoleBasedGroup → RoleInstanceSet → RoleInstance → Pod` 逐级创建资源。以 RBG 名 `vllm`、Prefill 角色 2 个实例、每实例 1 个 Pod、namespace 为 `mindie` 为例，部署产生的资源如下：

| 资源 | API 版本 | 名称示例 | 创建方 | 作用 |
|------|----------|----------|--------|------|
| RoleBasedGroup | `workloads.x-k8s.io/v1alpha2` | `vllm` | deploy.py | 整组服务的入口，定义全部角色 |
| CoordinatedPolicy | `workloads.x-k8s.io/v1alpha2` | `vllm` | deploy.py | 跨角色协调扩缩容与滚动更新策略 |
| RoleBasedGroupScalingAdapter | `workloads.x-k8s.io/v1alpha2` | `vllm-prefill`、`vllm-decode` | RBG 控制器 | 启用 HPA 时为角色创建，提供实例数伸缩接口 |
| HorizontalPodAutoscaler | `autoscaling/v2` | `vllm-prefill-hpa`、`vllm-decode-hpa` | deploy.py | 配置 `scaling_policy` 时创建 |
| RoleInstanceSet | `workloads.x-k8s.io/v1alpha2` | `vllm-prefill` | RBG 控制器 | 管理一个角色的全部实例，角色的 `replicas` 在这一层生效 |
| RoleInstance | `workloads.x-k8s.io/v1alpha2` | `vllm-prefill-0`、`vllm-prefill-1` | RBG 控制器 | 一个完整实例；`restart_policy_by_role` 的实例联动重建以它为单位 |
| Pod | `v1` | `vllm-prefill-0-engine-0`、`vllm-prefill-1-engine-0` | RBG 控制器 | 实例中的一个 Pod |
| PodGroup | `scheduling.volcano.sh/v1beta1` | `vllm` | RBG 控制器 | 启用组调度时创建，用于组级 Gang 调度 |
| Service（业务） | `v1` | `mindie-motor-coordinator-infer-vllm-0-coordinator` 等 | deploy.py | 对外提供推理、管理与观测入口 |
| Service（原生 headless） | `v1` | `s-vllm-prefill` | RBG 控制器 | 供同角色 Pod 之间按域名互相访问 |
| ConfigMap | `v1` | `motor-config` | deploy.py | 运行时配置，包含 `user_config.json`、`env.json` 与启动脚本 |
| ServiceAccount | `v1` | `mindie-motor-controller` | deploy.py | 运行时组件使用的账号 |
| ClusterRole | `rbac.authorization.k8s.io/v1` | `mindie-controller-role-<namespace>-<rbg_name>` | deploy.py | 运行时权限 |
| ClusterRoleBinding | `rbac.authorization.k8s.io/v1` | `mindie-controller-binding-<namespace>-<rbg_name>` | deploy.py | 绑定运行时 ClusterRole |
| PersistentVolumeClaim | `v1` | 按需创建 | deploy.py | 配置了数据卷时创建，清理时保留 |

未启用 HPA 时不创建 Adapter 与 HPA，关闭组调度时不创建 PodGroup，未配置数据卷时不创建 PVC。

每个实例的 Pod 数大于 1 时，同一个 RoleInstance 下会有多个 Pod，例如 `vllm-prefill-0-engine-0`、`vllm-prefill-0-engine-1`。

RBG 控制器创建的 Pod 以及 `deploy.py` 提交的业务 Service 都带有 `rbg.workloads.x-k8s.io/group-name: <rbg_name>` 和 `rbg.workloads.x-k8s.io/role-name: <角色名>` 两个标签，可以用它们列出整组资源：

```bash
kubectl get pods -n mindie -l "rbg.workloads.x-k8s.io/group-name=vllm" -o wide
kubectl get roleinstancesets,roleinstances -n mindie
kubectl get svc -n mindie -l "rbg.workloads.x-k8s.io/group-name=vllm"
```

> [!NOTE] 说明
> 原生 headless Service 由 RBG 控制器创建和管理，清理时随 RBG 一起删除，不要手动删除或修改它。业务 Service 也不能命名成 `s-{rbg_name}-{角色名}` 或 `{rbg_name}-{角色名}`，否则 `deploy.py` 会报 `Business Service conflicts with a native RBG headless Service` 并拒绝部署。

## 前置条件

### 环境与工具

| 项目 | 要求 |
|------|------|
| Kubernetes | 版本不低于 1.28，这是 RBG v0.8.0 的要求；按 RBG Chart 默认值，控制器运行 2 个副本，每个副本 requests 为 100m CPU、256Mi 内存（limits 为 1 CPU、1536Mi），集群需有可调度节点 |
| kubectl | 能连接目标集群。deployer 镜像已内置 kubectl，通过 Helm 或 Kubernetes Job 部署时管理节点无需为 `deploy.py` 单独安装 |
| Helm 3 | 使用 Helm 安装 RBG，或使用 Helm 部署 Motor 时需要 |
| git 或离线安装包 | 有 git 时克隆 RBG 源码；没有 git 时使用 RBG 发布包 `rbgs-<version>.tgz` |
| Docker | 构建 deployer 镜像；导入离线镜像 |
| Python | 直接运行 `deploy.py` 时需要，版本不低于 3.11，并安装 `examples/deployer/requirements.txt` 中的依赖 |

### 镜像准备

| 镜像 | 默认名称与 tag |
|------|----------------|
| Volcano | `volcanosh/vc-controller-manager`、`volcanosh/vc-scheduler`；tag 以 MindCluster 配套版本为准（示例为 `v1.9.0`，Ascend 镜像 tag 形如 `v1.9.0-v26.x.x`） |
| RBG 控制器 | `rolebasedgroup/rbgs-controller:v0.8.0-16705159`（Docker Hub） |
| CRD Upgrader | `rolebasedgroup/rbgs-upgrade-crd:v0.8.0-16705159`（Docker Hub） |
| deployer | `mindie-motor-deployer:latest`（仓库清单的默认值，建议改用明确的 tag） |

## 前置组件安装

Motor 的 `deploy_mode: rbg` 依赖 RBG v0.8.0 控制器、配套 CRD 和 Volcano。Motor 的部署 Chart 和 `deploy.py` 不负责安装这些组件，需在部署 Motor 前单独完成。开始前请先完成[前置条件](#前置条件)中的环境与镜像检查。除特别说明外，以下命令均以 root 用户在 Kubernetes 管理节点上执行，使用的 kubeconfig 需具备集群管理员权限。

### 安装 Volcano

Ascend NPU 场景建议使用 MindCluster 提供的 Volcano 软件包（包含 `vc-scheduler`、
`vc-controller-manager` 和 Ascend-volcano-plugin）。完整步骤见[MindCluster Volcano 安装指导](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md)，仓库内的[环境准备](../../../../docs/zh/user_guide/environment_preparation.md)也引用了同一章节。
以下为最小流程，Volcano 版本和镜像 tag 以 MindCluster 配套版本为准（示例为 `v1.9.0`， Ascend 镜像 tag 形如 `v1.9.0-v26.x.x`）。

1. 以 root 用户登录 Kubernetes 管理节点，执行以下命令确认 Volcano 镜像和版本号：

    ```bash
    docker images | grep volcanosh
    # 节点容器运行时为 containerd 时，改用：crictl images | grep volcanosh
    ```

    预期回显（示例，tag 以实际配套版本为准）：

    ```text
    volcanosh/vc-controller-manager      v1.9.0              84c73128cc55        3 days ago          44.5MB
    volcanosh/vc-scheduler               v1.9.0              e90c114c75b1        3 days ago          188MB
    ```

    成功判据：`vc-controller-manager` 与 `vc-scheduler` 两个镜像均存在。没有回显时，请按 MindCluster 指导的“准备镜像”章节制作或导入镜像，然后重新确认。

2. 将 Volcano 软件包解压后 `v{version}` 目录中的 `volcano-v{version}.yaml` 拷贝到管理节点的任意目录。

3. 单机场景或未安装 ClusterD 时，修改 `volcano-v{version}.yaml`：在 `volcano-scheduler.conf` 的
   `init-params` 参数中把 `useClusterInfoManager` 设为 `"false"`，其他参数保持不变。已安装 ClusterD 的多机集群可跳过本步骤。

    ```yaml
        data:
          volcano-scheduler.conf: |
            ...
            configurations:
              - name: init-params
                arguments: {..., "useClusterInfoManager": "false", ...}
    ```

    > [!WARNING] 注意
    > `useClusterInfoManager` 默认为 `true`，表示 Volcano 读取 ClusterD 上报的 ConfigMap。未安装 ClusterD 时必须改为 `false`，否则 Volcano 无法正常调度任务。MindCluster 文档注明后续版本将不再支持 `false` 所依赖的 Ascend Device Plugin 与 NodeD 上报方式，长期使用的集群建议安装 ClusterD 并保持默认值。

4. 在管理节点进入 YAML 所在目录，执行以下命令启动 Volcano（耗时与镜像拉取有关）：

    ```bash
    kubectl apply -f volcano-v{version}.yaml
    ```

    预期回显（节选）：

    ```text
    namespace/volcano-system created
    configmap/volcano-scheduler-configmap created
    deployment.apps/volcano-scheduler created
    deployment.apps/volcano-controllers created
    customresourcedefinition.apiextensions.k8s.io/podgroups.scheduling.volcano.sh created
    customresourcedefinition.apiextensions.k8s.io/queues.scheduling.volcano.sh created
    ```

    成功判据：命令退出码为 0，回显中包含 `deployment.apps/volcano-scheduler`、
    `deployment.apps/volcano-controllers` 以及 PodGroup、Queue 对应的 CRD，且没有 `error`。
    重复执行时资源显示为 `configured` 或 `unchanged`。

5. 在管理节点执行以下命令确认组件状态：

    ```bash
    kubectl get pods -n volcano-system
    ```

    预期回显：

    ```text
    NAME                                       READY   STATUS    RESTARTS   AGE
    volcano-controllers-<模板哈希>-<随机后缀>   1/1     Running   0          1m
    volcano-scheduler-<模板哈希>-<随机后缀>     1/1     Running   0          1m
    ```

    成功判据：`volcano-controllers` 与 `volcano-scheduler` 的 Pod 均为 `1/1 Running`。耗时与镜像拉取有关，镜像已导入节点时通常在 1 分钟左右。若 Pod 状态为 `CrashLoopBackOff`，或
    `volcano-scheduler` 为 `Running` 但调度异常，请分别参考 MindCluster 的[手动安装 Volcano 后，Pod 状态为：CrashLoopBackOff](https://gitcode.com/Ascend/mind-cluster/issues/347)和 [Volcano组件工作异常，日志出现Failed to get plugin](https://gitcode.com/Ascend/mind-cluster/issues/348)排查。

6. 在管理节点执行以下命令确认 Volcano 队列已存在：

    ```bash
    kubectl get queues.scheduling.volcano.sh
    ```

    成功判据：回显中包含 `motor_deploy_config.scheduling_queue` 指定的队列名（示例为 `default`）。
    队列不存在时，请由集群管理员按 Volcano 官方文档创建同名 Queue 后再部署 Motor。

非 Ascend NPU 场景也可以按开源 Volcano 官方 Helm Chart 安装，具体命令以开源 Volcano 官方文档为准；Ascend NPU 调度需要 MindCluster 的 Ascend-volcano-plugin，不建议直接用开源 Chart 替代。

### 安装 RBG v0.8.0

要求 Kubernetes 不低于 1.28，并且已完成[安装 Volcano](#安装-volcano)；使用 Helm 安装时还需 Helm 3。
以下命令在 Kubernetes 管理节点上执行，所有路径均使用绝对路径或发布包文件名，无需切换当前目录。

> [!IMPORTANT] 重要
> 下文提供 Helm 与 kubectl 清单两种安装方式，二者任选其一即可，不要对同一个集群各执行一遍：两种方式都会创建 `rbgs-system` 中的 `rbgs-controller-manager`，混用会互相覆盖。仓库其他文档（如 `examples/deployer/README.md` 和云原生部署说明）给出的安装命令与本节的 Helm 方式相同，执行其中任何一组即可。

**准备安装材料（二选一）。**

方式一，管理节点可访问 GitHub 时，克隆 RBG v0.8.0 源码。`RBG_SOURCE_DIR` 替换为尚未存在的绝对目录：

```bash
RBG_SOURCE_DIR=/tmp/rbg-v0.8.0
git clone --branch v0.8.0 --single-branch https://github.com/sgl-project/rbg.git "$RBG_SOURCE_DIR"
git -C "$RBG_SOURCE_DIR" describe --tags --exact-match
```

预期回显：最后一条命令输出 `v0.8.0`。成功判据：克隆命令退出码为 0 且版本检查输出 `v0.8.0`。
耗时与网络有关。

方式二，管理节点没有 git 或无法访问 GitHub 时，使用 RBG 发布包。发布包地址格式为
`https://github.com/sgl-project/rbg/releases/download/v<version>/rbgs-<version>.tgz`，v0.8.0 对应
`https://github.com/sgl-project/rbg/releases/download/v0.8.0/rbgs-0.8.0.tgz`。在可联网的机器上下载后拷贝到管理节点，再在管理节点确认发布包：

```bash
helm show chart ./rbgs-0.8.0.tgz
```

预期回显包含：

```text
name: rbgs
version: 0.8.0
appVersion: "0.8.0-16705159"
```

> [!NOTE] 说明
> 发布包只包含 Helm Chart，适用于下文的 Helm 安装方式；kubectl 清单安装方式需要源码目录中的 `deploy/kubectl/manifests.yaml`。管理节点可访问 GitHub 时，也可以把 Helm 命令中的 Chart 路径直接换成发布包地址。

**准备镜像（离线环境）。** RBG Chart 默认从 Docker Hub 拉取控制器镜像
`rolebasedgroup/rbgs-controller:v0.8.0-16705159` 和 CRD Upgrader 镜像
`rolebasedgroup/rbgs-upgrade-crd:v0.8.0-16705159`。离线环境请按[镜像准备](#镜像准备)导入镜像或推送到私有仓库，私有仓库需要认证时用 `--set global.imagePullSecrets[0].name=<Secret 名称>` 指定拉取密钥（该参数同时作用于控制器 Deployment 和 CRD Upgrader Job）。该参数引用的 Secret 需位于 `rbgs-system` namespace：请先执行 `kubectl create namespace rbgs-system` 并在其中创建 Secret，再执行安装命令（`--create-namespace` 对已存在的 namespace 无影响）。

然后选择 Helm 或 kubectl 安装。生产环境优先使用 Helm，避免手工 patch 在升级时被覆盖。

**使用 Helm 安装。**

1. 在管理节点执行以下命令安装 RBG。`RBG_CHART` 指向源码中的 Chart 目录或发布包文件；
   `--wait` 默认最多等待 5 分钟，耗时与镜像拉取有关：

    ```bash
    # 二选一：源码方式（方式一）使用下面这行
    RBG_CHART="$RBG_SOURCE_DIR/deploy/helm/rbgs"
    # 发布包方式（方式二）改用下面这行，并注释掉上一行
    # RBG_CHART=./rbgs-0.8.0.tgz
    helm upgrade --install rbgs "$RBG_CHART" \
      --create-namespace \
      --namespace rbgs-system \
      --set controller.features.gangScheduling.schedulerName=volcano \
      --wait
    ```

    预期回显（关键字段）：

    ```text
    NAME: rbgs
    NAMESPACE: rbgs-system
    STATUS: deployed
    REVISION: 1
    ```

    成功判据：`STATUS` 为 `deployed`，且命令正常返回。再次执行同一命令时 `REVISION` 递增，
    `STATUS` 仍为 `deployed`。

2. 使用私有仓库时，在上面的命令中追加以下参数，把两个镜像指向私有仓库：

    ```bash
      --set controller.image.repository=<私有仓库地址>/rbgs-controller \
      --set controller.image.tag=v0.8.0-16705159 \
      --set crdUpgrade.image.repository=<私有仓库地址>/rbgs-upgrade-crd \
      --set crdUpgrade.image.tag=v0.8.0-16705159
    ```

    成功判据：与上一步相同。安装完成后可执行 `helm get values rbgs -n rbgs-system`，回显中
    `schedulerName: volcano` 以及两个镜像的 `repository`、`tag` 与所填参数一致。

RBG Chart 的 `controller.features.gangScheduling.schedulerName` 默认是 `scheduler-plugins`；
使用 Volcano 时必须显式设置为 `volcano`。Chart 默认启用 CRD Upgrader Job
（`rbgs-crds-upgrade-080-16705159`），它在安装和升级前运行，负责安装或升级配套 CRD；
该 Job 成功后会被 Helm 自动删除。

**使用 kubectl 清单安装（替代方式）。**

1. 在管理节点执行以下命令应用清单。清单包含体积较大的 CRD，请按上游指导使用 `--server-side`：

    ```bash
    kubectl apply --server-side -f "$RBG_SOURCE_DIR/deploy/kubectl/manifests.yaml"
    ```

    预期回显：每行形如 `<资源>/<名称> serverside-applied`，其中包含 `namespace/rbgs-system`、
    `workloads.x-k8s.io` 组的各 CRD 以及 `deployment.apps/rbgs-controller-manager`，且没有 `error`。
    离线环境需在执行前把清单中的控制器镜像改为私有仓库地址。

2. kubectl 清单默认使用 `scheduler-plugins`，执行以下命令补充 Volcano 参数：

    ```bash
    kubectl -n rbgs-system patch deploy rbgs-controller-manager --type=json \
      -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--scheduler-name=volcano"}]'
    ```

    预期回显：

    ```text
    deployment.apps/rbgs-controller-manager patched
    ```

    > [!WARNING] 注意
    > 该 patch 是追加操作，重复执行会重复追加 `--scheduler-name=volcano`。再次执行前，先用 `kubectl -n rbgs-system get deploy rbgs-controller-manager -o jsonpath='{.spec.template.spec.containers[0].args}'` 确认参数尚未存在。

3. 在管理节点执行以下命令等待控制器可用（最长等待 5 分钟，耗时与镜像拉取有关）：

    ```bash
    kubectl wait deploy/rbgs-controller-manager -n rbgs-system \
      --for=condition=available --timeout=5m
    ```

    预期回显：

    ```text
    deployment.apps/rbgs-controller-manager condition met
    ```

    回显 `error: timed out waiting for the condition on deployments/rbgs-controller-manager` 表示超时，请按[安装失败排查](#安装失败排查)处理。

### 验证安装

以 root 用户在 Kubernetes 管理节点执行以下命令，全部满足后再部署 Motor。

1. 执行以下命令确认 RBG 控制器 Deployment 和 Pod 正常：

    ```bash
    kubectl -n rbgs-system get deploy rbgs-controller-manager
    kubectl -n rbgs-system get pods -l control-plane=rbgs-controller
    ```

    预期回显：

    ```text
    NAME                     READY   UP-TO-DATE   AVAILABLE   AGE
    rbgs-controller-manager  2/2     2            2           10m

    NAME                                           READY   STATUS    RESTARTS   AGE
    rbgs-controller-manager-<模板哈希>-<随机后缀>   1/1     Running   0          10m
    rbgs-controller-manager-<模板哈希>-<随机后缀>   1/1     Running   0          10m
    ```

    成功判据：Deployment 的 `READY` 与 `AVAILABLE` 等于副本数（两种安装方式的默认副本数均为 2），所有 Pod 的 `STATUS` 为 `Running`、`READY` 为 `1/1`。

2. 执行以下命令确认控制器使用 volcano：

    ```bash
    kubectl -n rbgs-system get deploy rbgs-controller-manager \
      -o jsonpath='{.spec.template.spec.containers[0].args}'
    ```

    预期回显：参数列表中包含 `"--scheduler-name=volcano"`。kubectl 清单方式安装并完成 patch 后的回显为：

    ```text
    ["--metrics-bind-address=:8443","--leader-elect","--health-probe-bind-address=:8081","--scheduler-name=volcano"]
    ```

    按 Helm 方式安装时，回显中还包含 Chart 默认追加的调优参数，`--scheduler-name=volcano` 位于 `--kube-api-burst=30` 之后：

    ```text
    ["--metrics-bind-address=:8443","--leader-elect","--health-probe-bind-address=:8081","--max-concurrent-reconciles=10","--kube-api-qps=20","--kube-api-burst=30","--scheduler-name=volcano","--enable-deprecated-workload-types=true"]
    ```

    成功判据：回显包含 `--scheduler-name=volcano`。缺少该参数时，按[安装 RBG v0.8.0](#安装-rbg-v080)重新执行 Helm 安装命令或 JSON patch。

3. 执行以下命令确认 CRD 已安装：

    ```bash
    kubectl get crd | grep workloads.x-k8s.io
    kubectl api-resources | grep workloads.x-k8s.io
    ```

    成功判据：第一条命令的输出包含下列 5 个 CRD；按 Helm 方式安装时共 10 行，按 kubectl 清单方式安装时共 8 行，后者少的是 `instances` 和 `instancesets`（kubectl 清单 `deploy/kubectl/manifests.yaml` 不包含它们，Motor 部署流程也不使用它们）。第二条命令的输出中至少包含以下 CRD（Motor 部署流程检查的部分）：

    - `rolebasedgroups.workloads.x-k8s.io`
    - `coordinatedpolicies.workloads.x-k8s.io`
    - `roleinstancesets.workloads.x-k8s.io`
    - `roleinstances.workloads.x-k8s.io`
    - `rolebasedgroupscalingadapters.workloads.x-k8s.io`

    其余 CRD 为 `clusterengineruntimeprofiles`、`rolebasedgroupsets`、`rolebasedgroupwarmups`（两种方式都安装），以及仅 Helm 方式安装的 `instances`、`instancesets`，均以 `.workloads.x-k8s.io` 结尾。

4. 执行以下命令确认 Motor 检查的 5 个 CRD 均已提供（served）`v1alpha2` 版本：

    ```bash
    for r in rolebasedgroups coordinatedpolicies roleinstancesets roleinstances rolebasedgroupscalingadapters; do
      kubectl get crd "$r.workloads.x-k8s.io" \
        -o jsonpath='{.metadata.name}{" "}{range .spec.versions[*]}{.name}={.served}{" "}{end}{"\n"}'
    done
    ```

    预期回显：共 5 行，每行都包含 `v1alpha2=true`。成功判据：5 行齐全且均为 `v1alpha2=true`；
    否则 Motor 部署会报 `Missing served v1alpha2 CRD <名称>`，请按[安装失败排查](#安装失败排查)处理。

`volcano-system` 用于 Volcano，`rbgs-system` 用于 RBG 控制器；Motor 的 RBG 业务负载部署在
`motor_deploy_config.job_id` 对应的业务 namespace 中，每个业务 namespace 只部署一套 RBG。
验证通过后，请按[按硬件场景配置、部署与验证](#按硬件场景配置部署与验证)准备 `user_config.json` 并部署。

## 配置与部署

### rbg_config 字段

`rbg_config` 是 `user_config.json` 中 `motor_deploy_config` 对象内的配置项，完整路径为 `motor_deploy_config.rbg_config`，不是独立的 `rbg.config` 文件。它的六个顶层字段都有默认值，只需要在要修改默认行为时才填写，省略的字段由 Motor 按默认值处理。本节先给出完整示例，再说明各字段的类型、默认值与修改方式。

#### 完整 rbg_config 示例

以下为 PD 分离、未启用 DP 降级场景的配置片段，示例 namespace 为 `mindie`。

```json
{
  "motor_deploy_config": {
    "deploy_mode": "rbg",
    "job_id": "mindie",
    "scheduling_queue": "default",
    "rbg_config": {
      "name": "vllm",
      "logical_service_name": "vllm",
      "gang_scheduling": true,
      "scheduler_name": "volcano",
      "restart_policy_by_role": {
        "prefill": "RecreateRoleInstanceOnPodRestart",
        "decode": "RecreateRoleInstanceOnPodRestart"
      },
      "coordinated_policy": {
        "policies": [
          {
            "name": "engine-scaling",
            "roles": ["prefill", "decode"],
            "strategy": {
              "scaling": {
                "maxSkew": "100%",
                "progression": "OrderReady"
              },
              "rollingUpdate": {
                "maxSkew": 1,
                "partition": 0,
                "maxUnavailable": 1
              }
            }
          }
        ]
      }
    }
  }
}
```

> [!NOTE] 说明
> 示例把全部字段显式填写，是为了说明配置结构；实际部署可按下表省略不需要修改默认值的字段。使用时应将示例按字段合并到对应硬件的完整 `user_config.json` 中，保留原有实例数、Pod/NPU 数、镜像、权重、引擎和 KV 配置，不能用此片段替换整个文件。

#### 字段类型、默认值与修改方式

下表中的字段均位于 `motor_deploy_config.rbg_config`，六个顶层字段均可省略：

| 字段 | 类型与默认值 | 作用与取值限制 |
|------|--------------|----------------|
| `name` | string；缺省等于 `logical_service_name` | RBG 名称、Pod 名前缀、原生 headless Service 的 `s-{name}-{role}` 前缀，以及 `rbg.workloads.x-k8s.io/group-name` 标签值。使用小写字母、数字和连字符，首尾为字母或数字，最多 63 字符；派生资源名还需满足长度校验 |
| `logical_service_name` | string；缺省 `vllm` | 业务 Service 名称中缀及实例业务标识，例如 `vllm-0`；采用与 `name` 相同的 DNS 名称格式。它与引擎的 `served_model_name` 用途不同，不必同名 |
| `gang_scheduling` | boolean；首次部署 `true`，更新时省略沿用线上值 | 是否创建 RBG 组级 PodGroup。启用时必须使用 `volcano`，且角色/组件不能存在依赖；不要填写字符串 `"true"` |
| `scheduler_name` | 非空 string；首次部署 `volcano`，更新时省略沿用线上值 | 所有角色 Pod 的 `schedulerName`。启用 Gang 或带 Ascend 硬件注解时必须为 `volcano`；更改此项不等于配置 RBG 控制器的 scheduler 参数 |
| `restart_policy_by_role` | object；省略的引擎角色通常为 `RecreateRoleInstanceOnPodRestart` | 键为已启用的 `prefill`、`decode`、`encode` 或 `union`；值仅允许 `None`、`RecreateRoleInstanceOnPodRestart`。`None` 关闭实例联动重建；满足 DP 降级条件的 Decode/Union 只能为 `None`，不能填 Controller、Coordinator 或未启用角色 |
| `coordinated_policy` | object；首次省略生成默认协调策略，更新时省略通常保留线上策略 | `policies` 必须为非空数组；规则名唯一、角色不得重复归属不同规则，且只能引用当前业务形态的引擎角色。`strategy` 至少包含 `scaling` 或 `rollingUpdate`，写法见[完整 rbg_config 示例](#完整-rbg_config-示例) |

示例中的三个外层字段位于 `motor_deploy_config`，不要放进 `rbg_config`：

| 字段 | 示例值 | 说明 |
|------|--------|------|
| `deploy_mode` | `rbg` | 选择 Motor RBG 部署入口，必须显式设置，否则默认走 InferServiceSet |
| `job_id` | `mindie` | 业务 namespace，采用上述 DNS 名称格式；部署前 namespace 必须已存在 |
| `scheduling_queue` | `default` | Volcano 队列名，需提前存在；首次省略时 Motor 不显式指定队列，更新时省略沿用线上组队列。仅在启用组调度时控制 RBG 组级 PodGroup 的队列 |

> [!NOTE] 说明
> `rollingUpdate` 是可选的跨角色滚动更新协调；不需要时可删除整个 `rollingUpdate` 对象，默认协调策略只包含 `scaling`。这组参数不负责启用 HPA；HPA 由 `user_config.json` 顶层的 `scaling_policy` 配置，见[扩缩容](#扩缩容)。

<!-- -->

> [!IMPORTANT] 重要
> 不要在 `rbg_config` 中填写 `sp-block`、硬件策略、Pod/NPU 数或 `baseDelaySeconds` / `maxDelaySeconds`。`sp-block` 和硬件策略由生成器根据硬件自动写入，见[按硬件场景配置、部署与验证](#按硬件场景配置部署与验证)；重启退避时间来自 RBG YAML 模板，不由此对象读取。

<!-- -->

> [!IMPORTANT] 重要
> 修改 Gang、scheduler、queue 或活动引擎的重启策略，需要清理后重新部署；修改 RBG 名称、业务名称或 namespace 时也应按新部署处理。清理方法见[配置更新与清理](#配置更新与清理)。协调策略通过正常部署命令重新提交（见 [A2 部署](#部署)），不能通过 `--update_config` 或 `--update_scaling_policy` 修改。配置源码见本文 Motor 基线的 `lib/rbg/config.py`、`render.py` 和 `scaling.py`。

`restart_policy_by_role` 的取值与 DP 降级条件相关：

- DP 降级条件包括 Controller 开启容错和 `enable_dp_scale_down`，且对应 Decode/Union 引擎启用容错。
- `restart_policy_by_role` 使用完整角色名作为键，例如 `decode`。

实例数与副本的对应关系如下，这些数量字段位于 `motor_deploy_config`，不在 `rbg_config` 中：

- `p_instances_num`、`d_instances_num`、`e_instances_num`、`hybrid_instances_num`
  → `spec.roles[].replicas`
- `single_p_instance_pod_num` / `single_d_instance_pod_num` / `single_e_instance_pod_num` /
  `single_hybrid_instance_pod_num` → 每个实例的 Pod 数
- `p_pod_npu_num` / `d_pod_npu_num` / `e_pod_npu_num` / `hybrid_pod_npu_num` → 每个引擎 Pod 的 NPU 数量

### 按硬件场景配置、部署与验证

RBG 部署以匹配模型、引擎和硬件的现有 `user_config.json` 参考配置为起点。本章按 Atlas 800I A2推理服务器（A2）、Atlas 800I A3超节点服务器（A3）和 Ascend 950PR&950DT系列产品（A5）三个场景说明配置、部署与验证：与硬件无关的配置步骤见[公共配置](#公共配置)，三类硬件的参考配置差异见[三类硬件参考配置差异](#三类硬件参考配置差异)；A2 给出完整的部署与验收步骤，A3、A5 只列出差异，重复的步骤链接到 A2 的对应小节。

#### 三类硬件参考配置差异

以下以仓库现有的 DeepSeek-V4.1-Flash vLLM 参考配置展示三类硬件的差异。表中数值取自所链接的原文件；迁移后仍需检查[调度规格限制](#调度规格限制)。

| 硬件及配置来源 | `hardware_type` | P/D 实例数 | 每实例 Pod 数（P/D） | 每 Pod NPU 数（P/D） | P DP×TP×PP | D DP×TP×PP | KV 配置 |
|----------------|-----------------|------------|----------------------|----------------------|------------|------------|---------|
| [A2 配置](../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2/user_config.json) | `800I_A2` | 1 / 1 | 2 / 2 | 8 / 8 | 4×4×1 | 8×2×1 | mooncake |
| [A3 配置](../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3/user_config.json) | `800I_A3` | 1 / 1 | 1 / 1 | 16 / 16 | 4×4×1 | 8×2×1 | memcache standalone |
| [A5 配置](../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5/user_config.json) | `Ascend950` | 1 / 1 | 1 / 1 | 8 / 8 | 8×1×1 | 8×1×1 | memcache inprocess |

每个实例的 `Pod 数 × 每 Pod NPU 数` 与其 `DP × TP × PP` 在上述参考配置中均相等：A2、A3 的 P/D 每实例均为 16 NPU，A5 均为 8 NPU。初始 P+D 总申请量分别为 32、32、16 NPU。

> [!IMPORTANT] 重要
> 每个 Pod 的 NPU 必须由同一 Kubernetes Node 提供，不能把多个节点的零散资源拼成一个 Pod。

引擎和通信参数也必须随硬件成套替换：

| 参数（P / D） | A2 | A3 | A5 |
|---------------|----|----|----|
| `quantization` | `ascend` / `ascend` | `ascend` / `ascend` | `deepseek_v4_fp8` / `deepseek_v4_fp8` |
| `max-num-batched-tokens` | 4096 / 512 | 8192 / 512 | 5120 / 1024 |
| `max-num-seqs` | 16 / 72 | 16 / 72 | 16 / 64 |
| MooncakeHybridConnector 的 `kv_port` | `30000` / `30100` | `30000` / `30100` | `26010` / `27010` |
| `HCCL_OP_EXPANSION_MODE` | `AIV` / 未显式设置 | `AIV` / 未显式设置 | `CCU_SCHED` / `CCU_SCHED` |
| `HCCL_BUFFSIZE` | 1024 / 1800 | 1024 / 4096 | 1024 / 1600 |
| `HCCL_CONNECT_TIMEOUT` | 1200 / 1200 | 1200 / 1200 | 1200 / 1200 |
| `HCCL_EXEC_TIMEOUT` | 204 / 204 | 未显式设置 / 未显式设置 | 2040 / 2040 |
| `MOTOR_ENABLE_IPC_HOST`（公共环境） | 1 | 1 | 1 |

> [!NOTE] 说明
> “未显式设置”表示原 `env.json` 中没有该项，不应自行补成其他硬件的取值。表中的端口是对应 connector 内的初始值，不要将 A5 的端口改回 A2 / A3 的值；运行时端口分配仍遵循 NodeManager 配置。

<!-- -->

> [!WARNING] 注意
> 不能只修改硬件名称。仓库中云原生 RBG 示例 [`k8s/configmap-user-config-rbg.yaml`](../../../cloud_native_deploy/k8s/configmap-user-config-rbg.yaml) 的 `hardware_type` 为 `800I_A3`、P/D 均为单 Pod、每 Pod 16 NPU；使用 A2、A5 或其他模型时，需要替换对应的硬件、数量、引擎配置及 `env.json`。

#### 公共配置

以下配置步骤与具体硬件无关，A2、A3、A5 三个场景共用；参考配置目录、实例数与引擎和通信参数等硬件相关配置见对应场景小节。

1. 在 Motor 源码根目录设置配置目录 `CONFIG_DIR`，并复制所用硬件的参考配置目录（A2、A3、A5 分别使用 `A2`、`A3`、`A5` 子目录，下例为 A2）：

    ```bash
    CONFIG_DIR=/path/to/rbg-config
    cp -r model_configs/vllm/models/deepseek_v4.1_flash/A2 "$CONFIG_DIR"
    ls "$CONFIG_DIR"
    ```

    `/path/to/rbg-config` 需替换为实际可写路径，其父目录必须已存在，目录本身可以不存在。`ls` 的输出应包含 `env.json` 和 `user_config.json`。

2. 在 `$CONFIG_DIR/user_config.json` 的 `motor_deploy_config` 中新增 `"deploy_mode": "rbg"`。

3. 将 `image_name`、`weight_mount_path` 的占位符改为实际值；把 `job_id` 改为业务 namespace（示例为 `mindie`，正式部署会按该值自动创建 namespace，`--dry-run` 前需先手动创建）。仓库中 A2、A3、A5 参考配置的 `job_id` 均为 `mindie-motor`，与本文示例的 `mindie` 不同：沿用本文示例时改为 `"job_id": "mindie"`；保留 `mindie-motor` 时，需把后文命令中的 `-n mindie` 同步改为 `-n mindie-motor`。

4. 按需填写 `rbg_config`：需要自定义 RBG 名称或业务名称时添加 `name` / `logical_service_name`，其余字段仅在需要修改默认行为时填写，见[rbg_config 字段](#rbg_config-字段)。首次部署省略 `gang_scheduling`、`scheduler_name` 时分别默认为 `true`、`volcano`。

5. 若原配置显式启用了 `motor_controller_config.fault_tolerance_config.enable_scale_p2d` 或 `motor_container_snapshot_config.enable_snapshot`，改为 `false`（RBG 均不支持，见[支持范围](#支持范围)）。

6. 确认 `$CONFIG_DIR/env.json` 是所用硬件的完整文件；RBG 适配不会把一种硬件的通信配置转换为另一种。`prefill_node_selector` / `decode_node_selector` 仅附加业务标签，不能覆盖生成器要求的硬件标签，调度注解见[调度规格限制](#调度规格限制)。

#### A2 场景（Atlas 800I A2推理服务器）

A2 的公共配置见[公共配置](#公共配置)；本节给出 A2 的完整部署与验收步骤，A3、A5 的相同步骤链接到本节，只列出差异。

##### A2 配置

- 对照[三类硬件参考配置差异](#三类硬件参考配置差异)中的 A2 列核对实例数、每实例 Pod 数、每 Pod NPU 数与引擎、通信参数：A2 参考配置的 `hardware_type` 为 `800I_A2`，P/D 各 1 个实例、每实例 2 个 Pod、每 Pod 8 NPU，P/D 并行配置为 4×4×1、8×2×1，KV 为 mooncake；`max-num-batched-tokens` 为 4096 / 512，`HCCL_BUFFSIZE` 为 1024 / 1800，`HCCL_EXEC_TIMEOUT` 为 204 / 204。
- A2 参考配置每实例包含 2 个 Pod，须按[多 Pod 实例的组调度限制](#多-pod-实例的组调度限制)设置 `rbg_config.gang_scheduling: false`，或改用每实例单 Pod 的配置。
- 以下字段由生成器根据硬件自动写入，不需要手工填写（处理逻辑见 [`pods.py` 的 `_hardware`](pods.py) 和 [`generator/engine.py`](../generator/engine.py)）：节点选择器 `accelerator=huawei-Ascend910` 与集群节点上的 `accelerator-type`（A2 一般为 `module-910b-8`）；NPU 资源名为 `huawei.com/Ascend910`；不添加 `sp-block` 与 `huawei.com/schedule_policy` 注解。

##### 部署

以下命令以 root 用户在 Kubernetes 管理节点执行，执行目录为 Motor 源码根目录下的 `examples/deployer/`。该节点需安装 `python3`（不低于 3.11），并在源码根目录执行 `pip install -r examples/deployer/requirements.txt` 安装依赖；`kubectl` 使用集群管理员或部署账号凭据均可。部署账号需具备 RBG、HPA 与运行时资源的权限，可对照仓库的 [ClusterRole](../../../cloud_native_deploy/k8s/clusterrole.yaml) 与 [Helm RBAC 模板](../../../cloud_native_deploy/helm/templates/rbac.yaml.tpl) 检查（该 ClusterRole 供部署端/Job 使用，与部署时为运行时组件生成的 `mindie-controller-role-<namespace>-<rbg_name>` 不是同一套权限），预检会以当前身份执行 `kubectl auth can-i`。

1. 确认业务 namespace 与节点标签满足要求。namespace 与配置中的 `job_id` 一致（示例为 `mindie`）：`--dry-run` 预览前需先创建 namespace，正式部署会在 namespace 不存在时自动创建；每个业务 namespace 只能部署一套 RBG。

    ```bash
    kubectl create namespace mindie    # 已存在时忽略报错；--dry-run 前必须已创建
    kubectl get nodes -l accelerator=huawei-Ascend910 -L accelerator-type
    ```

    节点缺少与 `hardware_type` 匹配的标签时，预览与部署都会在提交资源前报错退出，标签设置方法见[环境准备](../../../../docs/zh/user_guide/environment_preparation.md#设置节点标签)。

2. 进入 `examples/deployer/` 并设置 `CONFIG_DIR`，先预览资源（不写入集群）：

    ```bash
    cd examples/deployer
    CONFIG_DIR=/path/to/rbg-config
    python3 deploy.py --config_dir "$CONFIG_DIR" --dry-run
    ```

    预期日志如下（省略了集群查询等中间输出）：

    ```text
    2026-01-01 10:00:00,000 - INFO - dry-run: skip set_env_to_shell
    2026-01-01 10:00:05,000 - INFO - RBG resources previewed at output_yamls/mindie/vllm; no cluster writes performed
    2026-01-01 10:00:05,000 - INFO - all deploy end (dry-run: kubectl apply skipped).
    ```

    成功判据：出现 `RBG resources previewed at output_yamls/<namespace>/<rbg_name>; no cluster writes performed`。预览会检查业务 namespace、RBG CRD 与 `v1alpha2` 版本、部署账号权限等，任一失败都会报错退出，此时尚未写入任何资源。

3. 执行部署：

    ```bash
    python3 deploy.py --config_dir "$CONFIG_DIR"
    ```

    首次部署的预期日志如下（省略了部分 `Created` 行和最后的 `all deploy end.`）：

    ```text
    2026-01-01 10:00:05,000 - INFO - Created ServiceAccount/mindie-motor-controller in mindie
    2026-01-01 10:00:05,100 - INFO - Created ClusterRole/mindie-controller-role-mindie-vllm in cluster
    2026-01-01 10:00:05,200 - INFO - Created ClusterRoleBinding/mindie-controller-binding-mindie-vllm in cluster
    2026-01-01 10:00:05,300 - INFO - Created ConfigMap/motor-config in mindie
    2026-01-01 10:00:06,000 - INFO - Created Service/mindie-motor-service-vllm-0-controller in mindie
    2026-01-01 10:00:06,500 - INFO - Created CoordinatedPolicy/vllm in mindie
    2026-01-01 10:00:07,000 - INFO - Created RoleBasedGroup/vllm in mindie
    2026-01-01 10:00:07,501 - INFO - RBG/vllm resources submitted; workload readiness and business inference are not verified
    2026-01-01 10:00:07,502 - INFO - Deploy complete.
    ```

    成功判据：出现 `RBG/<rbg_name> resources submitted; workload readiness and business inference are not verified` 和 `Deploy complete.`。再次部署时已存在的资源不会被重复创建，因此不会重复打印 `Created` 行。资源提交本身通常在 1 分钟内完成；启用了 HPA 时还会等待 Adapter 绑定（每个角色最长约 240 秒：等待 RoleInstanceSet 就绪 120 秒，加等待 Adapter 绑定 120 秒）。

> [!IMPORTANT] 重要
> 部署、预览、`--update_config` 和 `--update_instance_num` 默认执行安全预检。生产环境须配置推理 TLS 与管理面 API Key，具体字段见 [Deployer 安全预检](../../README.md#安全预检)，并移除 Helm values / Job 参数中的 `--skip-check`；该参数仅限隔离的本地或测试环境验证，生产环境不得使用。安全预检未通过时，命令输出以 `Deployment pre-check requires attention.` 开头的提示并以退出码 1 结束，不会提交任何资源。

<!-- -->

> [!IMPORTANT] 重要
> `Deploy complete.` 只表示资源已提交，不代表所有工作负载就绪或业务推理验证完成，请继续执行[部署后验收](#部署后验收)。

默认情况下，命令在 `Deploy complete.` 之后继续显示 Pod 启动进度：先以 `Waiting for pod running: [n/N]` 等待全部引擎 Pod 进入 Running，再根据引擎日志显示各 Pod 的启动进度，其中 `err:N` 表示日志中含 `ERROR` 的行数，不一定代表启动失败。该显示只读取日志，不影响已提交的资源；不需要时可在命令末尾加 `--nostep` 关闭。Pod 长时间处于 `Pending` 时，可按 Ctrl+C 退出显示，已提交的资源不受影响，再按[部署失败排查](#部署失败排查)处理。

通过 Helm 或 Kubernetes Job 部署时，入口与清理方式见[通过 Helm 或 Kubernetes Job 部署](#通过-helm-或-kubernetes-job-部署)。

按 A2 参考配置（`gang_scheduling: false`）部署时，不创建组级 PodGroup，`scheduling_queue` 不生效；改用每实例单 Pod 的配置时默认启用组调度。部署完成后按[部署后验收](#部署后验收)逐项验收。

##### 部署后验收

部署命令打印 `RBG/<rbg_name> resources submitted; workload readiness and business inference are not verified` 和 `Deploy complete.`，只表示资源已提交。请以 root 用户登录 Kubernetes 管理节点，按以下顺序逐项验收；全部通过后才算部署成功。示例 namespace 为 `mindie`、RBG 名为 `vllm`、`logical_service_name` 为 `vllm`，请按实际配置替换。除特别说明外，命令使用部署账号的凭据即可执行。

先设置变量：

```bash
NAMESPACE=mindie
RBG_NAME=vllm
```

1. 确认 RBG 及配套资源已创建。

    ```bash
    kubectl get rolebasedgroups.workloads.x-k8s.io -n "$NAMESPACE"
    kubectl get coordinatedpolicies.workloads.x-k8s.io -n "$NAMESPACE"
    kubectl get svc -n "$NAMESPACE"
    kubectl get configmap motor-config -n "$NAMESPACE"
    ```

    通过标准：RBG `vllm` 与同名 CoordinatedPolicy 均在列表中；Service 列表包含 Coordinator 推理 Service `mindie-motor-coordinator-infer-vllm-0-coordinator` 等业务 Service；`motor-config` 存在。配置了 `motor_deploy_config.coordinator_service_name` 时，推理 Service 的名称以该字段值开头。配置了 HPA 时，`kubectl get hpa -n "$NAMESPACE"` 中还应出现 `vllm-prefill-hpa`、`vllm-decode-hpa`。

2. 核对 RBG 中 P/D 的 `replicas`、每实例 Pod 数，以及 Pod 上 NPU 的 `requests`/`limits` 与所选参考配置一致。

    ```bash
    kubectl get rolebasedgroups.workloads.x-k8s.io "$RBG_NAME" -n "$NAMESPACE" \
      -o jsonpath='prefill: replicas={.spec.roles[?(@.name=="prefill")].replicas} size={.spec.roles[?(@.name=="prefill")].customComponentsPattern.components[0].size}{"\n"}'
    kubectl get rolebasedgroups.workloads.x-k8s.io "$RBG_NAME" -n "$NAMESPACE" \
      -o jsonpath='decode: replicas={.spec.roles[?(@.name=="decode")].replicas} size={.spec.roles[?(@.name=="decode")].customComponentsPattern.components[0].size}{"\n"}'
    PREFILL_POD=$(kubectl get pods -n "$NAMESPACE" \
      -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME,rbg.workloads.x-k8s.io/role-name=prefill" \
      -o jsonpath='{.items[0].metadata.name}')
    kubectl get pod "$PREFILL_POD" -n "$NAMESPACE" \
      -o jsonpath='limits={.spec.containers[0].resources.limits}{"\n"}requests={.spec.containers[0].resources.requests.huawei\.com/Ascend910}{"\n"}'
    ```

    通过标准：`replicas` 等于参考配置的实例数，`size` 等于参考配置的每实例 Pod 数，该角色的 Pod 数等于两者之积；NPU 的 `limits` 与 `requests` 都等于参考配置的每 Pod NPU 数。A2 参考配置的回显为 `replicas=1 size=2`、`limits=map[huawei.com/Ascend910:8]`、`requests=8`；改用每实例单 Pod 的配置（做法二，见[多 Pod 实例的组调度限制](#多-pod-实例的组调度限制)）时，`size` 为 1、`limits` 与 `requests` 为 `huawei.com/Ascend910:16`。引擎角色使用 `leaderWorkerPattern` 时，每实例 Pod 数位于 `.leaderWorkerPattern.size`。

3. 确认 P/D 的 `schedulerName`、硬件 selector 和自定义超节点 selector 已实际出现在 Pod 上。

    ```bash
    kubectl get pod "$PREFILL_POD" -n "$NAMESPACE" \
      -o jsonpath='schedulerName={.spec.schedulerName}{"\n"}nodeSelector={.spec.nodeSelector}{"\n"}annotations={.metadata.annotations}{"\n"}'
    ```

    通过标准：`schedulerName` 为 `volcano`；`nodeSelector` 包含 `accelerator=huawei-Ascend910` 及与集群节点一致的 `accelerator-type`，以及 `prefill_node_selector` / `decode_node_selector` 中配置的自定义标签；`annotations` 不包含 `sp-block` 与 `huawei.com/schedule_policy`（A2 参考配置不添加这些注解）。Decode 角色按同样方式核对。

4. A2 参考配置（做法一）关闭了组调度，不创建组级 PodGroup，跳过本步；改用每实例单 Pod 并启用组调度的配置（做法二）时，按以下方式检查 PodGroup。

    ```bash
    kubectl get podgroups.scheduling.volcano.sh -n "$NAMESPACE" \
      -o custom-columns='NAME:.metadata.name,MIN_MEMBER:.spec.minMember,QUEUE:.spec.queue'
    kubectl get pods -n "$NAMESPACE" -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME" \
      -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.annotations.scheduling\.k8s\.io/group-name}{"\n"}{end}'
    ```

    通过标准：`podgroups.scheduling.volcano.sh` 列表非空；上一个标签选择器列出的所有 Pod 的注解 `scheduling.k8s.io/group-name` 取值相同，且等于列表中某个 PodGroup 的 `NAME`；该 PodGroup 的 `MIN_MEMBER` 等于 RBG 中全部角色 `replicas` 之和（RBG v0.8.0 的组级 `minMember` 只按实例数计算，不乘每实例 Pod 数；多 Pod 实例的注意事项见[多 Pod 实例的组调度限制](#多-pod-实例的组调度限制)）；配置了 `scheduling_queue` 时 `QUEUE` 等于该值。查询 PodGroup 需要部署账号之外的只读权限时，请使用具备集群级只读权限的账号。

    > [!WARNING] 注意
    > 若依赖 Ascend 硬件策略，还需确认组级 NPU 识别、实际读取的硬件注解及调度器选中的处理器；不能只检查 P/D 模板注解，P/D 的注解一致或 Motor 校验通过都不足以证明硬件策略已在组级生效。排查方向：查看 `volcano-system` 命名空间中 `volcano-scheduler` 组件的日志，核对该 PodGroup 的识别结果与选中的处理器，并参见[`sp-block` 与超节点调度](#sp-block-与超节点调度)。

5. 配置了目标超节点约束时，确认 P/D Pod 的 `spec.nodeName` 对应节点都属于该超节点。

    ```bash
    kubectl get pods -n "$NAMESPACE" -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME" \
      -o custom-columns='NAME:.metadata.name,ROLE:.metadata.labels.rbg\.workloads\.x-k8s\.io/role-name,NODE:.spec.nodeName'
    kubectl get node "<节点名>" --show-labels
    ```

    通过标准：`ROLE` 为 `prefill`、`decode` 的各行，其 `NODE` 所指的节点都带有 `prefill_node_selector` / `decode_node_selector` 中配置的同一个超节点标签（例如 `example.com/supernode=sp-01`）。不能只检查 PodGroup 名称。

6. 确认 NodeManager 完成注册、引擎成功启动、KV 通道正常。

    ```bash
    kubectl get pods -n "$NAMESPACE" -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME" -o wide
    curl -s "http://<node_ip>:31017/instances" -H "X-Motor-Management-Key: <key>"
    ```

    通过标准：全部 Pod 的状态为 `Running` 且全部容器就绪；`/instances` 返回的 `count` 等于 P/D 实例数之和，且各实例的 `status` 为 `active`、`pool` 为 `available`、`healthy` 为 `true`。引擎 Pod 没有声明就绪探针，因此 Pod 处于 Running 不能替代这一项。实例查询通过 Coordinator 观测 Service（`mindie-motor-coordinator-obs-vllm-0-coordinator`）访问，示例使用默认 NodePort `31017`（由 `motor_deploy_config.coordinator_obs_node_port` 修改），请以 `kubectl get svc -n mindie` 显示的端口为准；未启用管理面 API Key 时无需携带 `X-Motor-Management-Key` 请求头。Pod 就绪与引擎加载的耗时与镜像拉取、模型大小有关。启用了 `motor_deploy_config.tls_config.mgmt_tls_config.enable_tls` 时，请把 `http://` 改为 `https://` 并以 `--cacert` 指定 CA 证书。

    Pod 出现异常时，按下面的方式处理：

    - 需要重建单个 Pod：执行 `kubectl delete pod <Pod名> -n mindie`，RBG 控制器会补建该 Pod。
    - 需要重建整个多 Pod 实例：对对应的 RoleInstance 操作，而不是只删除其中一个 Pod。实例名的组成见[模板中的角色](#模板中的角色)。
    - Pod 因容器异常重启时，`restart_policy_by_role` 为 `RecreateRoleInstanceOnPodRestart` 的角色会由 RBG 控制器重建整个 RoleInstance，不需要人工介入。

    > [!WARNING] 注意
    > `ras_monitor` 判定故障后的重拉仍执行旧 `delete.sh`，不使用 RBG 的清理流程，也不保留数据 PVC。RBG 部署不建议以 `ras_monitor` 作为恢复入口；需要整组重新部署时，按[配置更新与清理](#配置更新与清理)删除后再部署。

7. 发送实际推理请求。以下命令适用于未启用推理 TLS 的环境；启用 TLS 时请使用本步骤末尾说明的 HTTPS 方式。

    ```bash
    curl -X POST "http://<node_ip>:31015/v1/chat/completions" \
      -H "Content-Type: application/json" \
      -d '{
        "model": "<served_model_name>",
        "messages": [{"role": "user", "content": "who are you?"}],
        "max_tokens": 36,
        "stream": true
      }'
    ```

    通过标准：返回流式 JSON，表示推理正常。推理入口为 Coordinator 推理 Service `mindie-motor-coordinator-infer-vllm-0-coordinator`，Service 端口为 `1025`，示例使用默认 NodePort `31015`（由 `motor_deploy_config.coordinator_infer_node_port` 修改，填 `"-"` 时不分配 NodePort；设置任一 `*_node_port` 字段时，`coordinator_infer_node_port`、`coordinator_obs_node_port`、`controller_observability_node_port` 必须同时设置），请以 `kubectl get svc -n mindie` 显示的端口为准。`model` 填写 `user_config.json` 中配置的 `served_model_name`。返回 `{"detail":"Service is not available"}` 或 `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` 表示服务尚未就绪，多为 P/D 或 Coordinator 未完全就绪，等待后重试并查看各 Pod 日志。启用推理 TLS 时，请按[通过 HTTPS 验证推理服务](../../../../docs/zh/user_guide/deployment/k8s/README.md#verify-inference-tls)改用 HTTPS 地址并添加 `curl --cacert`。

> [!NOTE] 说明
> 限定目标超节点时，扩容仍需有足够资源；selector 范围内资源不足时，新 Pod 会等待调度，不会自动放宽到其他超节点。扩容前请确认超节点内的可用资源，操作见[扩缩容](#扩缩容)。

##### 多 Pod 实例的组调度限制

RBG v0.8.0 的 `api/workloads/v1alpha2/helper.go:GetGroupSize()` 在计算组级 `minMember` 时，对 `customComponentsPattern` 角色只累加角色 `replicas`，不乘组件的 `size`；启用组调度时，组级 PodGroup 的 `minMember` 取该值。这是 RBG v0.8.0 的限制，对三类硬件的影响如下：

- A2 参考配置的 P/D 各 1 实例、每实例 2 Pod，实际合计 4 个引擎 Pod，却只按 2 个计入 `minMember`（此外还应加上实际启用的 Controller、Coordinator、KV 等角色的副本）。A2 参考配置中的资源数值本身正确，但当前组级 Gang 阈值不覆盖全部 Pod。
- A3、A5 当前 P/D 均为单 Pod，此项不会造成引擎 Pod 少计，但仍需满足[调度规格限制](#调度规格限制)中的硬件调度接入条件。

使用多 Pod 实例（当前即 A2 参考配置）时，从以下两种做法中选择一种。

**做法一：显式关闭组调度（保留参考配置的资源数值）。** 在 `motor_deploy_config.rbg_config` 中添加 `"gang_scheduling": false`，按下例合并到 `user_config.json`：

```json
{
  "motor_deploy_config": {
    "deploy_mode": "rbg",
    "job_id": "mindie",
    "rbg_config": {
      "gang_scheduling": false
    }
  }
}
```

关闭组调度后的影响：

- 不再创建组级 PodGroup；`scheduling_queue` 只用于设置组级 PodGroup 的队列，因此不再生效。
- 各 Pod 由 Volcano 独立调度，不再要求全部 Pod 同时获得资源；每个实例仍在其全部 Pod 就绪后启动。
- 仅在启用组调度时生效的校验不再执行，例如协调策略的 `scaling.maxSkew` 必须为 `"100%"` 的要求（其默认值不变）；`scheduler_name` 等其余字段保持默认（`volcano`）即可。仅在集群完全不使用 Volcano 调度时才改为 `default-scheduler`，因为 MindCluster 不支持 Volcano 调度器和其他调度器管理相同的节点资源。
- [部署后验收](#部署后验收)中关于 PodGroup 的检查项不再适用。
- 之后若要重新启用组调度，需要先清理再重新部署，见[配置更新与清理](#配置更新与清理)。

**做法二：改用每实例单 Pod 的配置。** 将 `single_p_instance_pod_num` / `single_d_instance_pod_num` 设为 `1`，并把 `p_pod_npu_num` / `d_pod_npu_num` 设为每实例的 NPU 总数，使组级计数与实际 Pod 数一致。采用前需确认两点：单个 Pod 的 NPU 能由同一 Kubernetes Node 提供；每实例 `Pod 数 × 每 Pod NPU 数` 仍与引擎的 `DP × TP × PP` 相等。仓库现有的 DeepSeek-V4.1-Flash A2 参考配置为每实例 2 Pod，改为单 Pod 后属于新的资源规格，本文没有提供对应的参考配置数值。

> [!WARNING] 注意
> 不能为绕过该限制缩减参考配置资源，也不能仅为绕过校验随意修改 Pod/NPU 数。

#### A3 场景（Atlas 800I A3超节点服务器）

A3 的公共配置见[公共配置](#公共配置)；部署与验收步骤与 A2 相同，以下只列出 A3 的配置差异，相同步骤见 [A2 部署](#部署)和 [A2 部署后验收](#部署后验收)。

##### A3 配置

- 参考配置目录使用 `model_configs/vllm/models/deepseek_v4.1_flash/A3/`，其余公共配置步骤见[公共配置](#公共配置)。
- 对照[三类硬件参考配置差异](#三类硬件参考配置差异)中的 A3 列核对数值与引擎、通信参数：`hardware_type` 为 `800I_A3`，P/D 各 1 个实例、每实例 1 个 Pod、每 Pod 16 NPU，P/D 并行配置为 4×4×1、8×2×1，KV 为 memcache standalone；与 A2 相比，`max-num-batched-tokens` 为 8192 / 512、`HCCL_BUFFSIZE` 为 1024 / 4096、`HCCL_EXEC_TIMEOUT` 未显式设置（“未显式设置”表示原 `env.json` 中没有该项，不应自行补成其他硬件的取值）。
- 部署 DeepSeek-V4.1-Flash 前，按下方的 [MultiConnector 检查](#atlas-800i-a3超节点服务器-deepseek-v41-flash-的-multiconnector-检查)确认 Prefill 的 `connectors` 层级正确。
- 以下字段由生成器自动写入，不需要手工填写：节点选择器 `accelerator=huawei-Ascend910` 与 `accelerator-type`（A3 一般为 `module-a3-16`）；NPU 资源名为 `huawei.com/Ascend910`；`sp-block=每实例 Pod 数 × 每 Pod NPU 数`，本参考配置 P/D 均为 `16`。
- 其他参考配置的 P/D 若每实例 Pod 数或 NPU 数不同，生成的 `sp-block` 可能不一致（例如 DeepSeek-V3.1 A3 的 P/D 每实例 Pod 数为 1 / 2 时得到 `16` / `32`），默认组调度会拒绝并报 `One RBG PodGroup cannot preserve different per-instance hardware scheduling policies`，见[调度规格限制](#调度规格限制)。

##### A3 部署

- 部署步骤同 [A2 部署](#部署)：第 1 步的节点标签检查命令相同，A3 节点的 `accelerator-type` 一般为 `module-a3-16`。
- A3 参考配置默认启用组调度，会创建组级 PodGroup。

##### A3 验证

- 验收步骤同 [A2 部署后验收](#部署后验收)，A3 的差异如下：
  - 第 2 步的回显为 `replicas=1 size=1`、`limits=map[huawei.com/Ascend910:16]`、`requests=16`；
  - 第 3 步的 `annotations` 应包含 `sp-block=16`；
  - 第 4 步需检查组级 PodGroup。

##### Atlas 800I A3超节点服务器 DeepSeek-V4.1-Flash 的 MultiConnector 检查

部署 A3 的 DeepSeek-V4.1-Flash 前，先确认 Prefill 配置中 `connectors` 的层级正确。Motor 的 [`_classify_vllm_multi_connector()`](../../../../motor/common/resources/dispatch.py) 只读取 `engine_config.kv_transfer_config.kv_connector_extra_config.connectors`；旧版 A3 参考配置在 `engine_config.kv_transfer_config` 内又嵌套了一层 `kv_transfer_config`，并把 `connectors` 放在内层，这会使 dispatch profile 被判定为 `UNKNOWN`。主仓当前的 DeepSeek-V4.1-Flash A3 参考配置已修复，`connectors` 位于 `kv_connector_extra_config` 下；A5 参考配置的层级同样正确。

> [!NOTE] 说明
> 该层级问题来自 `model_configs` 参考配置自身，不是 RBG 引入的。deployer 的 KV 校验不会发现该层级错误，不能把“部署 Job 成功”当作 KV 协议正确。因此，从旧版本复制而来的配置目录仍需完成以下检查；检查通过则无需修改。

1. 在配置节点上执行以下命令，检查 `CONFIG_DIR`（沿用 [公共配置](#公共配置)中的取值）中 Prefill 和 Decode 的 `kv_transfer_config`：

   ```bash
   python3 - "$CONFIG_DIR/user_config.json" <<'EOF'
   import json, sys
   config = json.load(open(sys.argv[1], encoding="utf-8"))
   for role in ("prefill", "decode"):
       kv = config.get(f"motor_engine_{role}_config", {}).get("engine_config", {}).get("kv_transfer_config")
       if not isinstance(kv, dict):
           print(f"{role}: kv_transfer_config missing")
           continue
       inner = kv.get("kv_connector_extra_config", {}).get("connectors", [])
       nested = "kv_transfer_config" in kv
       print(f"{role}: nested kv_transfer_config={nested}, connectors under kv_connector_extra_config={len(inner)}")
   EOF
   ```

   命令在数秒内完成。层级正确时，预期回显如下：

   ```text
   prefill: nested kv_transfer_config=False, connectors under kv_connector_extra_config=2
   decode: nested kv_transfer_config=False, connectors under kv_connector_extra_config=2
   ```

2. 查看输出。两行均显示 `nested kv_transfer_config=False` 且 `connectors under kv_connector_extra_config=2` 时，说明层级正确，无需修改，本小节其余步骤可跳过。
3. 仅当 Prefill 行显示 `nested kv_transfer_config=True`（此时 `connectors under kv_connector_extra_config=0`）时，说明配置目录中仍是旧参考配置：用下面的完整对象替换 Prefill 的 `engine_config.kv_transfer_config`，不要仅做递归合并而留下旧的内层 `kv_transfer_config`。替换对象保留了两个 connector 的角色、端口和 memcache 参数：

   ```json
   {
     "kv_transfer_config": {
       "kv_connector": "MultiConnector",
       "kv_role": "kv_producer",
       "kv_port": "30000",
       "engine_id": "0",
       "kv_connector_extra_config": {
         "connectors": [
           {
             "kv_connector": "MooncakeHybridConnector",
             "kv_role": "kv_producer",
             "kv_port": "30000",
             "kv_connector_extra_config": {}
           },
           {
             "kv_connector": "AscendStoreConnector",
             "kv_role": "kv_producer",
             "kv_connector_extra_config": {
               "backend": "memcache",
               "lookup_rpc_port": "0",
               "use_layerwise": false
             }
           }
         ]
       }
     }
   }
   ```

4. 重新执行第 1 步的命令，确认 Prefill 行与 Decode 行一致，即 Prefill 的 `connectors` 路径与 Decode 相同。
5. 确认 Decode 保持 `kv_consumer` 和原 `30100` 端口，不能将 Prefill 对象整体复制给 Decode。

> [!NOTE] 说明
> 若某一行显示 `kv_transfer_config missing`，说明对应角色没有 `kv_transfer_config`，应确认复制的是完整的 DeepSeek-V4.1-Flash A3 参考配置。若 Decode 行也显示存在内层 `kv_transfer_config`，按相同层级调整 Decode，并保持 `kv_consumer` 和 `30100` 端口不变。以上修改只在用户复制的配置目录内进行，不需要修改仓库中的 `model_configs` 文件。

#### A5 场景（Ascend 950PR&950DT系列产品）

A5 的公共配置见[公共配置](#公共配置)；部署与验收步骤与 A2 相同，以下只列出 A5 的配置差异，相同步骤见 [A2 部署](#部署)和 [A2 部署后验收](#部署后验收)。

##### A5 配置

- 参考配置目录使用 `model_configs/vllm/models/deepseek_v4.1_flash/A5/`，其余公共配置步骤见[公共配置](#公共配置)。
- 对照[三类硬件参考配置差异](#三类硬件参考配置差异)中的 A5 列核对数值与引擎、环境参数，并按下方的 [A5 部署参数](#ascend-950pr950dt系列产品-deepseek-v41-flash-部署参数)核对细节：`hardware_type` 为 `Ascend950`，P/D 各 1 个实例、每实例 1 个 Pod、每 Pod 8 NPU，P/D 并行配置均为 8×1×1，KV 为 memcache inprocess；使用 A5 整套 `env.json`，不要混用 A2、A3 的值。
- 保留 `motor_deploy_config.auto_gen_hccl_root_info: true`，生成器据此为 A5 Pod 自动生成 HCCL 根信息卷。
- 以下字段由生成器自动写入，不需要手工填写：节点选择器 `accelerator=huawei-npu`（移除 `accelerator-type`）；NPU 资源名为 `huawei.com/npu`；`sp-block=8`；`huawei.com/schedule_policy: chip8-node8`。
- 需要 PD 异构芯片选择时，分别核对 `motor_engine_prefill_config.npu_chip_name` 与 `motor_engine_decode_config.npu_chip_name`；其值会写入 `huawei.com/npu.chip.name` 节点选择标签（见 [`apply_pd_heterogeneous_node_selector`](../generator/engine.py)）。

##### A5 部署

- 部署步骤同 [A2 部署](#部署)；第 1 步的节点标签检查改为：

    ```bash
    kubectl get nodes -l accelerator=huawei-npu
    ```

- A5 参考配置默认启用组调度，会创建组级 PodGroup。

##### A5 验证

- 验收步骤同 [A2 部署后验收](#部署后验收)，A5 的差异如下：
  - 第 2 步的 NPU 资源名为 `huawei.com/npu`，需将命令中的 `huawei\.com/Ascend910` 替换为 `huawei\.com/npu`；回显为 `replicas=1 size=1`、`limits=map[huawei.com/npu:8]`、`requests=8`；
  - 第 3 步的 `nodeSelector` 应为 `accelerator=huawei-npu`，`annotations` 应包含 `sp-block=8` 与 `huawei.com/schedule_policy=chip8-node8`；
  - 第 4 步需检查组级 PodGroup。

##### Ascend 950PR&950DT系列产品 DeepSeek-V4.1-Flash 部署参数

A5 的完整配置位于 `model_configs/vllm/models/deepseek_v4.1_flash/A5/`，部署 RBG 时的关键参数如下；未列出的引擎与环境参数以原文件为准，不要只替换部署资源字段：

| 字段 | A5 取值 |
|------|---------|
| `motor_deploy_config.hardware_type` | `Ascend950` |
| `motor_deploy_config.auto_gen_hccl_root_info` | `true`（保留参考配置值；生成器据此为 A5 Pod 自动生成 HCCL 根信息卷） |
| `p_instances_num` / `d_instances_num`、`single_p_instance_pod_num` / `single_d_instance_pod_num` | 均为 `1` / `1` |
| `p_pod_npu_num` / `d_pod_npu_num` | `8` / `8` |
| P/D `data_parallel_size` / `tensor_parallel_size` / `pipeline_parallel_size` | 均为 `8` / `1` / `1` |
| RBG 渲染的 P/D `sp-block` | `8` / `8`（生成值，不代表超节点调度已启用） |
| 默认 `huawei.com/schedule_policy` | `chip8-node8`（非超节点策略） |
| P/D `quantization`、`max-num-batched-tokens`、`max-num-seqs` | `deepseek_v4_fp8`；`5120` / `1024`；`16` / `64` |
| KV 与端口 | `memcache` + `inprocess`；MooncakeHybridConnector 的 `kv_port` 为 `26010` / `27010` |
| P/D `HCCL_OP_EXPANSION_MODE`、`HCCL_BUFFSIZE`、`HCCL_CONNECT_TIMEOUT`、`HCCL_EXEC_TIMEOUT` | `CCU_SCHED`；`1024` / `1600`；`1200` / `1200`；`2040` / `2040` |
| 公共 `MOTOR_ENABLE_IPC_HOST` | `1`（生成引擎 Pod 的 `hostIPC: true`） |

> [!IMPORTANT] 重要
> P/D 的 `engine_config`、`kv_transfer_config` 与整套 `env.json` 均需从 A5 参考配置整体保留：例如 `served_model_name` 为 `dsv41`、`max-model-len` 为 `1048576`、`gpu_memory_utilization` 为 `0.9` / `0.92`、`kv_connector` 为 `MultiConnector`、`kv_role` 为 `kv_producer` / `kv_consumer`，两个 `kv_connector_extra_config` 位于 `kv_transfer_config` 下；`AscendStoreConnector` 的 `lookup_rpc_port` 保持字符串 `"0"`、`use_layerwise` 保持 `false`，并确认运行镜像中存在默认客户端配置 `/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf`。环境变量方面保持 `OMP_PROC_BIND` 为字符串 `"false"`、`OMP_NUM_THREADS` 为 `10`、`VLLM_USE_V2_MODEL_RUNNER` 为 `1`、`ASCEND_LOCAL_COMM_RES` 为 `"{\"version\":\"1.3\"}"`，不要套用 A2/A3 的值。

<!-- -->

> [!WARNING] 注意
> `enforce-eager` 和 `speculative-config.enforce_eager` 位于不同层级，不要互相替换。A5 Decode 的重计算开关在 `additional-config.scheduler_config` 内，不能照抄 A3 的扁平写法。

在原参考配置基础上合并以下片段，不能用它替换整个文件（示例 namespace 为 `mindie`）：

```json
{
  "motor_deploy_config": {
    "deploy_mode": "rbg",
    "hardware_type": "Ascend950",
    "job_id": "mindie",
    "p_instances_num": 1,
    "d_instances_num": 1,
    "single_p_instance_pod_num": 1,
    "single_d_instance_pod_num": 1,
    "p_pod_npu_num": 8,
    "d_pod_npu_num": 8,
    "image_name": "<实际镜像>",
    "weight_mount_path": "/mnt/weight",
    "rbg_config": {
      "name": "vllm",
      "logical_service_name": "vllm",
      "gang_scheduling": true,
      "scheduler_name": "volcano"
    },
    "prefill_node_selector": {},
    "decode_node_selector": {}
  },
  "motor_engine_prefill_config": {
    "engine_config": {
      "model": "/mnt/weight/DeepSeek-V4.1-Flash"
    }
  },
  "motor_engine_decode_config": {
    "engine_config": {
      "model": "/mnt/weight/DeepSeek-V4.1-Flash"
    }
  }
}
```

> [!WARNING] 注意
> 原 A5 `user_config.json` 仍含 `image_name`、`weight_mount_path` 和模型路径占位符，`job_id` 为参考配置值 `mindie-motor`，且没有 `deploy_mode` 与 `rbg_config`，不能原样提交。片段应按字段合并：两个 `engine_config` 仅修改 `model`，不能覆盖原对象并丢失并行度、量化、MultiConnector 及其他引擎参数；`kv_cache_store_config` 和完整 `env.json` 也必须保留。

<!-- -->

> [!IMPORTANT] 重要
> 必须使用 A5 整套 `env.json`，不要套用 A3 的 `HCCL_OP_EXPANSION_MODE` 等环境变量。

合并时还需要注意以下三点：

- `weight_mount_path` 示例为宿主机 `/mnt/weight`，`set_weight_mount()` 将其挂载到容器内同一路径；示例权重目录为 `/mnt/weight/DeepSeek-V4.1-Flash`，必须按实际目录同时修改 P/D 的 `model`。权重需在所有候选引擎节点及需要挂载权重的 Coordinator 节点可访问。
- 两个 selector 示例为空，不要求集群预先具有自定义标签。若需 P/D 位于同一指定超节点，在两个对象中填写相同的真实成员标签，例如 `example.com/supernode=sp-01`；该标签需自行准确维护，不是 Motor 自动生成的标签，也不代替硬件拓扑和调度接入。
- 本例 `rbg_config` 省略重启策略和协调策略，使用默认值。需要显式配置全部字段时，合并[完整 rbg_config 示例](#完整-rbg_config-示例)中的对象，并按是否启用 DP 降级调整重启策略。

> [!IMPORTANT] 重要
> 上述资源和环境参数取自 A5 参考配置。默认的 `chip8-node8` 未启用超节点策略，RBG 调度接入仍需按[`sp-block` 与超节点调度](#sp-block-与超节点调度)核实；配置合并完成不等于调度和推理验收通过，部署后仍需按[部署后验收](#部署后验收)检查。

### 通过 Helm 或 Kubernetes Job 部署

Helm 与 Kubernetes Job 两种方式在容器内执行同一个 `deploy.py`，RBG 的配置字段和集群要求与[按硬件场景配置、部署与验证](#按硬件场景配置部署与验证)相同。使用 `examples/cloud_native_deploy/helm/values-rbg.yaml` 或 `k8s/configmap-user-config-rbg.yaml` 作为起点时，先修改以下内容再部署：

1. 把 `image_name` 从空字符串改为实际的 Motor 运行镜像，并填写模型路径。示例中的空镜像不能用于部署。
2. 核对 `prefill_node_selector` 与 `decode_node_selector`。示例分别填写了 `node-role.kubernetes.io/prefill: "true"` 和 `node-role.kubernetes.io/decode: "true"`，这两个标签会原样写入引擎 Pod 的 `nodeSelector`；集群节点没有这些标签时，先改成实际的节点标签，或改为空对象 `{}`，否则 Prefill 与 Decode Pod 会一直处于 Pending。
3. 按[按硬件场景配置、部署与验证](#按硬件场景配置部署与验证)核对硬件类型、实例数、每实例 Pod 数与每 Pod NPU 数。示例使用的是 `hardware_type: "800I_A3"`、每 Pod 16 NPU。

清理时注意入口的差异：

- Helm：使用 `--set operation=cleanup`，并且 `--values` 必须指向保留 `deploy_mode: rbg` 的 RBG values 文件。Chart 据此为 cleanup Job 自动设置 `MOTOR_DEPLOY_MODE=rbg`；使用不含 `deploy_mode: rbg` 的默认 values 时，会执行旧的非 RBG 清理流程。
- Kubernetes Job：`k8s/cleanup-job.yaml` 不会自动判断部署方式，应用前需把其中的 `MOTOR_DEPLOY_MODE` 设置为 `"rbg"`。

> [!WARNING] 注意
> 旧的非 RBG 清理流程不会删除 RoleBasedGroup 及其 Pod，却会删除 namespace 中的 `motor-config`、全部 Deployment 和 Service。此后再执行 RBG 清理会因找不到 `motor-config` 而不删除任何资源。通过 Helm 或 Job 清理 RBG 前，务必确认 `deploy_mode: rbg` 或 `MOTOR_DEPLOY_MODE: "rbg"` 已经设置。

## 扩缩容

本章说明手动扩缩容、HPA 自动扩缩容与已有 HPA 策略的热更新。命令以 root 用户在 Kubernetes 管理节点、`examples/deployer/` 目录执行，并沿用 [公共配置](#公共配置)中的 `CONFIG_DIR`。

### 手动扩缩容

手动扩缩容只允许修改已有的实例数字段，不改变每实例 Pod 数、镜像或其他配置。目标角色启用了 `scalingAdapter`、仍存在对应 Adapter 或 HPA 时，手动扩缩容会被拒绝。

1. 以 root 用户登录 Kubernetes 管理节点，进入 `examples/deployer/` 目录并设置 `CONFIG_DIR`（取值见 [公共配置](#公共配置)）。
2. 修改 `$CONFIG_DIR/user_config.json` 中已有的实例数字段（`p_instances_num`、`d_instances_num`、`e_instances_num`、`hybrid_instances_num`），其余字段保持与部署时一致。
3. 执行手动扩缩容命令。

    ```bash
    python3 deploy.py --config_dir "$CONFIG_DIR" --update_instance_num
    ```

    预期日志：

    ```text
    2026-01-01 10:00:05,000 - INFO - instance num update end.
    ```

4. 确认 RBG 中目标角色的 `replicas` 已变为新值（`RBG_NAME`、`NAMESPACE` 与[部署后验收](#部署后验收)中一致，示例为 `vllm`、`mindie`）：

    ```bash
    kubectl get rolebasedgroups.workloads.x-k8s.io "$RBG_NAME" -n "$NAMESPACE" \
      -o jsonpath='{.spec.roles[?(@.name=="prefill")].replicas}{"\n"}'
    ```

    预期回显为新的 Prefill 实例数（示例为 `2`）。扩容新增的 Pod 进入 Running 的时间与镜像拉取、模型大小有关。

手动扩缩容的规则：

- 只能修改已存在的实例数字段，不能新增或删除实例数字段，否则报 `motor_deploy_config.<字段> cannot be added or removed during manual scaling`。
- 只能修改实例数，其他任何字段的变更都会被拒绝（`manual RBG scaling only allows instance number changes; other changes: ...`）；镜像、环境变量等变更请通过正常部署入口重新提交，见[配置更新与清理](#配置更新与清理)。
- `decode` 的实例数可以缩到 0，其他引擎角色的实例数必须不小于 1。
- 目标角色必须已解除 HPA/Adapter 管理，否则分别报 `role '<role>' is managed by scalingAdapter and cannot be scaled manually`、`role '<role>' is managed by an HPA and cannot be scaled manually` 或 `role '<role>' still has a ScalingAdapter and cannot be scaled manually`。
- 尚未部署时报 `ConfigMap motor-config not found. Please deploy once before scaling.`。

### 启用、保留或关闭 HPA

启用 HPA 前，先完成 Coordinator 指标采集与 External Metrics Adaptor 对接，见 [K8s 指标采集示例](../../../features/observability/k8s/README.md)。RBG 部署下，Coordinator 指标的采集入口是观测 Service `mindie-motor-coordinator-obs-{logical_service_name}-0-coordinator`：端口 `1027`，路径 `/metrics`，默认 NodePort `31017`（由 `motor_deploy_config.coordinator_obs_node_port` 修改）。该 Service 的标签带有 `app: mindie-motor-coordinator`，仓库的 [ServiceMonitor 示例](../../../features/observability/k8s/servicemonitor.yaml) 按这个标签选择目标；Prometheus 同时采集多套部署时，可在 ServiceMonitor 的 `spec.selector.matchLabels` 中追加 `rbg.workloads.x-k8s.io/group-name: <rbg_name>`，只采集这一组 RBG。按角色分别配置 HPA 时，指标需要按角色视图采集，在抓取路径中使用 `?type=role&role=prefill` 和 `?type=role&role=decode`。External Metrics Adaptor 与 Prometheus Adapter 的部署和对接方法见[自动扩缩容指导](../../../../docs/zh/user_guide/features/scaling_deployment/auto_scaling.md)。

> [!NOTE] 说明
> Controller 与 Coordinator 的推理、管理 Service 不带 `app` 标签，这是为了避免 ServiceMonitor 通过多个 Service 重复抓取同一个 Pod。部署后可用 `kubectl get svc -n mindie --show-labels | grep coordinator-obs` 确认观测 Service 的标签。

1. 以 root 用户登录 Kubernetes 管理节点，进入 `examples/deployer/` 目录并设置 `CONFIG_DIR`（取值见 [公共配置](#公共配置)）。
2. 在已有 `user_config.json` 顶层（与 `motor_deploy_config` 同级）添加以下示例。

    ```json
    {
      "scaling_policy": {
        "prefill": {
          "min_replicas": 1,
          "max_replicas": 4,
          "metric": "motor_prefill_utilization",
          "target": 0.8
        },
        "decode": {
          "min_replicas": 1,
          "max_replicas": 4,
          "metric": "motor_decode_utilization",
          "target": 0.8
        }
      }
    }
    ```

3. 通过正常部署入口重新提交。

    ```bash
    python3 deploy.py --config_dir "$CONFIG_DIR"
    ```

    预期结果：日志中出现 `Created HorizontalPodAutoscaler/vllm-prefill-hpa in mindie` 和 `Created HorizontalPodAutoscaler/vllm-decode-hpa in mindie`，并以 `RBG/vllm resources submitted; workload readiness and business inference are not verified` 和 `Deploy complete.` 结束。部署命令会等待 RBG 控制器创建并绑定各角色的 Adapter（每个角色最长约 240 秒），超时报 `Adapter <namespace>/<rbg_name>-<role>: ...`，此时请确认 RBG 控制器运行正常（见[验证安装](#验证安装)）。

4. 确认 HPA 与 Adapter 已创建。

    ```bash
    kubectl get hpa -n mindie
    kubectl get rolebasedgroupscalingadapters.workloads.x-k8s.io -n mindie
    ```

    通过标准：HPA 列表中包含 `vllm-prefill-hpa` 和 `vllm-decode-hpa`，Adapter 列表中包含 `vllm-prefill` 和 `vllm-decode`；HPA 的 `TARGETS` 列在指标可用后显示实际利用率与目标值（例如 `.../80%`），指标尚未接入时显示 `<unknown>`。

`scaling_policy` 各字段说明如下：

| JSON 路径 | 说明 | 怎么改 |
|-----------|------|--------|
| `scaling_policy` | HPA 扩缩容配置；省略时通常保留线上 HPA | 启用或调整 HPA 时添加；显式写 `{}` 表示关闭所有受管 HPA |
| `scaling_policy.prefill` | Prefill 角色的 HPA 配置对象 | 不需要 Prefill HPA 时删除整个 `prefill` 对象 |
| `scaling_policy.prefill.min_replicas` | Prefill HPA 最小实例数 | 按业务最低副本填写，通常大于等于 1，且不能大于 `max_replicas` |
| `scaling_policy.prefill.max_replicas` | Prefill HPA 最大实例数 | 按容量上限填写，必须大于等于 `min_replicas` |
| `scaling_policy.prefill.metric` | Prefill 扩缩容使用的指标名 | 默认 `motor_prefill_utilization`；改成 Coordinator/External Metrics Adaptor 实际暴露的指标名 |
| `scaling_policy.prefill.target` | Prefill 目标利用率 | `0.8` 表示 80%；按实际水位调整 |
| `scaling_policy.decode` | Decode 角色的 HPA 配置对象 | 不需要 Decode HPA 时删除整个 `decode` 对象 |
| `scaling_policy.decode.min_replicas` | Decode HPA 最小实例数 | 按业务最低副本填写，通常大于等于 1，且不能大于 `max_replicas` |
| `scaling_policy.decode.max_replicas` | Decode HPA 最大实例数 | 按容量上限填写，必须大于等于 `min_replicas` |
| `scaling_policy.decode.metric` | Decode 扩缩容使用的指标名 | 默认 `motor_decode_utilization`；必须与实际暴露的指标名一致 |
| `scaling_policy.decode.target` | Decode 目标利用率 | `0.8` 表示 80%；按实际水位调整 |

`metric` 名称必须与 Coordinator 指标采集及 External Metrics Adaptor 暴露的名称一致。修改后通过正常部署入口重新提交；`--update_config` 不会更新 HPA。

目标角色需具有正数实例。部署流程启用角色的 ScalingAdapter，等待其绑定且 `scale` 子资源初始化后，创建 `{rbg_name}-{role}-hpa`。HPA 的 `scaleTargetRef` 指向 `RoleBasedGroupScalingAdapter/{rbg_name}-{role}`，调整完整实例数量，不改变每实例 Pod 数。External 指标 selector 包含 `kubernetes_namespace={job_id}` 和 `infer_huawei_com_inferservice_name={logical_service_name}-0`。

| 重新提交配置时的意图 | 顶层 `scaling_policy` | 行为 |
|--------------------|----------------------|------|
| 启用或调整 HPA | 指定角色的非空对象 | 生成并提交这些角色的 HPA，移除不再列出的受管 HPA |
| 保留线上 HPA | 省略字段 | 通常保留；角色停用为 0 副本时移除其 HPA |
| 关闭所有受管 HPA | 显式 `{}` | 删除受管 HPA，关闭并等待移除对应 Adapter |

上述操作使用正常部署入口，不能通过 `--update_config` 完成。关闭 HPA 并确认 Adapter 已移除后，才可用 `--update_instance_num` 手动扩缩容；正常部署重新提交时，未受 Adapter 管理的角色采用配置中的实例数。

### 热更新已有 P/D HPA

热更新已有 P/D HPA 使用 `--update_scaling_policy policy.json`。该命令不读取 `--config_dir`，而是从集群中的 `motor-config` 获取部署配置。

1. 以 root 用户登录 Kubernetes 管理节点，进入 `examples/deployer/` 目录。
2. 创建 `policy.json`。例如 namespace 为 `mindie` 时：

    ```json
    {
      "namespace": "mindie",
      "roles": {
        "prefill": {
          "spec": {
            "maxReplicas": 6
          }
        }
      }
    }
    ```

3. 执行热更新命令。

    ```bash
    python3 deploy.py --update_scaling_policy policy.json
    ```

    预期回显（标准输出，以 JSON 打印更新结果）：

    ```text
    {
      "updated": [
        "vllm-prefill-hpa"
      ],
      "namespace": "mindie",
      "changes": {
        "roles": {
          "prefill": {
            "spec": {
              "maxReplicas": 6
            }
          }
        }
      }
    }
    ```

    成功判据：`updated` 列出被更新的 HPA 名称。可用 `kubectl get hpa vllm-prefill-hpa -n mindie -o jsonpath='{.spec.maxReplicas}'` 确认 `maxReplicas` 已变为 `6`。

`policy.json` 各字段说明如下：

| JSON 路径 | 说明 | 怎么改 |
|-----------|------|--------|
| `namespace` | 目标 namespace | 必须与 `motor_deploy_config.job_id` 一致；该 namespace 中只能有一套受管 RBG |
| `roles` | 要更新的角色 HPA 集合 | 当前入口只支持 `prefill` 和 `decode`，可同时写两个角色 |
| `roles.prefill` | Prefill 角色的 HPA 更新片段 | 只写需要修改的字段；该角色没有 HPA 时先通过正常部署创建 |
| `roles.prefill.spec` | HPA 的 `spec` 片段，不是完整 HPA 对象 | 只写 `spec` 下的字段，不要写 `metadata` 或 `status` |
| `roles.prefill.spec.maxReplicas` | 修改后的最大实例数 | 按容量上限调整，必须大于等于当前 `minReplicas` |

如需同时更新 Decode，按 `roles.decode.spec` 的相同结构添加。此入口要求 namespace 中恰好有一个受管 RBG，且指定角色的 HPA 已存在；不创建缺失 HPA，也不修改 `scaleTargetRef`。对象按字段合并、数组整体替换。修改成功后若希望后续部署继续使用新策略，需同步维护原部署配置中的 `scaling_policy`；该更新命令不回写原配置。

> [!NOTE] 说明
> 该命令不能与 `--dry-run`、`--update_config` 或 `--update_instance_num` 组合使用，否则报 `RBG scaling-policy update cannot be combined with --dry-run or another update operation`。

## 支持范围

- 同一 namespace 只部署一套 RBG，运行时 ConfigMap 固定为 `motor-config`。
- RBG 的实例联动重建由 `restartPolicy` 实现。`ras_monitor` 仍通过旧 `delete.sh` 删除并重新部署整套服务，不具备 RBG 专用清理流程的数据 PVC 保留语义，不推荐作为 RBG 的实例恢复入口；`kubectl delete pod` 只补建单个 Pod，也不能替代整实例重建。详见 [ras_monitor 说明](../../../features/fault_tolerance/ras_monitor/README.md)。
- 不支持 P2D；显式设置 `enable_scale_p2d=true` 会报错（`RBG deployment does not implement P2D`），省略或关闭时落实为 `false`。
- 不支持容器快照；设置 `motor_container_snapshot_config.enable_snapshot=true` 会报错（`RBG deployment does not implement container snapshot`）。
- 正常部署 Job 完成表示资源已提交，不代表所有工作负载就绪或业务推理验证完成，部署后须完成[部署后验收](#部署后验收)。
- RBG v0.8.0 的组级 Gang 成员数只按角色 `replicas` 计算，不乘每实例 Pod 数；使用多 Pod 实例（例如 A2 参考配置）时的部署方式见[按硬件场景配置、部署与验证](#按硬件场景配置部署与验证)。

## 调度规格限制

本节是 Motor RBG 调度限制与原理的参考资料：先汇总部署前需要了解的调度限制，再说明 Volcano 队列的设置方式，最后解释 Ascend Volcano 的超节点调度与 `sp-block` 处理原理，以及当前 Motor RBG 适配器的适配边界。
部署前需要了解的限制已汇总在下表，其余内容供迁移硬件规格或排查超节点调度问题时参考。

下表列出当前 Motor RBG 适配器的明确限制，校验实现在 [`config.py`](config.py) 的
`validate_rbg_gang_configuration()` 中：

| 配置或规格 | 当前行为 |
|------------|----------|
| `huawei.com/schedule_policy: *-sp` 超节点策略 | 当前 Motor RBG 适配器在渲染时直接拒绝；关闭 `gang_scheduling` 也不能使用。这是 Motor RBG 适配器的限制，不代表 Ascend Volcano 不支持这些策略 |
| 同一 RBG 中，带硬件调度注解的活动角色使用不同的 `(sp-block, huawei.com/schedule_policy)` 组合 | 启用组调度时拒绝；当前适配器不能用一个 RBG PodGroup 保留不同的实例硬件调度策略 |
| 活动角色使用不同的 `schedulerName` | 拒绝；存在 `sp-block` 或硬件调度策略时，所有活动角色还必须使用 `volcano`；启用组调度时同样必须为 `volcano` |
| 角色串行创建、角色依赖或组件 `depends-on` 依赖 | 启用组调度时拒绝；角色需使用 `podManagementPolicy: Parallel` |

> [!NOTE] 说明
> 表中的“活动角色”指 `replicas` 大于 0 的角色；`replicas` 为 0 的未启用角色不参与上述校验。

<!-- -->

> [!IMPORTANT] 重要
> 从 InferServiceSet 迁移到 RBG 时，应检查各 `motor_engine_*_config.additional_annotations` 和自定义模板中的
> `huawei.com/schedule_policy`、`sp-block`。依赖上述不支持规格的部署，不能仅切换 `deploy_mode` 后沿用。
> 关闭组调度仅会放宽部分校验，源码校验通过不能作为该硬件部署方案已验证的依据。

**队列设置**

Volcano 队列通过 `motor_deploy_config.scheduling_queue` 设置，字段说明见[rbg_config 字段](#rbg_config-字段)。该字段的写入方式与使用限制如下：

- Motor 的 [`render.py`](render.py) 将该值写入 RBG 的 `rbg.workloads.x-k8s.io/group-gang-scheduling-volcano-queue` 注解，
  与 RBG v0.8.0 的 [`Volcano PodGroupManager`](https://github.com/sgl-project/rbg/blob/v0.8.0/pkg/scheduler/volcano/manager.go)读取的键一致。
- 启用组调度时，组级 `PodGroup.spec.queue` 使用该队列；关闭组调度时不创建该组级 PodGroup。
- 使用前仍需确认目标 Volcano 队列已存在，且 `scheduler_name` 为 `volcano`。
- 组调度、调度器或 `scheduling_queue` 的变更不允许在线修改，需要清理后重新部署，见[配置更新与清理](#配置更新与清理)。

### `sp-block` 与超节点调度

mind-cluster v26.2.0 的 Ascend Volcano 实现了 A3、A5 的超节点调度与 `sp-block` 处理，当前 Motor RBG 适配器的接入边界如下：

- A3 的 `sp-block` 指定逻辑超节点的 NPU 数：以 DeepSeek-V4.1-Flash 的 A3 参考配置为例，P/D 各为一个 16 NPU 的 Pod，`sp-block=16` 对应每块一个节点，P、D 两个逻辑块不保证来自同一物理超节点。A5 默认注入的 `chip8-node8` 是节点内互联策略，同时生成 `sp-block=8` 也不会自动启用超节点调度；A5 的 `chip8-node8-ra64-sp` 等以 `-sp` 结尾的策略才会读取 `sp-block` 做超节点亲和调度，而当前适配器在渲染时直接拒绝 `*-sp` 策略。
- RBG 的 Gang 调度通过组级 PodGroup 和 `scheduling.k8s.io/group-name` 绑定 Pod，不自动生成 P/D 同物理超节点约束；关闭 Gang 也不会移除 Motor 注入的硬件注解，存在这些注解时 `scheduler_name` 仍须为 `volcano`。
- RBG v0.8.0 的 PodGroup 未设置 `spec.minResources`，而 MindCluster v26.2.0 的组级 NPU 识别还依赖 PodGroup 的 `volcano.sh/schedule.plugin` 注解（当前 Motor 未注入）；`getJobAnnotationFromJobInfo()` 回退读取 Pod 注解时也只取一个 Task，而组内同时包含非 NPU 角色。因此 P/D 的注解一致或 Motor 校验通过，均不足以证明硬件策略已在组级可靠生效，需要完成实际调度验证，检查项见[部署后验收](#部署后验收)。

若要求 P/D 位于同一指定超节点，可为 `prefill_node_selector` / `decode_node_selector` 设置相同且准确标识该超节点成员的标签作为静态范围约束（配置方法见[按硬件场景配置、部署与验证](#按硬件场景配置部署与验证)）；该约束不会补齐上述调度接入，也不能替代硬件策略所需的真实拓扑信息，应分别验证节点归属、硬件调度和业务推理。

> [!IMPORTANT] 重要
> 不能仅修改注解或关闭 Gang 就宣称问题已解决；`sp-block` 与调度策略的能力范围以 mind-cluster v26.2.0 和 RBG v0.8.0 源码为准，当前适配器的校验实现在 [`config.py`](config.py) 的 `validate_rbg_gang_configuration()`，注解生成见 [`pods.py`](pods.py)、[`render.py`](render.py)。

## 附录

本附录汇总部署完成后的其他命令与常见问题，供按需查阅。

### 其他命令

| 命令 | 用途 | 预期结果 | 详细说明 |
|------|------|----------|----------|
| `python3 deploy.py --config_dir "$CONFIG_DIR" --update_config` | 仅更新白名单内的运行配置，不主动重启 Pod | 打印 `Configmap refreshed.`；非白名单变更被忽略并记录警告 | [配置更新与清理](#配置更新与清理) |
| `python3 deploy.py --config_dir "$CONFIG_DIR" --update_instance_num` | 手动扩缩容：只修改实例数，目标角色须已解除 HPA/Adapter 管理 | 打印 `instance num update end.`；RBG 中目标角色的 `replicas` 变为新值 | [扩缩容](#扩缩容) |
| `python3 deploy.py --update_scaling_policy policy.json` | 热更新已存在的 P/D HPA，`policy.json` 的格式见详细说明 | 以 JSON 形式打印 `updated`、`namespace` 和 `changes` | [扩缩容](#扩缩容) |
| `MOTOR_DEPLOY_MODE=rbg bash ../cloud_native_deploy/cleanup.sh "$NAMESPACE"` | 清理 RBG 及配套资源 | 结束时打印 `RBG cleanup completed for namespace: mindie` | [配置更新与清理](#配置更新与清理) |

表中 `$CONFIG_DIR` 为 [公共配置](#公共配置)中设置的配置目录，`$NAMESPACE` 为 `job_id` 对应的业务 namespace（`cleanup.sh` 需在 `examples/deployer/` 目录执行）。

`--update_config` 只将[白名单](../update_config_whitelist.py)内的变更合入线上基线，非白名单变更会被忽略并记录警告（`The following config items are not in the update whitelist and have been ignored: ...`）；它仅修改 `motor-config` 中的 `user_config.json`，不修改 `env.json`、启动脚本或 Pod 模板。

> [!NOTE] 说明
> RBG 模式下 `--update_config` 与 `--update_instance_num` 不能同时使用，否则报 `RBG requires selecting only one update operation`。

### FAQ

#### 安装失败排查

| 现象 | 常见原因 | 处理方式 |
|------|----------|----------|
| `helm upgrade --install ... --wait` 报 `Error: timed out waiting for the condition` | 控制器或 CRD Upgrader 的镜像拉取失败；CRD Upgrader Job 未完成；节点资源不足 | 执行 `kubectl -n rbgs-system get pods` 查看 Pod 状态。出现 `ImagePullBackOff` 或 `ErrImagePull` 时，用 `kubectl -n rbgs-system describe pod <Pod 名>` 查看原因，按[镜像准备](#镜像准备)导入镜像或改用私有仓库地址后重新执行安装命令。CRD Upgrader Job 失败时 Helm 不会继续安装控制器，可执行 `kubectl -n rbgs-system get jobs` 和 `kubectl -n rbgs-system logs job/rbgs-crds-upgrade-080-16705159` 查看原因 |
| `kubectl wait` 报 `error: timed out waiting for the condition on deployments/rbgs-controller-manager` | 控制器镜像拉取失败，或 Pod 未能调度 | 执行 `kubectl -n rbgs-system get pods` 和 `kubectl -n rbgs-system describe pod <Pod 名>`，根据事件处理镜像或调度问题后重新执行 `kubectl wait` |
| JSON patch 报错包含 `add operation does not apply: doc is missing path` | 目标 Deployment 的容器没有 `args` 字段，通常是清单被修改过，或该 Deployment 不是由上游清单创建 | 执行 `kubectl -n rbgs-system get deploy rbgs-controller-manager -o jsonpath='{.spec.template.spec.containers[0].args}'` 检查参数列表；必要时重新应用上游清单，或改用 Helm 安装 |
| Motor 部署报 `Missing served v1alpha2 CRD <名称>` | RBG 的 CRD 未安装，或 `v1alpha2` 版本未启用 | 完成安装 RBG v0.8.0。Helm 方式由 CRD Upgrader Job 安装 CRD；也可按上游指导手动执行 `kubectl apply --server-side -f config/crd/bases/`，再以 `--set crdUpgrade.enabled=false` 安装控制器。随后按[验证安装](#验证安装)检查 |
| Motor 部署报 `Deployment namespace must exist and not be terminating` | 业务 namespace 不存在或正在删除 | 按 [A2 部署](#部署)中的步骤创建 namespace，或等待删除完成后重新创建 |
| Motor 部署在预检阶段报 `RuntimeError: Command failed (exit 1)`，或报错附带 `Error from server (Forbidden)` | 部署账号缺少权限 | 按仓库 [ClusterRole](../../../cloud_native_deploy/k8s/clusterrole.yaml) 核对部署账号权限（集群管理员可用 `kubectl auth can-i` 逐项自查），补齐后重新部署 |
| 控制器参数中没有 `--scheduler-name=volcano` | Helm 安装时未设置 `controller.features.gangScheduling.schedulerName=volcano`，或 kubectl 方式未执行 JSON patch | Helm 方式重新执行带 `--set controller.features.gangScheduling.schedulerName=volcano` 的安装命令；kubectl 方式先检查参数是否已存在，再按[安装 RBG v0.8.0](#安装-rbg-v080)执行 patch |

#### 部署失败排查

- 命令在提交资源前报错（配置校验失败或上述集群检查未通过）：尚未提交任何 RBG 资源，按报错信息修正后重新执行。常见的配置类报错及处理见[调度规格限制](#调度规格限制)。
- 日志出现 `RBG operation stopped; prior successful requests remain applied; runtime configuration may already be updated`：此前的请求已经生效，修正问题后重新执行同一命令即可，部署命令可以重复提交。
- Pod 长时间处于 Pending：用 `kubectl describe pod <Pod名> -n mindie` 查看调度事件，并检查节点标签、NPU 资源与 PVC；关闭组调度（例如 A2 参考配置）时各 Pod 独立调度，可能只有部分 Pod 起来，而实例要等它的全部 Pod 就绪才启动，此时同样按本项排查；容器未启动时检查镜像与挂载；Pod 已 Running 但服务不可用时，查看各 Pod 日志、探针以及 Node Manager 与引擎的状态。
- 报 `No node in cluster with label accelerator=huawei-Ascend910 for hardware_type=...`、`Matched nodes for hardware_type=... do not have label accelerator-type` 或 `No node in cluster matches nodeSelector for ...`：集群节点缺少与 `hardware_type` 匹配的标签，或 `prefill_node_selector` / `decode_node_selector` 填写的标签没有节点满足，按[环境准备](../../../../docs/zh/user_guide/environment_preparation.md#设置节点标签)为节点打标签后重试。
- 报 `CRD <名称> does not support generated ...; upgrade RBG` 或 `CRD <名称> does not support restartPolicyConfig.<字段>=...; upgrade RBG`：集群中的 RBG CRD 版本过旧，按[安装 RBG v0.8.0](#安装-rbg-v080)重新安装或升级 CRD。
- 报 `motor_deploy_config NodePorts [...] must all be set together`：`coordinator_infer_node_port`、`coordinator_obs_node_port`、`controller_observability_node_port` 三个字段必须同时设置；报 `NodePort <端口> occupied by unverified Service/...`：该 NodePort 已被其他 Service 占用，更换端口或先释放占用者。

#### 配置更新与清理

修改运行中的 RBG 时，按变更内容选择入口：

| 变更内容 | 入口 |
|----------|------|
| 镜像、环境变量和支持更新的 Pod 模板字段 | 正常部署入口重新提交，相关角色可能发生滚动更新 |
| 白名单内支持热加载的运行配置 | `--update_config`，见[其他命令](#其他命令) |
| 实例数 | `--update_instance_num` 或 HPA，见[扩缩容](#扩缩容) |
| 组调度、调度器、`scheduling_queue`、活动引擎角色的实例形态 / 每实例 Pod 数 / 重启策略，以及 RBG 名称、业务名称、namespace | 更新检查会拒绝，需先清理再按新配置部署 |

更新配置时，修改 `$CONFIG_DIR/user_config.json`（`CONFIG_DIR` 见 [公共配置](#公共配置)）后重新执行 `python3 deploy.py --config_dir "$CONFIG_DIR"`，以 `RBG/<rbg_name> resources submitted; workload readiness and business inference are not verified` 和 `Deploy complete.` 结束即提交成功。以下变更会被拒绝，需先清理再部署：

- `Changing gang, scheduler or queue requires redeployment`：修改组调度、调度器或 `scheduling_queue`。
- `Updating RBG cannot change deployment identity`：修改 `logical_service_name`。
- `Namespace <namespace> already contains RBG '<旧名称>'; requested '<新名称>'`：修改 `rbg_config.name`。
- `Changing role pattern requires redeployment` 或 `Changing member count or restart policy requires redeployment`：修改引擎角色的实例形态、每实例 Pod 数或重启策略。
- 修改 `job_id`（namespace）不会报错，而是在新的 namespace 中按全新部署处理，原 namespace 的资源需单独清理。

清理时，在 Motor 源码根目录执行以下命令（先进入 `examples/deployer/`，并设置与 `job_id` 一致的 `NAMESPACE`，示例为 `mindie`）：

```bash
cd examples/deployer
# 清理 RBG：命令行必须带 MOTOR_DEPLOY_MODE=rbg；也可使用 TUI 删除
MOTOR_DEPLOY_MODE=rbg bash ../cloud_native_deploy/cleanup.sh "$NAMESPACE"
```

预期出现 `RBG cleanup completed for namespace: <namespace>`。TUI 删除与 `cleanup.sh` 使用同一 RBG 清理流程：先处理受管 HPA，再删除 RBG、等待其 Pod、RoleInstance、RoleInstanceSet 和 Adapter 退出，随后清理业务 Service、协调策略、运行时 SA/RBAC 和 `motor-config`。保留数据 PVC 和外部资源。

> [!WARNING] 注意
> 调用 `cleanup.sh` 时必须设置 `MOTOR_DEPLOY_MODE=rbg`。未设置时会走旧的非 RBG 清理流程：不删除 RoleBasedGroup 及其 Pod，却会删除 `motor-config`、全部 Deployment 和 Service；此后 `cleanup.sh` 因找不到 `motor-config` 不再执行 RBG 清理。旧 `delete.sh` 也不具备上述清理顺序与数据保留语义。
