# 手动扩缩容

## 特性介绍

手动扩缩容用于调整已部署推理服务的 Engine 实例数。修改 `user_config.json` 中的目标实例数，再以 `--update_instance_num` 参数运行部署脚本。

### 工作原理

扩缩容时，Deployer 将新的 `user_config.json` 与 ConfigMap `motor-config` 中的已部署配置对比，只允许修改实例数。扩缩容沿用 `deploy_mode` 指定的后端，支持 InferServiceSet、multi_deployment 和 RoleBasedGroup（RBG）。操作成功后，Deployer 将新的配置写回 `motor-config`，作为后续扩缩容和刷新的基线。

### 约束与限制

| 约束维度 | 要求 |
|----------|------|
| 硬件 | <ul><li>Atlas 800I A2推理服务器</li><li>Atlas 800I A3超节点服务器</li><li>Atlas 850风冷超节点</li><li>Atlas 850E风冷超节点</li></ul>手动扩缩容无额外硬件限制，与已部署服务使用的机型一致。 |
| 部署场景 | 支持PD分离（修改<code>p_instances_num</code>、<code>d_instances_num</code>）、PD混部（修改<code>hybrid_instances_num</code>）；RBG还支持已创建Encode Role的拓扑（修改<code>e_instances_num</code>）。 |
| 特性互斥 | 手动扩缩容与自动弹性扩缩容互斥，不能叠加使用。 |
| 引擎 | 支持vLLM和SGLang；扩缩容不切换引擎，须与已部署服务的<code>engine_type</code>保持一致。 |
| 软件依赖 | 需要K8s集群管理员的kubectl权限，且集群内已有首次部署生成的ConfigMap <code>motor-config</code>。 |
| 其他限制 | <ul><li>扩缩容时仅允许修改<code>motor_deploy_config.p_instances_num</code>、<code>motor_deploy_config.d_instances_num</code>、<code>motor_deploy_config.hybrid_instances_num</code>、<code>motor_deploy_config.e_instances_num</code>中已在基线配置且对应Role已存在的实例数；</li><li>InferServiceSet / multi_deployment模式的实例数范围为[1, 16]；RBG手动扩缩容允许Decode缩容到0，Prefill、Encode、Union至少保留1个实例；RBG初次部署的副本数可为0。副本上限由集群资源和自动扩缩容策略约束；</li><li>扩缩容只影响Engine实例，Controller / Coordinator不会在扩缩容路径中更新；</li><li>如需修改镜像、挂载路径等非实例数配置，请进行重新部署；</li><li>已部署配置的基线为集群内ConfigMap（motor-config）中的user_config；</li><li>Prefix Cache特性默认开启，该特性会复用已计算好的KV Cache。新扩容的实例没有KV Cache缓存，该实例的推理性能可能出现小幅度劣化并在一段时间后恢复。</li></ul> |

## 特性使用

### 环境准备

- 按实际场景完成首次部署，参见[PD混部服务部署](../../deployment/k8s/pd_aggregation_deployment.md)、[PD分离服务部署](../../deployment/README.md#k8s-pd-disaggregation)或[SGLang PD分离服务部署](../../deployment/README.md#k8s-pd-disaggregation-sglang)。
- 首次部署会创建 `Controller`、`Coordinator` 和推理实例。部署命令执行完成时，日志会出现 `all deploy end.` 和 `Deploy complete.`。已部署的配置保存在 `job_id` 对应命名空间中的 ConfigMap `motor-config`。确认服务能正常处理推理请求后，即可对现有实例执行扩缩容。
- 具备 Kubernetes 集群管理员的 `kubectl` 权限。

### 使用场景

**场景一：PD分离**

适用于Prefill和Decode分离部署的场景，通过修改`p_instances_num`和`d_instances_num`分别调整P、D实例数。

**场景二：PD混部**

适用于Prefill和Decode混合部署的场景，通过修改`hybrid_instances_num`调整Union实例数。

除上述两种场景外，含Encode角色的RBG拓扑可通过修改`e_instances_num`调整Encode实例数；该角色必须已在首次部署时创建。

### 使用样例

#### 扩缩容后端说明

- **InferServiceSet / multi_deployment**：扩容时，Deployer 只对新增编号的 Engine 工作负载执行 `kubectl apply`，已运行的实例继续运行。缩容时，从编号最大的实例开始删除，并同步清理`output/deployment/`下对应的engine YAML文件。InferServiceSet模式可通过`InferServiceSet`资源核对角色副本数。
- **RBG**：Deployer读取在线`RoleBasedGroup`，以带UID、resourceVersion和角色名校验的JSON Patch更新对应Role的`replicas`；成功后再更新ConfigMap `motor-config`中的配置基线。RBG资源名称取`motor_deploy_config.rbg_config.name`；未配置时继承`logical_service_name`，两者均未配置时为`vllm`。

两种后端使用相同的配置字段和`--update_instance_num`命令。RBG角色一旦由HPA或`RoleBasedGroupScalingAdapter`托管，不能再对同一角色执行手动扩缩容；应先按[自动弹性扩缩容特性](auto_scaling.md)停用该角色的自动策略，再执行本节操作。

#### 修改实例数

在首次部署使用的 `user_config.json` 中，只修改目标角色的实例数字段，其他字段保持原值。以下 JSON 仅展示修改位置。完整参数见 [user_config.json 配置说明](../../configuration/config_reference.md#motor_deploy_config)。

| <code>motor_deploy_config</code> 下的字段 | 适用场景 | 类型 | 取值范围 | 必填 | 默认值 |
| --- | --- | --- | --- | --- | --- |
| <code>p_instances_num</code> | PD 分离的 Prefill | int | InferServiceSet / multi_deployment 为 [1, 16]，RBG 手动扩缩容至少为 1 | 是（PD 分离） | 1 |
| <code>d_instances_num</code> | PD 分离的 Decode | int | InferServiceSet / multi_deployment 为 [1, 16]，RBG 手动缩容可到 0 | 是（PD 分离） | 1 |
| <code>hybrid_instances_num</code> | PD 混部的 Union | int | InferServiceSet / multi_deployment 为 [1, 16]，RBG 手动扩缩容至少为 1 | 是（PD 混部） | 无 |
| <code>e_instances_num</code> | RBG 中已创建的 Encode | int | RBG 手动扩缩容至少为 1 | 按部署拓扑 | 参见配置说明 |

##### 场景一：PD分离

例如，将 Prefill 从 1 个扩到 2 个，只将 `p_instances_num` 改为 `2`，Decode 的 `d_instances_num` 保持原值。

```json
{
  "motor_deploy_config": {
    "p_instances_num": 2
  }
}
```

##### 场景二：PD混部

例如，将 Union 从 1 个扩到 2 个，只将 `hybrid_instances_num` 改为 `2`。

```json
{
  "motor_deploy_config": {
    "hybrid_instances_num": 2
  }
}
```

#### 执行扩缩容

从仓库根目录进入 `examples/deployer`，再执行扩缩容命令。运行前，将 `/path/to/motor-config` 换成首次部署时存放 `user_config.json` 和 `env.json` 的**实际绝对路径**。这个路径是占位符，配置目录随部署时选择的模型和样例而定。

```bash
cd examples/deployer
config_dir='/path/to/motor-config'
python3 deploy.py --config_dir "$config_dir" --update_instance_num
```

如果首次部署时分别指定了 `user_config.json` 和 `env.json`，请在 `examples/deployer` 目录下执行以下命令，并将示例路径替换为这两个文件的实际绝对路径。

```bash
python3 deploy.py \
  --user_config_path "/path/to/user_config.json" \
  --env_config_path "/path/to/env.json" \
  --update_instance_num
```

若命令提示 Inference TLS 或 API Key 安全预检未通过，请参见[部署前安全预检](../../deployment/k8s/README.md#deployment-security-precheck)完成配置。仅在隔离测试环境需要沿用现有配置时，可追加 `--skip-check`。

扩缩容完成时，日志会出现 `instance num update end.`。

### 验证特性

以下以PD分离将`p_instances_num`从1扩到2、再缩回1为例。命令中的`{namespace}`须替换为实际命名空间，且须与`job_id`一致。

1. 检查扩缩容命令是否成功。

   成功时deploy日志出现：

   ```output
   instance num update end.
   ```

2. 检查ConfigMap中的实例数是否已更新。

   ```bash
   kubectl get configmap motor-config -n {namespace} -o jsonpath='{.data.user_config\.json}' | python3 -c "import sys,json; d=json.load(sys.stdin); c=d['motor_deploy_config']; print('p_instances_num=', c.get('p_instances_num'), 'd_instances_num=', c.get('d_instances_num'))"
   ```

   扩容到2个P实例后回显示例如下：

   ```output
   p_instances_num= 2 d_instances_num= 1
   ```

   缩容回1个P实例后回显示例如下：

   ```output
   p_instances_num= 1 d_instances_num= 1
   ```

3. 检查Engine实例状态。

   ```bash
   kubectl get pod -n {namespace}
   ```

   扩容后新增高index的Engine实例处于Running状态，回显示例如下：

   ```output
   NAME                         READY   STATUS    RESTARTS   AGE
   vllm-0-controller-0-xxx      1/1     Running   0          1m
   vllm-0-coordinator-0-xxx     1/1     Running   0          1m
   vllm-0-decode-0-0            1/1     Running   0          1m
   vllm-0-prefill-0-0           1/1     Running   0          1m
   vllm-0-prefill-1-0           1/1     Running   0          20s
   ```

   缩容后高index的实例进入Terminating并被删除，回显示例如下：

   ```output
   NAME                         READY   STATUS        RESTARTS   AGE
   vllm-0-controller-0-xxx      1/1     Running       0          2m
   vllm-0-coordinator-0-xxx     1/1     Running       0          2m
   vllm-0-decode-0-0            1/1     Running       0          2m
   vllm-0-prefill-0-0           1/1     Running       0          2m
   vllm-0-prefill-1-0           1/1     Terminating   0          1m
   ```

4. 根据部署后端检查角色副本数是否与配置一致。

   **InferServiceSet模式**

   ```bash
   kubectl get inferserviceset vllm -n {namespace} -o jsonpath='{range .spec.template.roles[*]}{.name} replicas={.replicas}{"\n"}{end}'
   ```

   扩容后回显示例如下：

   ```output
   prefill replicas=2
   decode replicas=1
   ```

   缩容后回显示例如下：

   ```output
   prefill replicas=1
   decode replicas=1
   ```

   **RBG模式**

   `{rbg-name}`取`motor_deploy_config.rbg_config.name`；未配置时继承`logical_service_name`，两者均未配置时使用`vllm`。

   ```bash
   kubectl get rolebasedgroup {rbg-name} -n {namespace} -o jsonpath='{range .spec.roles[*]}{.name} replicas={.replicas}{"\n"}{end}'
   kubectl get roleinstance -n {namespace} -l rbg.workloads.x-k8s.io/group-name={rbg-name}
   ```

   PD分离扩容后，第一条命令回显示例如下：

   ```output
   prefill replicas=2
   decode replicas=1
   ```

   缩容后`prefill replicas`恢复为1。同时确认新增或保留的RoleInstance及其Pod进入Ready / Running状态。RBG缩容由控制器回收RoleInstance，不依赖本地`output/deployment/`中的高index YAML文件。

   PD混部场景将上述检查中的`p_instances_num` / `prefill`替换为`hybrid_instances_num` / `union`即可。

## 常见问题

### ConfigMap motor-config not found or has no user_config in cluster

**问题描述**

执行扩缩容时报错`ConfigMap motor-config not found`或`has no user_config in cluster`。

**原因分析**

推理服务尚未完成首次部署，或当前命令使用的命名空间缺少配置基线。

**解决步骤**

1. 确认当前集群和命名空间正确，命名空间应与 `user_config.json` 中的 `job_id` 一致。
2. 如果服务尚未部署，按[环境准备](#环境准备)中的对应部署指南完成首次部署。部署命令执行完成时，日志会出现 `all deploy end.` 和 `Deploy complete.`。确认命名空间中已生成包含 `user_config.json` 的 ConfigMap `motor-config`，再执行扩缩容。

### user_config changes detected beyond instance numbers

**问题描述**

执行扩缩容时出现`user_config changes detected beyond instance numbers`。

**原因分析**

除实例数外还修改了其他配置。扩缩容路径只允许改`p_instances_num`、`d_instances_num`、`hybrid_instances_num`，或 RBG 已有 Encode 角色的 `e_instances_num`。

**解决步骤**

1. 检查`user_config.json`，确保仅修改了`p_instances_num`、`d_instances_num`、`hybrid_instances_num`，或 RBG 已有 Encode 角色的 `e_instances_num`，未修改镜像、挂载路径、并行度等其他配置项。
2. 如需对比基线配置，可查看集群内ConfigMap（motor-config）中的user_config。

   ```bash
   kubectl get configmap motor-config -n {namespace} -o jsonpath='{.data.user_config\.json}' | python3 -m json.tool
   ```

3. 如需修改非实例数配置，请按对应部署指南重新部署服务。

### RBG角色不能手动扩缩容

**问题描述**

RBG模式执行扩缩容时出现`cannot be scaled manually`。

**原因分析**

目标角色已被HPA或`RoleBasedGroupScalingAdapter`托管。为避免手动命令与控制器同时写入副本数，Deployer会拒绝本次操作。

**解决步骤**

1. 查看目标角色对应的HPA和ScalingAdapter。

   ```bash
   kubectl get hpa,rolebasedgroupscalingadapter -n {namespace}
   ```

2. 在`user_config.json`中停用该角色的`scaling_policy`并通过原部署入口应用变更，确认相关HPA / ScalingAdapter不再托管该角色。
3. 再执行`--update_instance_num`。不要仅临时删除HPA后立即手动扩缩容，否则重新应用原配置时自动策略可能被再次创建。

### RBG副本已更新但配置基线更新失败

**问题描述**

命令提示RBG已更新，但`configuration baseline was not updated`。

**原因分析**

RoleBasedGroup Patch已成功，随后更新ConfigMap `motor-config`失败。此时在线副本数与配置基线可能不一致。

**解决步骤**

1. 分别检查RoleBasedGroup角色副本数与ConfigMap中的实例数。
2. 先排除ConfigMap权限、资源版本冲突等问题，再使用与在线副本数一致的`user_config.json`修复配置基线。
3. 未核对在线状态前不要反复执行相同扩缩容命令。
