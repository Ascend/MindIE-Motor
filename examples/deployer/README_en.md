# Deployer Deployment Tool

This directory contains the deployment scripts and configuration templates for PD-disaggregated services, used to deploy components such as Controller, Coordinator, and Engine in a cluster.

## Usage

This directory provides the scripts and example configurations needed for deployment. Before a formal deployment, complete the environment preparation and configuration following the guide for your environment in [Deployment entries](#deployment-entries). For other deployment solutions, see [Deployment modes](../../docs/zh/user_guide/deployment/README.md).

For the RoCE on-site changes on Ascend 950PR&950DT products, see **[Memcache pooled backend service deployment guide for Ascend 950PR&950DT product servers across supernodes](../../docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache_950.md)**. Modify a deployment copy per the file list; do not merge it into the main branch directly.

## Deployment Entries

The entry commands are run in the `examples/deployer/` directory, with file paths relative to the repository root. Before execution, prepare the configuration per the corresponding guide and fill in the required parameters.

| Runtime environment | Entry | File path | Deployment guide |
|----------|------|----------|----------|
| Kubernetes | `python3 deploy.py` | [`examples/deployer/deploy.py`](deploy.py) | [Kubernetes PD-disaggregated service deployment](../../docs/zh/user_guide/deployment/k8s/pd_disaggregation_deployment.md) |
| Docker | `python3 docker_deploy.py` | [`examples/deployer/docker_deploy.py`](docker_deploy.py) | [Docker multi-container PD-disaggregated service deployment](../../docs/zh/user_guide/deployment/docker/host/pd_disaggregation_deployment.md) |
| Slurm + Apptainer | `python3 slurm_deploy.py start` | [`examples/deployer/slurm_deploy.py`](slurm_deploy.py) | [Slurm service deployment](../../docs/zh/user_guide/deployment/slurm/service_deployment.md) |

## Docker Process Management

Run `python3 management.py status` in the `examples/deployer/` directory of the corresponding container to view processes, PIDs, and log paths. After deployment, the service runs in the background. Exiting `docker exec` or pressing `Ctrl+C` does not stop the service. `RUNNING` only means the process is alive.

| Docker role | management.py component name |
| --- | --- |
| `coordinator`, `controller` | `coordinator`, `controller` |
| `management`, `coordinator_controller` | manage `coordinator` and `controller` separately; other local components follow `status` |
| `kv_store`, `kv_conductor` | `kv-store`, `kv-conductor` |
| `render`, `ccae_reporter` | `render`, `ccae-reporter` |
| `prefill`, `decode`, `union` | the instance names specified at deployment, for example `p0`, `d0`, `u0` |

```bash
python3 management.py show controller
python3 management.py logs controller -f
python3 management.py restart controller
python3 management.py stop controller
python3 management.py start controller
```

Press `Ctrl+C` to exit log tracking. Omitting the component name operates on all registered components in that container. `start` and `restart` use the last registered command and environment.

Before rerunning `docker_deploy.py --start`, the management plane, other non-engine roles, and single-container deployments must run `python3 management.py stop` in the target container to stop all registered components. When redeploying engines, stop the instances with the same names first. Other instances in the same container can keep running only when both sides specify non-overlapping devices through `--devices`.

When the host deployer has created companion containers for a standalone Coordinator, explicitly stopping or starting the Coordinator also affects those containers. The companion Render uses a separate image whose logs are kept by Docker; run `docker logs -f <main-container-name>-vllm-render` on the host to view them. The logs of the companion KV Conductor can be viewed by running `python3 management.py logs kv-conductor -f` inside its container. Abnormal process exits do not trigger linkage or restarts.

## Kubernetes Deployment Process

This section explains how `deploy.py` reads the configuration, generates and applies YAML, and how Kubernetes creates Pods and starts Motor components. The example commands in this section all require first entering `examples/deployer/` from the source repository root:

```bash
cd examples/deployer
```

### Inputs, Templates, and ConfigMap

Before running `deploy.py`, prepare the images, weights, node labels, and device plugins per the Kubernetes guide in [Deployment entries](#deployment-entries), and create the namespace with the same name as `motor_deploy_config.job_id`; the script does not create the namespace automatically.

1. Select the configuration directory that matches the model, engine, and hardware. `deploy.py` looks for `user_config.json` and `env.json` through `--config_dir`; explicitly specified `--config` and `--env` override the corresponding paths in the directory. When no directory is specified, both file paths must be provided together.
2. `deploy.py` reads `user_config.json` and runs the security pre-check and configuration validation. By default, the security pre-check requires enabling `motor_deploy_config.tls_config.infer_tls_config.enable_tls` and configuring `enable_api_key` and `api_key_file` of `motor_coordinator_config.mgmt_api_key_config`. For the fields, see the [configuration parameter description](../../docs/zh/user_guide/configuration/config_reference.md); for the management authentication behavior, see [management interfaces](../../docs/zh/user_guide/api/management_interfaces.md). `--dry-run`, `--update_config`, and `--update_instance_num` also run this check. To reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command per [pre-deployment security pre-check](../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck).
3. For non-`--dry-run` deployments, `set_env_to_shell()` in `lib/utils.py` reads `env.json`, merges the common environment section `motor_common_env` with the per-component sections (component values win on name conflicts), and writes them into the `set_*_env` functions in `startup/common.sh` and `startup/roles/*.sh`. This step modifies the local startup scripts, so running it in a separate deployment copy is recommended.
4. `deploy.py` selects the generator in `lib/generator/` by `motor_deploy_config.deploy_mode`, fills the configuration from `user_config.json` into the templates in `yaml_template/`, generates YAML, and writes it to `output_yamls/`. Host-IPC and other switches in `env.json` also affect the generated PodSpec, so both configuration files must be prepared together.
5. After checking the NodePort conflicts of the generated resources, it creates or updates the `motor-config` ConfigMap in the namespace and then applies the generated YAML in order. The ConfigMap contains the `user_config.json`, startup scripts, probes, preStop, and other files used by this deployment, with role scripts stored flattened by file name. `env.json` is not put into the ConfigMap or imported through `envFrom`; its environment variables were written into the startup scripts in step 3.

`deploy.py` first generates the ConfigMap definition with `kubectl create configmap ... --dry-run=client -o yaml`, then creates or updates it through `kubectl apply -f -`, without generating a separate `motor-config.yaml` file. The user configuration actually used is saved as `output_yamls/.motor_config_user_config.json`, with the resolved `deploy_mode` filled in; the original `user_config.json` is not modified.

The following diagram shows the normal deployment and the `--dry-run` preview flows; the usage of `--update_config` and `--update_instance_num` is described in [Other operations](#other-operations).

```mermaid
flowchart TD
    A[Select user_config.json and env.json] --> B[Read the configuration and run the pre-check and validation]
    B --> C{--dry-run?}
    C -->|No| D[Merge env.json and update the startup scripts]
    C -->|Yes| E[Render YAML by deploy_mode]
    D --> E
    E --> F[Write to output_yamls]
    F --> G{--dry-run?}
    G -->|Yes| H[Print NodePort conflicts and suggested ports, then finish]
    G -->|No| I[Check NodePorts and update the motor-config ConfigMap]
    I --> J[kubectl apply in the order for deploy_mode]
    J --> K[Controllers create Pods; the scheduler assigns nodes to Pods]
    K --> L[Mount the ConfigMap and run boot.sh]
    L --> M[common.sh synchronizes the configuration and starts components by ROLE]
```

### deploy_mode and YAML Apply Order

After the supporting RBG implementation is merged, `deploy_mode` supports the following four values, defaulting to `infer_service_set` when omitted. Before using `rbg`, confirm that the code, templates, and deployment RBAC are integrated; changing only the mode name in the configuration is not enough. All output files are under `output_yamls/`, with templates and generation paths defined by `lib/constant.py` and `lib/utils.py:get_deploy_paths()`. Always deploy through `deploy.py`, which creates the ConfigMap and applies the YAML in the order of the table:

| deploy_mode | Templates and generated resources | Actual apply order of a normal deployment |
|-------------|----------------|------------------------|
| `multi_deployment` | `controller_template.yaml` -> `mindie_motor_controller.yaml`; `coordinator_template.yaml` -> `mindie_motor_coordinator.yaml`; `engine_template.yaml` -> one engine YAML per E/P/D or E/U instance; storage, KV, and other standalone YAML generated as needed | `motor-config` -> Controller -> Coordinator -> E instances -> P, D instances (or U instances) -> optional storage PVC -> optional KV Store -> optional KV Conductor -> optional MF Store |
| `infer_service_set` | `infer_service_template.yaml` -> `infer_service.yaml`, containing Controller, Coordinator, engines, and optional KV roles; `mindie_motor_storage_pvc.yaml` generated as needed | `motor-config` -> `infer_service.yaml` -> optional storage PVC; the CRD and controller supporting `InferServiceSet` must be preinstalled |
| `single_container` | `single_container_template.yaml` -> `mindie_motor_single_container.yaml`; dynamic PVCs appended as extra YAML documents in the same file | `motor-config` -> `mindie_motor_single_container.yaml`; multiple components start in the same container, and no separate YAML is generated per component |
| `rbg` | `rbg_template.yaml` -> `RoleBasedGroup` (roles: controller, coordinator, prefill, decode, encode, union, kv-store, kv-conductor, mf-store), plus the business Service, runtime SA/RBAC, and `motor-config` | runtime SA/RBAC -> `motor-config` -> PVC as needed -> business Service -> CoordinatedPolicy -> RoleBasedGroup -> each role's ScalingAdapter binding, then HPA submission (when HPA is enabled); the RBG v0.8.0 controller and supporting CRDs (`workloads.x-k8s.io/v1alpha2`) must be preinstalled |

Engine file names look like `vllm_p0.yaml` and `vllm_d0.yaml`, with indexes starting from `0`; optional Encode instances use `_e0.yaml`, and PD-colocated Union instances use `_u0.yaml`. The file name prefix follows the engine: `vllm` for vLLM, `sglang` for SGLang, and `mindie-server` for MindIE LLM. No instance file is generated when the instance count is zero.

The optional files of `multi_deployment` include:

- `mindie_motor_storage_pvc.yaml`: generated when PVCs to be dynamically created are configured; not generated when NFS or hostPath is used, or when an existing PVC is referenced through `claim_name`.
- `mindie_motor_kv_store.yaml`: generated when KV Store is enabled and a standalone Store Pod needs to be created; not generated when reusing an existing Store in another namespace or when the `yuanrong` backend is used.
- `mindie_motor_kv_conductor.yaml`: generated when `kv_conductor_config.http_server_port` is non-zero.
- `mindie_motor_mf_store.yaml`: generated when the Prefill/Union configuration uses the SGLang engine.

The order in the table is the **resource submission order, not the component readiness order**. RBG with HPA enabled waits for the Adapter binding and `scale` initialization; other resources do not wait for the corresponding Pods to become ready one by one. The dynamic PVC of `multi_deployment` comes after Controller, Coordinator, and the engine instances but before KV Store, KV Conductor, and MF Store; the dynamic PVC of `infer_service_set` comes after `infer_service.yaml`. Therefore, Pods depending on that PVC may stay Pending until the PVC is bound. If storage must be ready in advance, prepare it before deployment; referenced existing PVCs must be in the namespace of `job_id`.

`output_yamls/` may contain leftover files from the last deployment or other modes. Do not use `kubectl apply -f output_yamls/` in place of `deploy.py`: it does not update the `motor-config` ConfigMap and may apply stale files.

### Multiple Services in One Namespace (enable_multi_service)

In `infer_service_set` mode, `motor_deploy_config.enable_multi_service` controls whether multiple services can coexist in the same namespace, defaulting to `false` (off).

- When off, deployment keeps the historical naming: no `serviceN` prefix, the ConfigMap is `motor-config`, and the InferServiceSet keeps the template root name. Once a live service exists in the namespace (either an un-prefixed legacy service or a numbered one), deploying another set fails directly.
- When on, the deployer automatically allocates `service1`, `service2`, ... based on the InferServiceSets still live in the namespace, prefixes the InferServiceSet name, suffixes the ConfigMap / ServiceAccount / PVC, and applies the `motor.mindie.io/service` and `motor.mindie.io/namespace` ownership labels.
- The switch must be consistent across all live services in the same namespace, subject to the currently live services: deploying with the switch on while un-prefixed services exist, or with the switch off while numbered services exist, fails directly. The switch can be set freely when no live service exists.
- "Live" is determined by the InferServiceSet (which is deleted on any uninstall), not by the ConfigMap. Therefore, the leftover `motor-config*` after a manual `kubectl delete` of the InferServiceSet neither blocks redeployment nor bumps the next number; an InferServiceSet in `Terminating` is not counted either.

This switch applies to `infer_service_set` only. `multi_deployment`, `single_container`, and `rbg` use the fixed `motor-config` and cannot share a namespace with another deployment mode; redeploying the same mode still updates the original resources. Nor can `infer_service_set` be added to their namespaces. The deployer treats the workload as authoritative, and leftover ConfigMaps do not block new deployments.

### RBG (RoleBasedGroup) Mode

This section assumes the RBG adaptation code, templates, cloud-native examples, and deployment RBAC are merged, and the deployer image contains the corresponding implementation. For the analysis baseline of Motor, RBG, and Ascend Volcano, see the [detailed RBG description](lib/rbg/README_en.md); when the branch in use lacks the integration, prepare the supporting source and image first — adding only `deploy_mode: rbg` is not enough.

With `deploy_mode` set to `rbg`, `deploy.py` renders a `workloads.x-k8s.io/v1alpha2` `RoleBasedGroup` with `yaml_template/rbg_template.yaml`, with fixed roles of controller, coordinator, encode, prefill, decode, union, kv-store, kv-conductor, mf-store; disabled roles remain in the template with zero replicas.

Main fields of `motor_deploy_config.rbg_config`:

| Field | Description |
|------|------|
| `name` | RBG name, used as the Pod name prefix, the prefix of the RBG-native headless Service (`s-{name}-{role}`), and the value of the `rbg.workloads.x-k8s.io/group-name` label; defaults to `logical_service_name` |
| `logical_service_name` | The business Service name infix, default `vllm`; the business Service name is `{template name}-{logical_service_name}-0-{role}` (`mf-store` is an exception, keeping the template name) |
| `gang_scheduling` | Whether gang scheduling is enabled, default `true` on first deployment; when enabled, `scheduler_name` must be `volcano` |
| `scheduler_name` | The Pod template's `schedulerName`, default `volcano` on first deployment |
| `restart_policy_by_role` | Restart policy per engine role; usually defaults to `RecreateRoleInstanceOnPodRestart`, and `None` for Decode/Union meeting the DP downgrade conditions, in which case an explicit configuration can only be `None` |
| `coordinated_policy` | Custom cross-role coordination policy; when first omitted, a default `engine-scaling` is generated. For configuration, see the [detailed RBG description](lib/rbg/README_en.md#rbg_config-fields) |

For a complete JSON example, types, defaults, and update methods of the six top-level fields, see the [complete rbg_config example](lib/rbg/README_en.md#complete-rbg_config-example). `scheduling_queue` sits in `motor_deploy_config`, and HPA's `scaling_policy` at the top level of `user_config.json`; neither goes into `rbg_config`.

Instance counts and replicas: `p_instances_num`, `d_instances_num`, `e_instances_num`, `hybrid_instances_num` correspond to `spec.roles[].replicas`; `single_p_instance_pod_num`, `single_d_instance_pod_num`, `single_e_instance_pod_num`, `single_hybrid_instance_pod_num` correspond to the number of Pods per instance. The default engine template writes them into `customComponentsPattern.components[0].size`; with `leaderWorkerPattern`, its `size` is written instead, and that value includes the leader.

RBG outputs are written to `output_yamls/<namespace>/<rbg_name>/`, containing `prerequisites.yaml`, `services.yaml`, `policy.yaml`, `rbg.yaml`, and `hpas.yaml`; the files for a Policy/HPA not submitted this time can be empty.

Prerequisites:

Volcano and the RBG v0.8.0 controller must be installed separately before deploying Motor. For installation commands, version requirements, and verification, see [RBG prerequisite component installation](lib/rbg/README_en.md#prerequisite-component-installation). The following commands run from the Motor source root; `RBG_SOURCE_DIR` uses an absolute directory that does not exist yet, and the installation does not change the current directory:

```bash
# Volcano: prepare the packages and images per the MindCluster Volcano installation guide, then run
kubectl apply -f volcano-v{version}.yaml

# RBG v0.8.0
RBG_SOURCE_DIR=/tmp/rbg-v0.8.0
git clone --branch v0.8.0 --single-branch https://github.com/sgl-project/rbg.git "$RBG_SOURCE_DIR"
helm upgrade --install rbgs "$RBG_SOURCE_DIR/deploy/helm/rbgs" \
  --create-namespace --namespace rbgs-system \
  --set controller.features.gangScheduling.schedulerName=volcano --wait
```

For more complete Volcano package preparation, single-node `useClusterInfoManager=false` configuration, and verification commands, see the link above.

- The RBG v0.8.0 controller and supporting CRDs are installed and running; the `rolebasedgroups`, `coordinatedpolicies`, `roleinstancesets`, `roleinstances`, and `rolebasedgroupscalingadapters` checked by the deployment flow must all provide the `v1alpha2` version.
- Gang scheduling is enabled by default and requires Volcano, with the **RBG controller** configured as `--scheduler-name=volcano`; the RBG Helm configuration is `controller.features.gangScheduling.schedulerName=volcano`, whose default is `scheduler-plugins`. Motor's `rbg_config.scheduler_name` must also be `volcano`.
- The deployment account needs full permissions for RBG, CoordinatedPolicy, Adapter, HPA, and runtime resources; verify the actual RBAC matching the deployer image, do not assume the branch in use contains the rules, and do not add only a single `list`; see [ClusterRole](../cloud_native_deploy/k8s/clusterrole.yaml).
- RBG's linked instance rebuilds are done by `restartPolicy`. `ras_monitor` still deletes and redeploys the whole service through the legacy `delete.sh` and does not have the data-PVC-retention semantics of an RBG-specific cleanup flow; it is not recommended as the instance-recovery entry for RBG. `kubectl delete pod` only rebuilds a single Pod and cannot replace a full instance rebuild; see the [ras_monitor description](../features/fault_tolerance/ras_monitor/README_en.md).

The following deployment commands start from the Motor source root and first enter `examples/deployer/`. Replace `CONFIG_DIR` with the directory containing the configured `user_config.json` and `env.json`, and keep `NAMESPACE` consistent with the `job_id` in it:

```bash
cd examples/deployer
CONFIG_DIR=/path/to/rbg-config
NAMESPACE=mindie

# Deploy or resubmit the configuration
python3 deploy.py --config_dir "$CONFIG_DIR"

# Update only the whitelisted runtime configuration, without restarting Pods
python3 deploy.py --config_dir "$CONFIG_DIR" --update_config

# Manual scaling: only instance counts may be changed
python3 deploy.py --config_dir "$CONFIG_DIR" --update_instance_num

# Clean up RBG: the command line must carry MOTOR_DEPLOY_MODE=rbg; deletion via the TUI is also possible
MOTOR_DEPLOY_MODE=rbg bash ../cloud_native_deploy/cleanup.sh "$NAMESPACE"
```

Before execution, complete the [security pre-check configuration](#security-pre-check). `--skip-check` is only for isolated local or test environment verification, must not be used in production, and should not be kept in production Helm values or Job parameters.

`--update_config` merges only [whitelisted](lib/update_config_whitelist.py) fields; configurations that support hot loading take effect after the in-container synchronization and process listening, and non-whitelisted changes are ignored with a warning logged. The command does not update `env.json`, the startup scripts, or the Pod template.

With `scaling_policy` configured at the top level, HPA is enabled through the normal deployment entry; when updating, omitting the field usually keeps the online HPA, and explicitly setting `"scaling_policy": {}` and resubmitting the configuration can disable the managed HPA and the corresponding Adapter. While roles are still managed by HPA/Adapter, `--update_instance_num` cannot be used for manual scaling. HPA adjusts the full instance count and does not change the number of Pods per instance. For the start/stop flow and P/D HPA policy update commands, see the [RBG scaling description](lib/rbg/README_en.md#scaling).

The cleanup flow handles HPA first, then deletes the RBG and waits for its descendants to exit, and finally cleans up the business Service, coordination policy, runtime permissions, and `motor-config`; data PVCs and external resources are retained. When running `cleanup.sh` from the command line, `MOTOR_DEPLOY_MODE=rbg` must be set, otherwise the legacy non-RBG cleanup flow runs. Running the legacy `delete.sh` directly does not have the same cleanup semantics.

Limitations:

- The current Motor RBG adapter rejects `huawei.com/schedule_policy: *-sp`, and disabling gang scheduling is also rejected; this does not mean MindCluster does not support supernode scheduling on the Atlas 800I A3 SuperPoD server / Ascend 950PR&950DT products.
- Default gang scheduling does not support active roles with hardware scheduling annotations using different `(sp-block, huawei.com/schedule_policy)` combinations. For DeepSeek-V4.1-Flash on the Atlas 800I A3 SuperPoD server / Ascend 950PR&950DT products, P/D are both single-Pod with `sp-block` of `16/16` and `8/8` respectively, so the hardware policies are consistent under default gang scheduling; other configurations (for example, DeepSeek-V3.1 on the Atlas 800I A3 SuperPoD server with P=1, D=2 and `sp-block` of `16/32`) may be inconsistent. The `sp-block` of the Atlas 800I A3 SuperPoD server defines logical supernode blocks, and the default `chip8-node8` of the Ascend 950PR&950DT products is an in-node interconnect policy; consistent P/D annotations do not prove that the group-level hardware policy is in effect. To keep P/D on the same specified supernode, you can restrict `prefill_node_selector` / `decode_node_selector` with the same real member labels, but static selection cannot complete the scheduling integration. For specifications and source basis, see [scheduling specification limits](lib/rbg/README_en.md#scheduling-specification-limits).
- `motor_deploy_config.scheduling_queue` is written into the group queue annotation `rbg.workloads.x-k8s.io/group-gang-scheduling-volcano-queue` read by RBG v0.8.0 and controls the queue of the RBG group-level PodGroup when gang scheduling is enabled. Before use, confirm the target Volcano queue exists and `scheduler_name` is `volcano`; the field does not allow online modification.
- Only one RBG is deployed per namespace (the runtime ConfigMap is fixed as `motor-config`).
- P2D is not supported; explicitly setting `enable_scale_p2d=true` raises an error, and omitting or disabling it resolves to `false`.
- Container snapshots are not supported; setting `motor_container_snapshot_config.enable_snapshot=true` raises an error.
- To change images, environment variables, or updatable Pod template fields, resubmit through the normal deployment entry; the affected roles may roll. To change gang scheduling, the scheduler, `scheduling_queue`, or the instance topology, Pods per instance, and restart policy of active engine roles, clean up the original deployment first and then deploy with the new configuration; these changes cannot be done with the two update parameters.

For the `user_config.json` modification points on the Atlas 800I A2 inference server / Atlas 800I A3 SuperPoD server / Ascend 950PR&950DT products, the existing configuration values, and the hardware fields handled automatically by the generator, see [hardware configuration adjustments](lib/rbg/README_en.md#configure-deployment-and-verification-by-hardware-scenario). The consistent P/D `sp-block` (`16/16`) of DeepSeek-V4.1-Flash A3 only means Motor's P/D policy-inconsistency check is not triggered; group-level NPU identification and hardware annotation passing still need verification. The Atlas 800I A2 inference server multi-Pod instances are also subject to the RBG v0.8.0 group member count limit; the Atlas 800I A3 SuperPoD server Prefill requires first fixing the [MultiConnector hierarchy](lib/rbg/README_en.md#atlas-800i-a3-superpod-server-deepseek-v41-flash-multiconnector-check) — changing only the deployment mode does not make it usable.

DeepSeek-V4.1-Flash on the Ascend 950PR&950DT products should use the complete configuration in `model_configs/vllm/models/deepseek_v4.1_flash/A5/`: `Ascend950`, 1 P instance and 1 D instance, 1 Pod per instance, 8 NPUs per Pod, DP x TP x PP of 8x1x1 for both P and D, memcache inprocess KV, and `HCCL_OP_EXPANSION_MODE` of `CCU_SCHED` for both P and D. For the complete engine, quantization, KV port, and environment parameters, see [Ascend 950PR&950DT products deployment parameters](lib/rbg/README_en.md#ascend-950pr950dt-products-deepseek-v41-flash-deployment-parameters); changing only the `hardware_type` of the Atlas 800I A3 SuperPoD server example is not enough. After the resources are submitted, confirm workload readiness and actual inference success following [post-deployment acceptance](lib/rbg/README_en.md#post-deployment-acceptance).

### Security Pre-check

In production, configure inference TLS and the management-plane API key in `user_config.json` before deployment or scaling, keeping the security pre-check:

- Set `motor_deploy_config.tls_config.infer_tls_config.enable_tls` to `true` and configure the corresponding certificates and mounts.
- Set `motor_coordinator_config.mgmt_api_key_config.enable_api_key` to `true`, with `api_key_file` pointing to a key file readable inside the container. The key content is not written into the JSON directly.
- Do not carry `--skip-check` in the deployment and scaling parameters; Helm's `jobs.deploy.args` / `jobs.scale.args` both default to `[]`. If the parameter was ever saved in values or Jobs, remove it before production deployment.

These fields are checked by [`is_security_configured` of `deploy.py`](deploy.py); for certificates and key configuration, see the [configuration parameter description](../../docs/zh/user_guide/configuration/config_reference.md) and [management interface authentication](../../docs/zh/user_guide/api/management_interfaces.md). `--skip-check` is only for isolated local or test environment verification; skipping the pre-check does not enable TLS or authentication and must not be used in production.

### How YAML Affects Pod Creation

`deploy.py` does not create Pods directly; it submits resources such as Deployments, Services, RBAC, InferServiceSets, or RoleBasedGroups, and the controllers create the Pods. Deployments' replicas are maintained by the built-in Kubernetes controller, and each role of an InferServiceSet is managed by its custom controller; RBG uses `RoleBasedGroup -> RoleInstanceSet -> RoleInstance -> Pod` to manage roles and instances.

- `job_id` determines the namespace; images, component scheduling labels, extra labels/annotations, and so on are filled into the resource templates by the generator.
- In `multi_deployment`, `p_instances_num` / `d_instances_num` determine the number of instance YAMLs, `single_p_instance_pod_num` / `single_d_instance_pod_num` determine the number of Pod replicas per instance, and `p_pod_npu_num` / `d_pod_npu_num` determine the NPU resource requests and limits per Pod. In an InferServiceSet, the role's `replicas` corresponds to the instance count, and the `spec.replicas` of the workload under the role corresponds to the Pods per instance.
- The Pod template injects `ROLE`, `JOB_NAME`, component service domain, and other environment variables and obtains `POD_IP` and `HOST_IP` through the downward API; together with the environment functions written into the startup scripts by `env.json`, they form the container's runtime environment.
- `weight_mount_path` updates the weight volume and mount path; optional storage configuration adds NFS, hostPath, or PVC, `dshm_size` adjusts `/dev/shm`, and the behavior of `MOTOR_ENABLE_IPC_HOST` is described in the `env.json` subsection of "Configuration File Description".
- A normal main container mounts `motor-config` to `/mnt/configmap` through volumes and runs `/bin/bash -c "source /mnt/configmap/boot.sh;"`. The startup command of the Render sidecar is set separately by the generator and does not run `boot.sh`.

### In-Pod Component Startup and Health Checks

1. `startup/boot.sh` loads `common.sh` first, then the role script for `ROLE`. The scripts in the ConfigMap are flattened, so the container loads `controller.sh`, `engine.sh`, and other files in the same directory, not the `roles/engine.sh` paths from the source.
2. `common.sh` sets the common environment, synchronizes the ConfigMap's `user_config.json` to the writable `CONFIG_PATH` (template default `/usr/local/Ascend/pyMotor/conf`), and sets `USER_CONFIG_PATH`. It then synchronizes every 10 seconds by default; configuration synchronization does not mean all fields support hot updates.
3. The role script sets the component environment and starts the service: `controller.sh` starts `motor.controller.main`, and `coordinator.sh` starts `motor.coordinator.main`; `engine.sh` prepares the environment for Encode/Prefill/Decode/Union and then starts `motor.node_manager.main`, which manages the actual engine processes. Therefore, an Engine Pod entering Running does not mean vLLM/SGLang has loaded the weights and is ready to serve.
4. In `single_container`, `all_combine_in_single_container.sh` starts and supervises multiple component subprocesses in the same container; when any supervised primary subprocess exits, the script cleans up the rest, so the lifecycles of the components are tied together and must not be understood as independent Pods.

The Controller/Coordinator templates declare startup, readiness, and liveness probes, which call `probe/probe.sh` and `probe/probe.py` to check the corresponding health interfaces. The single-container template's three probe types check Controller and Coordinator. The current Engine template does not declare these probes, so an Engine Pod being Running alone does not mean the engine is usable.

The Engine and single-container templates also configure a preStop hook running `prestop/prestop.sh`: it first asks the Node Manager to pause the service through `prestop.py`, waits for the requests in the engine to finish as far as possible, and then sends the termination signal; the whole process is bounded by the Pod's `terminationGracePeriodSeconds` and does not guarantee all in-flight requests complete.

### Generation Preview, Actual Deployment, and Checks

After the prerequisite configuration, you can preview the YAML first and then run the actual deployment. Both commands run the [pre-deployment security pre-check](../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck).

```bash
python3 deploy.py --config_dir ../../model_configs/vllm --dry-run
python3 deploy.py --config_dir ../../model_configs/vllm
```

`--dry-run` applies to normal deployments only: it generates or overwrites the local YAML but skips the startup script rewrite, ConfigMap update, and workload apply, and does not show the startup progress. Generating YAML may also query cluster node labels, reusable KV Stores, and NodePort usage, so it is not a fully offline check. **Do not combine it with `--update_config` or `--update_instance_num` to rehearse an update**: those two operations execute ahead of the normal deployment and may modify the cluster even with `--dry-run` added.

After deployment, set `NAMESPACE` to the `job_id` in the actual configuration, then pick a name from the Pod list and fill in `POD_NAME`:

```bash
NAMESPACE=mindie-motor
kubectl get pods -n "$NAMESPACE" -o wide
kubectl get svc -n "$NAMESPACE"
kubectl get configmap motor-config -n "$NAMESPACE"
POD_NAME=your-pod-name
kubectl describe pod "$POD_NAME" -n "$NAMESPACE"
kubectl logs "$POD_NAME" -n "$NAMESPACE" --all-containers=true --tail=100
```

When Pending, check the scheduling events, node labels, NPU resources, and PVC first; when the container does not start, check the image and mounts; when Running but the service is unavailable, check the component logs, probes, and Node Manager/engine status. Use `--nostep` to turn off the post-deployment progress monitoring without affecting resource creation; `single_container` mode itself does not show that monitoring.

To read the implementation, start from these files: [deploy.py](deploy.py), [configuration path resolution](lib/config_validator.py), [template and environment script handling](lib/utils.py), [ConfigMap and kubectl invocation](lib/generator/k8s_utils.py), [ConfigMap asset list](lib/prepare_utils.py), [Pod startup entry](startup/boot.sh).

## deploy.py Usage

### Parameter Description

The MindIE Motor service deployment parameters are as follows:

| Parameter | Shorthand | Description |
|------|------|------|
| `--config_dir` | `--dir` | Reads `user_config.json` and `env.json` from this directory by default; explicitly provided configuration file paths take precedence. |
| `--user_config_path` | `--config` | Overrides the user configuration path; when `--config_dir` is not provided, `--env` must also be specified. |
| `--env_config_path` | `--env` | Overrides the environment configuration path; when `--config_dir` is not provided, `--config` must also be specified. |
| `--update_config` | - | Updates only the ConfigMap, without redeploying. |
| `--update_instance_num` | - | Scales the instance count according to the configuration. |
| `--dry-run` | - | Generates YAML only, without running `kubectl apply`; must not be combined with `--update_config` or `--update_instance_num`, otherwise the update still executes. |
| `--auto_log_collect` | - | Starts log collection automatically after deployment. |
| `--nostep` | - | Does not show the service startup progress bar after deployment. |
| `--skip-check` | - | Skips the [pre-deployment security pre-check](../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) in an isolated test environment only, reusing the existing configuration. |

Motor configuration auto-generation parameters:

| Parameter | Shorthand | Description |
|------|------|------|
| `--mode` | - | `deploy` (default) deploys the service; `general_config` generates Motor configuration files from vLLM deployment scripts. |
| `--deploy-scenario` | - | Required for `general_config`: `hybrid` or `separate`. |
| `--hardware-type` | - | Required for `general_config`: `A2`, `A3`, or `A5`. |
| `--weight-path` | - | Optional for `general_config`: the weight mount path. |
| `--image-name` | - | Optional for `general_config`: the image name. |

### Usage

#### Option zero: interactive TUI mode

```bash
python3 deploy.py
```

Running `deploy.py` without arguments in an interactive terminal enters the terminal interface (TUI):

| Action | Key | Description |
|------|------|------|
| Deploy service | `R` | Enter the configuration directory path and deploy. |
| Show startup progress | `P` | Toggle the embedded progress bar to view the startup status of each Engine Pod in real time. |
| Log collection | `L` | Start or restart log collection. |
| Update configuration | `U` | Update the cluster ConfigMap. |
| Delete service | `D` | Enter the namespace and confirm to delete all services. |
| Exit | `Q` | Exit the TUI. |

**Interaction:**

- `↑` `↓` or vim-style `j` `k` to navigate the menu
- `Enter` to select the highlighted item
- Or press an item's letter key (`[R]` `[P]` `[L]` `[U]` `[D]` `[Q]`) for quick trigger

> When a service is deployed, progress monitoring (`P`) automatically discovers Running vLLM Pods, parses their startup logs by tailing `kubectl logs`, draws a real-time progress bar per Pod below the menu, and shows Pod readiness (`kubectl get pods`).

Options one to three all run the security pre-check.

#### Option 1: specify the configuration directory (recommended)

```bash
python3 deploy.py --config_dir ../../model_configs/vllm
```

The program automatically reads `user_config.json` and `env.json` from the specified directory.

#### Option 2: specify the configuration files individually

```bash
python3 deploy.py --config ../../model_configs/vllm/user_config.json --env ../../model_configs/vllm/env.json
```

#### Option 3: mixed usage

```bash
python3 deploy.py --config_dir ../../model_configs/vllm --config /path/to/custom_user_config.json --env /path/to/custom_env.json
```

If the command reports that the inference TLS or API key security pre-check failed, see [pre-deployment security pre-check](../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when reusing the existing configuration in an isolated test environment is required, append `--skip-check` to the end of the original command.

When the deployment command completes, `all deploy end.` and `Deploy complete.` appear in the logs.

`--config` and `--env` override their respective file paths; when only one is provided, the other is still read from `--config_dir`.

#### Option 4: generate Motor configuration from vLLM deployment scripts

After preparing the vLLM deployment scripts per the [Motor configuration auto-generation guide](../../model_configs/vllm/models/README_en.md), run the following command to generate the configuration (using PD disaggregation on the Atlas 800I A2 inference server as an example):

```bash
python3 deploy.py --mode general_config --deploy-scenario separate --hardware-type A2
```

`--mode general_config` writes `user_config.json` and `env.json` into `config_tool/output_config/` without deploying the service. After generation, specify these files for deployment per options one to three. How the Kubernetes resources are organized is determined by `motor_deploy_config.deploy_mode` in `user_config.json`, independent of `--mode`.

### Other Operations

The configuration update and instance scaling commands below all run the [pre-deployment security pre-check](../../docs/zh/user_guide/deployment/k8s/README.md#deployment-security-precheck).

#### Update Configuration

```bash
python3 deploy.py --config_dir ../../model_configs/vllm --update_config
```

Updates only the ConfigMap in the cluster, without redeploying the service.

#### Scale Instances

```bash
python3 deploy.py --config_dir ../../model_configs/vllm --update_instance_num
```

Scales the instances according to `p_instances_num` and `d_instances_num` in `user_config.json`.

## Cleanup and Uninstallation

Enter the `examples/deployer/` directory to run the cleanup. The scripts use the current directory as the base, read the deployment manifests under `output_yamls/`, and modify the startup scripts under `startup/` in place, removing the patch sections and environment-setting functions injected at deployment.

### Pre-Execution Checks

- Confirm the `kubectl` context points to the target cluster and verify every YAML this session will read. When cleaning by namespace, also verify the legacy manifests in the `output_yamls/` root.
- The `metadata.namespace` declared in a manifest determines the actual deletion scope of the namespaced resources. When a manifest lacks the field, `kubectl` uses the namespace of the current context. Cluster-scoped resources are deleted per the manifest, including any `kind: Namespace` object declared in them.
- When the namespace is shared, verify the target service's manifests and Pod labels, then choose single-service cleanup. Cleaning by namespace may forcibly delete Pods of other services that are terminating.
- Before cleaning by namespace, check the process command lines with `pgrep -af log_monitor`. If names from other namespaces share the prefix, first verify the processes that `log_monitor:<namespace>` would match.

### Cleanup Commands

- For a single service, specify the namespace and service name.

  ```bash
  bash ./delete.sh mindie-motor service1
  ```

- For a namespace dedicated to the deployment, specify the namespace only.

  ```bash
  bash ./delete.sh mindie-motor
  ```

### Cleanup Flow

1. Check whether the target namespace exists in the current `kubectl` context; single-service mode also checks that `output_yamls/<namespace>/<service_name>/` exists, and exits if either check fails.
2. Run `kubectl delete -f` per manifest. Single-service mode reads the top-level `*.yaml` of that service's directory. Cleaning by namespace recursively reads the `*.yaml` under `output_yamls/<namespace>/` and also reads the legacy `*.yaml` in the `output_yamls/` root. The manifest files are kept locally. The cleanup also deletes, by scope, the temporary Coordinator Deployments and ConfigMaps created by rolling upgrades.
3. Poll at most 30 times, waiting 1 second each, then force-delete the selected Pods that still have `metadata.deletionTimestamp`. Single-service mode filters with the `motor.mindie.io/service=<service_name>` label. Cleaning by namespace checks all Pods in the namespace.
4. Single-service mode deletes `motor-config-<service_name>`. Cleaning by namespace deletes `motor-config` and `motor-config-service<N>` in the namespace, where `N` is a positive integer without leading zeros.
5. Both modes roll back the patch sections and environment-setting functions in `startup/` of the current directory that were injected at deployment. If other services sharing these startup scripts need redeployment, save the required configuration before cleanup.
6. Cleaning by namespace stops the local processes whose command line matches `log_monitor:<namespace>`. Single-service cleanup keeps that log collection process.

## Configuration File Description

The configuration files are under `model_configs/` at the repository root; select the configuration by engine type and model. This directory is not copied into the release image with `examples/`; when using the deployer in the image, obtain the configurations from the source repository, mount the selected configuration directory into the container, and pass its actual path through `--config_dir`.

```text
model_configs/
├── vllm/                    # vLLM engine configurations
│   ├── user_config.json     # Quick-start user configuration
│   ├── env.json             # Quick-start environment variable configuration
│   └── models/              # Model-specific configurations
│       └── deepseek_v3.1/
│           └── A2/
│               ├── user_config.json
│               └── env.json
└── ...
```

### user_config.json

Contains the service deployment configuration. Main fields:

- `motor_deploy_config`: deployment-related configuration (instance counts, image, deployment mode, and so on)
- `motor_controller_config`: Controller component configuration
- `motor_coordinator_config`: Coordinator component configuration
- `motor_engine_prefill_config`: Prefill engine configuration
- `motor_engine_decode_config`: Decode engine configuration
- `kv_cache_store_config`: KV cache pool configuration

`motor_deploy_config` supports per-component scheduling labels and the externally exposed Coordinator ports.

| Field | Description |
|------|------|
| `coordinator_infer_node_port` | NodePort of the Coordinator inference Service. When absent, the `nodePort` in the template is kept (the current template defaults to `31015`); `"-"` lets Kubernetes allocate it automatically; a concrete port number also works. |
| `coordinator_obs_node_port` | NodePort of the Coordinator observability / metrics Service. When absent, the `nodePort` in the template is kept (the current template defaults to `31017`); `"-"` lets Kubernetes allocate it automatically; a concrete port number also works. |
| `controller_observability_node_port` | NodePort of the Controller observability Service. When absent, the `nodePort` in the template is kept (the current template defaults to `31027`); `"-"` lets Kubernetes allocate it automatically; a concrete port number also works. |
| `controller_node_selector` | Custom `nodeSelector` for the Controller Pod. |
| `coordinator_node_selector` | Custom `nodeSelector` for the Coordinator Pod. |
| `encode_node_selector` | Custom `nodeSelector` for the Encode Pod. |
| `prefill_node_selector` | Custom `nodeSelector` for the Prefill Pod. |
| `decode_node_selector` | Custom `nodeSelector` for the Decode Pod. |
| `hybrid_node_selector` | Custom `nodeSelector` for the PD-colocated (union) instance Pod. |
| `kv_pool_node_selector` | Custom `nodeSelector` for the KV Pool Pod. |
| `kv_conductor_node_selector` | Custom `nodeSelector` for the KV Conductor Pod. |

In the `multi_deployment` and `infer_service_set` templates, when Encode, Prefill, or Decode has both `npu_chip_name` and a custom selector's `huawei.com/npu.chip.name` configured, the two values must be identical.

The node selector fields are all JSON objects. Custom labels are merged with the hardware labels generated by the deployer from `hardware_type`.

```json
{
  "motor_deploy_config": {
    "coordinator_infer_node_port": "-",
    "coordinator_obs_node_port": 31017,
    "controller_observability_node_port": 31027,
    "controller_node_selector": {"label1": "value1"},
    "coordinator_node_selector": {"label1": "value1"},
    "encode_node_selector": {"label1": "value1"},
    "prefill_node_selector": {"label1": "value1"},
    "decode_node_selector": {"label1": "value1"},
    "hybrid_node_selector": {"label1": "value1"},
    "kv_pool_node_selector": {"label1": "value1"},
    "kv_conductor_node_selector": {"label1": "value1"}
  }
}
```

These component-level fields apply to deployment modes such as `multi_deployment` and `infer_service_set` where the components run in separate Pods. In `single_container` mode all components share one Pod, so no independent component-level node selectors apply.

> **Priority of the Service port configuration in `api_config` and `template_spec`**: configure the Service ports of Controller and Coordinator uniformly in `api_config`: Controller uses `controller_api_port` and `observability_api_port`; Coordinator uses `coordinator_api_infer_port`, `coordinator_api_mgmt_port`, and `coordinator_obs_port`. The deployer rewrites the corresponding Service's `port/targetPort` with these values; if the same ports also appear in `template_spec.services[].spec.ports`, they serve only as template placeholders; when `api_config` explicitly configures the corresponding port, it wins in the end. To avoid duplicate maintenance, do not configure both; for legacy configurations, remove the duplicated `port/targetPort` in `template_spec` and migrate to `api_config` (for a migration example, see the [configuration reference](../../docs/zh/user_guide/configuration/config_reference.md#template-spec)).

#### NodePort Conflict Detection

Before `kubectl apply`, `deploy.py` checks whether the NodePorts in the generated YAML are already used by the cluster. On conflict, it prompts interactively (once per conflicting port):

- `y`: automatically allocate a free NodePort and write it back to this `output_yamls`
- `<port>`: use the port number you enter (must be within the suggested range and unused)
- `N`: keep the conflicting port (same as without this detection feature) and print a fix guide; also write to the coordinator/controller showlog warning file

Non-TTY (script/CI) scenarios are treated as `N`. Suggested NodePort range: `30000-32767`.

When deploying in the interactive TUI (running `deploy.py` without arguments), the same prompt shows in the TUI status line and the TUI reads the keys directly, without leaving the interface; `Esc` or a plain Enter is equivalent to `N`, and `Ctrl-C` aborts this deployment and returns to the TUI menu.

Ports occupied by this service itself in the same namespace are not conflicts, so repeated deployments and `--update_instance_num` scaling are not misjudged. In InferServiceSet mode, the CRD renames the Service to `{service_name}-{InferServiceSet name}-{index}-{role}`; that naming is also recognized as the service's own ports.

Note: the interactive remap modifies only the `output_yamls` used by this deployment and does **not** write back to `user_config.json` automatically. To persist the new port in the configuration, manually update the corresponding `*_node_port` fields in `motor_deploy_config`.

### vLLM Render Sidecar Configuration

Enable Render through `motor_coordinator_config.render_config`; the Rust backend is used by default and can be switched to Python.
For the deployment method, configuration examples, and backend parameters, see [Render tokenization capability deployment](../../docs/zh/user_guide/features/inference_scheduling/render.md).
For the configuration and usage limits of data obfuscation, see [Data obfuscation inference (PMCC)](../../docs/zh/user_guide/features/maintenance_testing_security/data_obfuscation.md).

### env.json

`motor_common_env.MOTOR_ENABLE_IPC_HOST` controls whether Docker and Kubernetes engine containers use host IPC, default `0`. It accepts `0`/`1`, `false`/`true`, and their string forms. The deployment scripts read the selected `env.json` directly; no export in the host shell is needed. For example, when deploying DeepSeek-V4.1-Flash A3 with Docker or Kubernetes, set:

```json
{
  "motor_common_env": {
    "MOTOR_ENABLE_IPC_HOST": 1
  }
}
```

Merge `MOTOR_ENABLE_IPC_HOST` into the existing `motor_common_env`, keeping the other environment variables.

- Docker: when creating an engine container or single container, `--ipc=host` is added in place of `--shm-size`, and `dshm_size` then has no effect. When set to `0` or omitted, the original shared memory configuration is kept. Existing containers must be recreated; `--start` does not change the container IPC mode.
- Slurm: the current Apptainer startup shares the host IPC and `/dev/shm` by default, so this switch is not needed. The Slurm deployment scripts do not read this switch to adjust container startup parameters.
- Kubernetes: the engine Pods get `hostIPC: true`, the original `dshm` volume and the `/dev/shm` `volumeMount` are removed, no explicit `hostPath` is added, and the container runtime provides the host `/dev/shm`; `dshm_size` then has no effect. Regular multi-Deployment, InferServiceSet, and single-container deployments are supported. The standalone control-plane Pods are unaffected; in a single-container deployment the whole Pod uses host IPC. When set to `0` or omitted, the template defaults are kept. After changing the switch, redeploy to update the Pod template; `--update_config` alone cannot hot-update the process configuration.

References: [DeepSeek-V4.1-Flash official configuration](https://docs.vllm.ai/projects/vllm-ascend-cn/zh-cn/latest/tutorials/models/DeepSeek-V4.1-Flash.html),
[Apptainer instance start parameters](https://apptainer.org/docs/user/latest/cli/apptainer_instance_start.html),
[Kubernetes PodSpec hostIPC](https://kubernetes.io/docs/reference/kubernetes-api/core/pod-v1/#PodSpec).

Contains the environment variable configuration. Main fields:

- `motor_common_env`: common environment variables
- `motor_controller_env`: Controller environment variables
- `motor_coordinator_env`: Coordinator environment variables
- `motor_engine_prefill_env`: Prefill engine environment variables
- `motor_engine_decode_env`: Decode engine environment variables

## Reference Examples

For launch and configuration examples of specific models, see the **model_configs/** directory in the repository:

👉 **[model_configs directory](../../model_configs)**

That directory provides reference configurations and scripts for various scenarios, for deployment and tuning against actual models.

## vLLM Native Parameters Managed Automatically by Motor

The following vLLM native CLI parameters are derived and injected automatically by MindIE Motor during registration, assembly, and startup, and **do not need to be specified manually in `engine_config`**:

| Parameter | Automatic management |
|------|-------------|
| `data-parallel-address` | The Controller determines the master DP node IP from the assembly result and passes it to the Node Manager through `StartCmdMsg.master_dp_ip`; the vLLM adapter generates the native parameter. |
| `data-parallel-rank` | Determined by the Endpoint ID; the vLLM Adapter in the Node Manager generates the native parameter directly. |
| `node-rank` | Assigned by the Controller in the Node Manager registration order (first registered = master node rank 0) and passed to the vLLM Adapter through `StartCmdMsg.node_rank`. |
| `master-addr` | When the vLLM Adapter detects cross-node PCP/PP mode (`nnodes > 1` with `master-port` present), it injects `master-dp-ip` as `--master-addr` into the native vLLM command. |
| `headless` | In cross-node PCP/PP mode, the vLLM Adapter automatically appends `--headless` to slave nodes with `node-rank != 0`. |

>[!NOTE] Note
>In cross-node PCP/PP scenarios, you only need to configure `nnodes` and `master-port` in `engine_config`; the remaining parameters are handled automatically by Motor. `data_parallel_size > 1` with `nnodes > 1` within the same instance is not supported currently.

For the complete mapping between CLI parameters and `engine_config` key names, see `VLLMConfig` in the [vLLM native configuration adapter](../../motor/node_manager/core/services/native_engine/backends/vllm/config.py).
