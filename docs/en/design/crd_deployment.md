# CRD-Based Deployment Design Document (MindIE Motor)

## Background and Goals

This document explains the design and implementation of MindIE Motor's deployment based on the InferServiceSet CRD.

Goals:

- Support starting the Pods of roles such as Controller, Coordinator, Prefill, Decode (PD disaggregation), or union (PD colocation) uniformly through the **InferServiceSet CRD** (`mindcluster.huawei.com/v1`).
- Use `infer_service_init.yaml` as the init template, instantiated by deploy.py from `user_config.json` into the usable `infer_service.yaml`.
- Default to the InferServiceSet deployment; configuring `motor_deploy_config.deploy_mode` as `multi_deployment` in `user_config.json` switches back to the traditional multi-YAML Deployment approach. Scaling and ConfigMap refresh read the current deployment mode from the cluster ConfigMap.
- Under the CRD approach, scaling is done by regenerating and applying the InferServiceSet, with the CRD controller responsible for Pod creation and updates.

## Design Overview

### Deployment Modes

The deployment mode is determined by `motor_deploy_config.deploy_mode` in `user_config.json` (defaulting to `infer_service_set` when not configured). For scaling (`--update_instance_num`) and ConfigMap refresh (`--update_config`), the `deploy_mode` in the cluster ConfigMap's baseline prevails; if the field was changed in user_config and differs from the baseline, an error is raised — switching deployment modes in those scenarios is not allowed.

| Mode | motor_deploy_config.deploy_mode | Description |
|------|--------------------------------------|------|
| infer_service_set | `infer_service_set` (default, omittable) | Generates and applies only `infer_service.yaml`, containing RBAC + InferServiceSet; the CRD controller starts the Pods |
| multi_deployment | `multi_deployment` | Generates multiple standalone yamls — controller, coordinator, engine_*, kv_pool — applied separately |

### InferServiceSet Resource Composition

`infer_service_init.yaml` is a multi-document YAML, containing in order:

1. **ServiceAccount**: `mindie-motor-controller` (needed by the controller)
2. **ClusterRole**: `mindie-controller-role` (get/list/watch on configmaps/nodes)
3. **ClusterRoleBinding**: `mindie-controller-binding` (binding the above ServiceAccount and ClusterRole)
4. **InferServiceSet**: defines the workloads and services of the roles controller, coordinator, prefill, decode, union (PD colocation), and so on

### Instantiation Strategy

deploy.py's `generate_yaml_infer_service_set` instantiates the template from user_config, mainly filling in:

- **namespace**: taken from `motor_deploy_config.job_id`
- **replicas**: each role has two kinds of replicas
  - `role.replicas`: the instance count (controller/coordinator fixed at 1; prefill is `p_instances_num`; decode is `d_instances_num`; with PD colocation, union is `hybrid_instances_num` and prefill/decode are set to 0)
  - `role.spec.replicas`: the Pod count of each Deployment under multi_yaml (controller/coordinator 2 for active/standby; prefill is `single_p_instance_pod_num`; decode is `single_d_instance_pod_num`; union is `single_hybrid_instance_pod_num`)
- **image**: Controller / Coordinator / Prefill / Decode prefer the `image_name` in their own configurations; when unfilled, falls back to `motor_deploy_config.image_name`
- **InferServiceSet metadata.name**: used for prefill/decode's app label, container name, JOB_NAME base, and service domain construction
- **role.services**: no metadata added; the CRD controller creates the K8s Services per the naming rules
- **env**: ROLE, JOB_NAME, CONTROLLER_SERVICE, COORDINATOR_SERVICE, and so on
  - prefill/decode's **JOB_NAME**: deploy.py sets the initial value to `{namespace}-{InferServiceSet.metadata.name}`; after the Pod starts, the CRD injects `INFER_SERVICE_INDEX` and `INSTANCE_INDEX`, and boot.sh refreshes it to `{namespace}-{InferServiceSet_name}-{INFER_SERVICE_INDEX}-p/d{INSTANCE_INDEX}`
- **NPU resources**: configured per `p_pod_npu_num` and `d_pod_npu_num`
- **nodeSelector**: the Atlas 800I A2 inference server / Atlas 800I A3 SuperPoD server use `accelerator: huawei-Ascend910` + `accelerator-type` (the Atlas 800I A2 inference server and Atlas 800I A3 SuperPoD server share the same accelerator, so accelerator-type must distinguish them, with the value resolved from the cluster node labels); the Ascend 950PR&950DT products (`Ascend950`) use `accelerator: huawei-npu` without accelerator-type, optionally with `huawei.com/npu.chip.name`
- **RBAC**: the ServiceAccount's `metadata.namespace`, the ClusterRoleBinding's `metadata.namespace`, and `subjects[].namespace` are updated to the deployment namespace

### ConfigMap Strategy

infer_service_set and multi_deployment share the same ConfigMap logic: `create_motor_config_configmap` writes `user_config.json`, boot.sh, probes, and so on into the `motor-config` ConfigMap, for mounting by each Pod.

## Key Flows

### 1. First Deployment (infer_service_set mode)

1. Read `user_config.json`.
2. Generate `infer_service.yaml` from `infer_service_init.yaml` and user_config.
3. Within `exec_all_kubectl_multi`: create the ConfigMap `motor-config`, then run `kubectl apply` on `infer_service.yaml` (containing RBAC + InferServiceSet).
4. The CRD controller starts the role Pods from the InferServiceSet.

#### Flow diagram

```mermaid
flowchart TD
    A[Start] --> B[Read user_config.json]
    B --> C[Generate infer_service.yaml]
    C --> D[Create ConfigMap + kubectl apply infer_service.yaml]
    D --> E[CRD controller starts Pods]
    E --> F[End]
```

### 2. Scaling (--update_instance_num, infer_service_set mode)

1. Read the baseline from the cluster ConfigMap; an error is raised when it does not exist.
2. Validate that only instance counts changed; otherwise an error is raised.
3. Regenerate or update `infer_service.yaml` (PD disaggregation: the prefill/decode replicas; PD colocation: the union replicas).
4. Refresh the ConfigMap with the current input user_config.
5. Run `kubectl apply` on `infer_service.yaml`; the CRD controller scales the Pods per the new spec.

#### Flow diagram

```mermaid
flowchart TD
    A[Start] --> B[Get baseline from ConfigMap]
    B --> C{Only instance counts changed?}
    C -->|No| D[Error and exit]
    C -->|Yes| E[Regenerate infer_service.yaml]
    E --> F[Refresh ConfigMap]
    F --> G[kubectl apply infer_service.yaml]
    G --> H[CRD controller scales Pods]
    H --> I[End]
```

### 3. Deployment Mode and ConfigMap Validation

- On first deployment, the mode is read from `motor_deploy_config.deploy_mode` of `user_config.json` (defaulting to `infer_service_set`).
- On scaling, the current `deploy_mode` is read from the cluster ConfigMap's baseline, and scaling follows that mode without the user specifying it again.
- **Changing deploy_mode in update scenarios is prohibited**:
  - `--update_config`: explicitly validated; if `deploy_mode` in `user_config.json` differs from the cluster baseline, an error is raised, forbidding switching the deployment mode by refreshing the CM alone.
  - `--update_instance_num`: validated by `validate_only_instance_changed`; only `p_instances_num`, `d_instances_num`, and `hybrid_instances_num` may change, and changing `deploy_mode` creates a config-versus-baseline difference that errors out.

## Scenarios

### Environment and Prerequisites

- A usable `user_config.json` (with valid `p_instances_num`, `d_instances_num`, and so on).
- The cluster has the MindCluster infer-operator installed.
- The infer_service templates under `examples/deployer/yaml_template/` exist and are well-formed.

### Application Scenarios

When running the `deploy.py` verification commands in the table below, also pass `--config_dir` to specify the configuration directory, and prepare the security configuration per the [pre-deployment security pre-check](../../zh/user_guide/deployment/k8s/README.md#deployment-security-precheck).

| Scenario | Steps | Expected |
|------|------|------|
| First deployment (infer_service_set) | Leave `motor_deploy_config` unconfigured or set `"deploy_mode": "infer_service_set"`, and run `python3 deploy.py` | Success; `output/deployment/infer_service.yaml` generated; RBAC and InferServiceSet applied; ConfigMap motor-config exists; the CRD controller starts controller/coordinator/prefill/decode Pods; the service infers normally |
| First deployment (multi_deployment) | Set `"deploy_mode": "multi_deployment"` in `motor_deploy_config`, and run `python3 deploy.py` | Success; multiple yamls — controller, coordinator, engine_*, kv_pool — generated; applied separately; each Deployment starts its Pods; the service infers normally |
| infer_service_set scale-out | Increase `p_instances_num` or `d_instances_num`, and run `python3 deploy.py --update_instance_num` | Success; infer_service.yaml regenerated; after apply, the CRD controller expands the prefill/decode Pods |
| infer_service_set scale-in | Decrease the instance count, and run `python3 deploy.py --update_instance_num` | Success; the replicas in the InferServiceSet decrease; after apply, the CRD controller reclaims the excess Pods |
| PD-colocation CRD scale-out | Increase `hybrid_instances_num`, and run `python3 deploy.py --update_instance_num` | Success; union `role.replicas` increases; after apply, the CRD controller expands the union Pods |
| PD-colocation CRD scale-in | Decrease `hybrid_instances_num`, and run `python3 deploy.py --update_instance_num` | Success; union replicas decrease; the CRD controller reclaims the excess union Pods |
| No infer_service_init | Delete or move infer_service_init.yaml, and run an infer_service_set mode deployment | Error: InferServiceSet init yaml not found |
| Changing deploy_mode then refreshing the CM only | After a first infer_service_set deployment, change `deploy_mode` in user_config to `multi_deployment` and run `--update_config` | Error: deploy_mode cannot be changed by refreshing the ConfigMap; redeployment is required |
| Changing deploy_mode then scaling | After a first infer_service_set deployment, change `deploy_mode` in user_config to `multi_deployment` and run `--update_instance_num` | Error: only p_instances_num/d_instances_num may change; a deploy_mode change is invalid |

## Comparison with multi_deployment Mode

| Dimension | infer_service_set mode | multi_deployment mode |
|------|----------|-----------------|
| Output files | A single infer_service.yaml (containing RBAC + InferServiceSet) | Multiple: controller, coordinator, engine_p0-pn, engine_d0-dn, kv_pool |
| Applied objects | RBAC + InferServiceSet | Each Deployment, Service, RBAC, etc. |
| Pod creator | CRD controller | kubectl apply creates the Deployments directly |
| Scaling | Update the replicas (instance counts) of each prefill/decode role within the InferServiceSet and apply | Apply/delete the added/removed engine yamls |
| Prerequisite | The cluster needs the MindCluster infer-operator installed | No infer-operator dependency |
