# RBG Deployment Template and Configuration Guide

This document applies to Motor builds containing the RBG adaptation implementation (the deployer image must be built from the same code), for deployment and O&M personnel who need to deploy Motor in RBG form (`deploy_mode: rbg`) on a Kubernetes + Ascend NPU cluster: for the first deployment, follow the sections in order to complete the prerequisite installation, configuration, deployment, and acceptance; after a successful deployment, use this document for routine operations (scaling, configuration updates, and cleanup). For the overall execution order, see the [deployment process overview](#deployment-process-overview). In this document, A2, A3, and A5 refer to the Atlas 800I A2 inference server (`hardware_type` `800I_A2`, reference configuration directory `A2`), the Atlas 800I A3 SuperPoD server (`800I_A3`, directory `A3`), and the Ascend 950PR&950DT products (`Ascend950`, directory `A5`) respectively.

The RBG deployment orchestrates Motor's Controller, Coordinator, and inference roles such as Prefill and Decode as a whole, with the RBG controller managing the scheduling, creation, and lifecycle of the role instances uniformly. Main features:

| Feature | Description |
|------|------|
| Multiple deployment forms | Supports PD disaggregation (`prefill` / `decode`), PD colocation (`union`), multimodal encoding (`encode`), and optional roles such as KV Store, KV Conductor, and MF Store (SGLang); for role descriptions, see [Roles in the Template](#roles-in-the-template) |
| Group-level scheduling | Volcano group-level gang scheduling is enabled by default; with gang scheduling off, each Pod is scheduled independently; see [RBG_config fields](#rbg_config-fields) |
| Instance fault rebuild | `restart_policy_by_role` configures whether the whole instance is rebuilt when a Pod restarts, choosing between `RecreateRoleInstanceOnPodRestart` and `None` |
| Scaling | Supports manual scaling and HPA automatic scaling, and cross-role coordinated scaling and rolling updates through `rbg_config.coordinated_policy`; see [Scaling](#scaling) |
| Multi-node multi-card | Supports multiple Pods per instance, and organizing instances with `leaderWorkerPattern` |
| Post-deployment operations | Supports runtime configuration hot updates and cleanup; see [Configuration Update and Cleanup](#configuration-update-and-cleanup) |

The RBG deployment does not support P2D or container snapshots; for the full limitations, see [Supported Scope](#supported-scope) and [Scheduling Specification Limits](#scheduling-specification-limits).

## Software Version Dependencies

| Software | Version requirement | Notes |
|------|----------|------|
| Motor | Contains the RBG adaptation implementation | The deployer image must be built from the same code |
| RBG | v0.8.0 | Provides RoleBasedGroup and other CRDs and the controller; for installation, see [Prerequisite Component Installation](#prerequisite-component-installation) |
| Kubernetes | 1.28 or later | Runtime requirement of RBG v0.8.0 |
| Volcano | The MindCluster bundled version | Used by default gang scheduling; the Ascend NPU scenario requires MindCluster's Ascend-volcano-plugin |
| Helm | 3.x | Required when installing RBG with Helm or deploying Motor with Helm |
| kubectl | Can access the target cluster | Prerequisite component installation, verification, and deployment |
| git | Can clone repositories | To obtain the RBG source; use the RBG release package when git is unavailable |
| Python | 3.11 or later | Required to run `deploy.py` directly, with the dependencies in `examples/deployer/requirements.txt` installed |
| Docker | No specific version requirement | Building the deployer image; importing offline images |

> [!NOTE] Note
> The Ascend Volcano scheduling policy was verified against the mind-cluster v26.2.0 source; the Volcano image tag follows the MindCluster bundled version (the example is `v1.9.0`, and Ascend image tags look like `v1.9.0-v26.x.x`). The default names of the images are listed in [Image Preparation](#image-preparation).

## Deployment Process Overview

For the first deployment, follow the steps below in order; see the corresponding sections for the specific operations of each step. For scaling after the deployment, see [Scaling](#scaling); for configuration updates, cleanup, and frequently asked questions, see the [Appendix](#appendix).

1. Verify the environment, tools, and images; see [Prerequisites](#prerequisites).
2. Install Volcano and the RBG v0.8.0 controller and CRDs, and verify the installation; see [Prerequisite Component Installation](#prerequisite-component-installation).
3. Prepare the configuration for your hardware (A2, A3, or A5): the steps to copy the reference configuration and set `deploy_mode` and `rbg_config` are in [Common Configuration](#common-configuration), and the differences in hardware values, engine parameters, and scheduling annotations are in [Reference Configuration Differences Among the Three Hardware Types](#reference-configuration-differences-among-the-three-hardware-types) and the configuration sections for each scenario ([A2 Configuration](#a2-configuration), [A3 Configuration](#a3-configuration), [A5 Configuration](#a5-configuration)).
4. Create the business namespace, preview first, then deploy; see [A2 Deployment](#deployment).
5. Accept item by item: confirm the scheduling result is as expected, the workloads are ready, and actual inference requests are sent; see [Post-Deployment Acceptance](#post-deployment-acceptance).

The resources created after the deployment are listed in [Deployment Resources](#deployment-resources).

## Roles in the Template

`rbg_template.yaml` always contains 9 roles; disabled roles remain in the template with `replicas` set to 0.

| Role | Purpose | Default instance pattern |
|------|------|--------------|
| `controller` | Instance lifecycle management | `standalonePattern` |
| `coordinator` | Request scheduling, inference entry, observability entry | `standalonePattern` |
| `prefill` / `decode` | Engine roles for PD disaggregation | `customComponentsPattern` (`size` determined by the instance Pod count) |
| `encode` | Multimodal encoding (optional) | `customComponentsPattern` |
| `union` | PD colocation (optional) | `customComponentsPattern` |
| `kv-store` | KV Store (optional) | `standalonePattern` |
| `kv-conductor` | KV affinity (optional) | `standalonePattern` |
| `mf-store` | SGLang MF Store (optional) | `standalonePattern` |

Instance patterns and the corresponding configuration fields:

- The Pods per instance of the default engine template are written into `customComponentsPattern.components[0].size`, with the configuration fields `single_p_instance_pod_num`, `single_d_instance_pod_num`, `single_e_instance_pod_num`, and `single_hybrid_instance_pod_num`.
- Engine roles also support `leaderWorkerPattern` in the template; the Pods per instance are then written into its `size`, which includes the leader.

Naming rules:

- The default engine Pod name is `{rbg_name}-{role}-{instance index}-engine-{Pod index}`.
- The `leaderWorkerPattern` Pod name is `{rbg_name}-{role}-{instance index}-{Pod index}`.
- The business Service is named `{template name}-{logical_service_name}-0-{role}` (`mf-store` is an exception, keeping the template name), for example `mindie-motor-coordinator-obs-vllm-0-coordinator`.

## Deployment Resources

After the deployment, the RBG controller creates resources level by level: `RoleBasedGroup -> RoleInstanceSet -> RoleInstance -> Pod`. Taking the RBG name `vllm`, 2 Prefill instances with 1 Pod each, and the namespace `mindie` as an example, the deployment produces the following resources:

| Resource | API version | Example name | Created by | Purpose |
|------|----------|----------|--------|------|
| RoleBasedGroup | `workloads.x-k8s.io/v1alpha2` | `vllm` | deploy.py | The entry of the whole service group, defining all roles |
| CoordinatedPolicy | `workloads.x-k8s.io/v1alpha2` | `vllm` | deploy.py | Cross-role coordinated scaling and rolling update policies |
| RoleBasedGroupScalingAdapter | `workloads.x-k8s.io/v1alpha2` | `vllm-prefill`, `vllm-decode` | RBG controller | Created for roles when HPA is enabled, providing the instance-count scaling interface |
| HorizontalPodAutoscaler | `autoscaling/v2` | `vllm-prefill-hpa`, `vllm-decode-hpa` | deploy.py | Created when `scaling_policy` is configured |
| RoleInstanceSet | `workloads.x-k8s.io/v1alpha2` | `vllm-prefill` | RBG controller | Manages all instances of a role; the role's `replicas` takes effect here |
| RoleInstance | `workloads.x-k8s.io/v1alpha2` | `vllm-prefill-0`, `vllm-prefill-1` | RBG controller | One complete instance; the linked instance rebuild of `restart_policy_by_role` uses it as the unit |
| Pod | `v1` | `vllm-prefill-0-engine-0`, `vllm-prefill-1-engine-0` | RBG controller | One Pod of an instance |
| PodGroup | `scheduling.volcano.sh/v1beta1` | `vllm` | RBG controller | Created when gang scheduling is enabled, for group-level gang scheduling |
| Service (business) | `v1` | `mindie-motor-coordinator-infer-vllm-0-coordinator`, etc. | deploy.py | Provides the external inference, management, and observability entries |
| Service (native headless) | `v1` | `s-vllm-prefill` | RBG controller | Lets Pods of the same role reach each other by domain name |
| ConfigMap | `v1` | `motor-config` | deploy.py | Runtime configuration, containing `user_config.json`, `env.json`, and the startup scripts |
| ServiceAccount | `v1` | `mindie-motor-controller` | deploy.py | The account used by the runtime components |
| ClusterRole | `rbac.authorization.k8s.io/v1` | `mindie-controller-role-<namespace>-<rbg_name>` | deploy.py | Runtime permissions |
| ClusterRoleBinding | `rbac.authorization.k8s.io/v1` | `mindie-controller-binding-<namespace>-<rbg_name>` | deploy.py | Binds the runtime ClusterRole |
| PersistentVolumeClaim | `v1` | Created as needed | deploy.py | Created when data volumes are configured; kept during cleanup |

Adapters and HPAs are not created when HPA is not enabled, PodGroups are not created when gang scheduling is off, and PVCs are not created when no data volume is configured.

When an instance has more than one Pod, there are multiple Pods under the same RoleInstance, for example `vllm-prefill-0-engine-0` and `vllm-prefill-0-engine-1`.

The Pods created by the RBG controller and the business Services submitted by `deploy.py` both carry the two labels `rbg.workloads.x-k8s.io/group-name: <rbg_name>` and `rbg.workloads.x-k8s.io/role-name: <role name>`, which can list the whole group of resources:

```bash
kubectl get pods -n mindie -l "rbg.workloads.x-k8s.io/group-name=vllm" -o wide
kubectl get roleinstancesets,roleinstances -n mindie
kubectl get svc -n mindie -l "rbg.workloads.x-k8s.io/group-name=vllm"
```

> [!NOTE] Note
> The native headless Services are created and managed by the RBG controller and deleted together with the RBG during cleanup; do not delete or modify them manually. Business Services must also not be named `s-{rbg_name}-{role name}` or `{rbg_name}-{role name}`, otherwise `deploy.py` reports `Business Service conflicts with a native RBG headless Service` and refuses to deploy.

## Prerequisites

### Environment and Tools

| Item | Requirement |
|------|------|
| Kubernetes | Version 1.28 or later, as required by RBG v0.8.0; per the RBG Chart defaults, the controller runs 2 replicas, each requesting 100m CPU and 256Mi memory (limits 1 CPU, 1536Mi), and the cluster needs schedulable nodes |
| kubectl | Can connect to the target cluster. The deployer image has kubectl built in; when deploying through Helm or a Kubernetes Job, the management node does not need to install it separately for `deploy.py` |
| Helm 3 | Required to install RBG with Helm or to deploy Motor with Helm |
| git or an offline installation package | Clone the RBG source when git is available; use the RBG release package `rbgs-<version>.tgz` when git is not |
| Docker | Building the deployer image; importing offline images |
| Python | Required to run `deploy.py` directly, version 3.11 or later, with the dependencies in `examples/deployer/requirements.txt` installed |

### Image Preparation

| Image | Default name and tag |
|------|----------------|
| Volcano | `volcanosh/vc-controller-manager`, `volcanosh/vc-scheduler`; the tag follows the MindCluster bundled version (the example is `v1.9.0`, and Ascend image tags look like `v1.9.0-v26.x.x`) |
| RBG controller | `rolebasedgroup/rbgs-controller:v0.8.0-16705159` (Docker Hub) |
| CRD Upgrader | `rolebasedgroup/rbgs-upgrade-crd:v0.8.0-16705159` (Docker Hub) |
| deployer | `mindie-motor-deployer:latest` (the default of the repository manifest; an explicit tag is recommended) |

## Prerequisite Component Installation

Motor's `deploy_mode: rbg` depends on the RBG v0.8.0 controller, the supporting CRDs, and Volcano. Motor's deployment Chart and `deploy.py` do not install these components; they must be completed separately before deploying Motor. Before starting, complete the environment and image checks in [Prerequisites](#prerequisites). Unless otherwise stated, the following commands are run as root on a Kubernetes management node, with a kubeconfig that has cluster administrator privileges.

### Install Volcano

For the Ascend NPU scenario, the Volcano package provided by MindCluster (containing `vc-scheduler`, `vc-controller-manager`, and the Ascend-volcano-plugin) is recommended. For the complete steps, see the [MindCluster Volcano installation guide](https://gitcode.com/Ascend/mind-cluster/blob/master/docs/zh/scheduling/05_developer_guide/00_installation_deployment/00_manual_installation/05_volcano.md); the [environment preparation](../../../../docs/zh/user_guide/environment_preparation.md) in this repository references the same section.
The following is the minimal flow; the Volcano version and image tags follow the MindCluster bundled version (the example is `v1.9.0`, and Ascend image tags look like `v1.9.0-v26.x.x`).

1. Log in to the Kubernetes management node as root and run the following command to confirm the Volcano images and version:

    ```bash
    docker images | grep volcanosh
    # When the node container runtime is containerd, use: crictl images | grep volcanosh
    ```

    Expected output (example; the tag follows the actual bundled version):

    ```text
    volcanosh/vc-controller-manager      v1.9.0              84c73128cc55        3 days ago          44.5MB
    volcanosh/vc-scheduler               v1.9.0              e90c114c75b1        3 days ago          188MB
    ```

    Success criteria: both the `vc-controller-manager` and `vc-scheduler` images exist. When there is no output, build or import the images per the "prepare images" section of the MindCluster guide, then confirm again.

2. Copy `volcano-v{version}.yaml` from the `v{version}` directory of the extracted Volcano package to any directory on the management node.

3. For a single-node setup or when ClusterD is not installed, modify `volcano-v{version}.yaml`: in the `init-params` arguments of `volcano-scheduler.conf`, set `useClusterInfoManager` to `"false"`, keeping the other arguments unchanged. Multi-node clusters with ClusterD installed can skip this step.

    ```yaml
        data:
          volcano-scheduler.conf: |
            ...
            configurations:
              - name: init-params
                arguments: {..., "useClusterInfoManager": "false", ...}
    ```

    > [!WARNING] Note
    > `useClusterInfoManager` defaults to `true`, meaning Volcano reads the ConfigMap reported by ClusterD. When ClusterD is not installed, it must be changed to `false`, otherwise Volcano cannot schedule tasks normally. The MindCluster documentation notes that later versions will no longer support the Ascend Device Plugin and NodeD reporting that `false` relies on; for long-term clusters, installing ClusterD and keeping the default is recommended.

4. On the management node, enter the directory containing the YAML and run the following command to start Volcano (the duration depends on image pulls):

    ```bash
    kubectl apply -f volcano-v{version}.yaml
    ```

    Expected output (excerpt):

    ```text
    namespace/volcano-system created
    configmap/volcano-scheduler-configmap created
    deployment.apps/volcano-scheduler created
    deployment.apps/volcano-controllers created
    customresourcedefinition.apiextensions.k8s.io/podgroups.scheduling.volcano.sh created
    customresourcedefinition.apiextensions.k8s.io/queues.scheduling.volcano.sh created
    ```

    Success criteria: the command exits with code 0, the output contains `deployment.apps/volcano-scheduler`, `deployment.apps/volcano-controllers`, and the CRDs for PodGroup and Queue, and there is no `error`.
    When rerun, the resources show as `configured` or `unchanged`.

5. On the management node, run the following command to confirm the component status:

    ```bash
    kubectl get pods -n volcano-system
    ```

    Expected output:

    ```text
    NAME                                       READY   STATUS    RESTARTS   AGE
    volcano-controllers-<template hash>-<random suffix>   1/1     Running   0          1m
    volcano-scheduler-<template hash>-<random suffix>     1/1     Running   0          1m
    ```

    Success criteria: the Pods of both `volcano-controllers` and `volcano-scheduler` are `1/1 Running`. The duration depends on image pulls; with images already imported to the node, it usually takes about 1 minute. If a Pod is in `CrashLoopBackOff`, or `volcano-scheduler` is `Running` but scheduling is abnormal, refer to MindCluster's [after manually installing Volcano, Pod status: CrashLoopBackOff](https://gitcode.com/Ascend/mind-cluster/issues/347) and [Volcano components abnormal, log shows Failed to get plugin](https://gitcode.com/Ascend/mind-cluster/issues/348) for troubleshooting.

6. On the management node, run the following command to confirm the Volcano queue exists:

    ```bash
    kubectl get queues.scheduling.volcano.sh
    ```

    Success criteria: the output contains the queue name specified by `motor_deploy_config.scheduling_queue` (the example is `default`).
    When the queue does not exist, have the cluster administrator create a Queue with the same name per the official Volcano documentation before deploying Motor.

Non-Ascend-NPU scenarios can also install with the official open-source Volcano Helm Chart, with the exact commands per the official open-source Volcano documentation; Ascend NPU scheduling requires MindCluster's Ascend-volcano-plugin, and replacing it directly with the open-source Chart is not recommended.

### Install RBG v0.8.0

Requires Kubernetes 1.28 or later, with [Install Volcano](#install-volcano) completed; Helm 3 is additionally required for the Helm installation.
The following commands run on the Kubernetes management node, with all paths as absolute paths or release package file names, without changing the current directory.

> [!IMPORTANT] Important
> Both a Helm installation and a kubectl manifest installation are provided below; choose either one, and do not run both on the same cluster: both create the `rbgs-controller-manager` in `rbgs-system`, and mixing them overwrites each other. The installation commands given in other documents of this repository (such as `examples/deployer/README.md` and the cloud-native deployment description) are the same as the Helm method in this section; running any one set is enough.

**Prepare the installation materials (either option).**

Option 1, when the management node can access GitHub, clone the RBG v0.8.0 source. Replace `RBG_SOURCE_DIR` with an absolute directory that does not exist yet:

```bash
RBG_SOURCE_DIR=/tmp/rbg-v0.8.0
git clone --branch v0.8.0 --single-branch https://github.com/sgl-project/rbg.git "$RBG_SOURCE_DIR"
git -C "$RBG_SOURCE_DIR" describe --tags --exact-match
```

Expected output: the last command outputs `v0.8.0`. Success criteria: the clone command exits with code 0 and the version check outputs `v0.8.0`.
The duration depends on the network.

Option 2, when the management node has no git or cannot access GitHub, use the RBG release package. The package URL format is
`https://github.com/sgl-project/rbg/releases/download/v<version>/rbgs-<version>.tgz`; v0.8.0 corresponds to
`https://github.com/sgl-project/rbg/releases/download/v0.8.0/rbgs-0.8.0.tgz`. Download it on an internet-connected machine, copy it to the management node, and confirm the package there:

```bash
helm show chart ./rbgs-0.8.0.tgz
```

The expected output contains:

```text
name: rbgs
version: 0.8.0
appVersion: "0.8.0-16705159"
```

> [!NOTE] Note
> The release package contains only the Helm Chart, suitable for the Helm installation below; the kubectl manifest installation requires `deploy/kubectl/manifests.yaml` from the source directory. When the management node can access GitHub, the Chart path in the Helm command can also be replaced directly with the package URL.

**Prepare images (offline environments).** The RBG Chart pulls the controller image
`rolebasedgroup/rbgs-controller:v0.8.0-16705159` and the CRD Upgrader image
`rolebasedgroup/rbgs-upgrade-crd:v0.8.0-16705159` from Docker Hub by default. In offline environments, import the images per [Image Preparation](#image-preparation) or push them to a private registry; when the private registry requires authentication, use `--set global.imagePullSecrets[0].name=<Secret name>` to specify the pull secret (the parameter applies to both the controller Deployment and the CRD Upgrader Job). The referenced Secret must be in the `rbgs-system` namespace: run `kubectl create namespace rbgs-system` and create the Secret in it first, then run the installation command (`--create-namespace` has no effect on an existing namespace).

Then choose the Helm or kubectl installation. Prefer Helm in production to avoid manual patches being overwritten during upgrades.

**Install with Helm.**

1. On the management node, run the following command to install RBG. `RBG_CHART` points to the Chart directory in the source or the release package file;
   `--wait` waits up to 5 minutes by default, and the duration depends on image pulls:

    ```bash
    # Either option: the source method (option 1) uses the following line
    RBG_CHART="$RBG_SOURCE_DIR/deploy/helm/rbgs"
    # The release package method (option 2) uses the following line instead, and comments out the previous one
    # RBG_CHART=./rbgs-0.8.0.tgz
    helm upgrade --install rbgs "$RBG_CHART" \
      --create-namespace \
      --namespace rbgs-system \
      --set controller.features.gangScheduling.schedulerName=volcano \
      --wait
    ```

    Expected output (key fields):

    ```text
    NAME: rbgs
    NAMESPACE: rbgs-system
    STATUS: deployed
    REVISION: 1
    ```

    Success criteria: `STATUS` is `deployed` and the command returns normally. When the same command is rerun, `REVISION` increments and
    `STATUS` stays `deployed`.

2. When using a private registry, append the following parameters to the command above to point both images at the private registry:

    ```bash
      --set controller.image.repository=<private registry address>/rbgs-controller \
      --set controller.image.tag=v0.8.0-16705159 \
      --set crdUpgrade.image.repository=<private registry address>/rbgs-upgrade-crd \
      --set crdUpgrade.image.tag=v0.8.0-16705159
    ```

    Success criteria: same as the previous step. After installation, `helm get values rbgs -n rbgs-system` shows
    `schedulerName: volcano` and the `repository` and `tag` of both images matching the parameters you filled in.

The RBG Chart's `controller.features.gangScheduling.schedulerName` defaults to `scheduler-plugins`;
when using Volcano, it must be set to `volcano` explicitly. The Chart enables the CRD Upgrader Job by default
(`rbgs-crds-upgrade-080-16705159`), which runs before installation and upgrades and installs the supporting CRDs;
Helm deletes the Job automatically after it succeeds.

**Install with the kubectl manifest (alternative).**

1. On the management node, run the following command to apply the manifest. The manifest contains large CRDs, so use `--server-side` per the upstream guidance:

    ```bash
    kubectl apply --server-side -f "$RBG_SOURCE_DIR/deploy/kubectl/manifests.yaml"
    ```

    Expected output: every line looks like `<resource>/<name> serverside-applied`, including `namespace/rbgs-system`,
    the CRDs of the `workloads.x-k8s.io` group, and `deployment.apps/rbgs-controller-manager`, with no `error`.
    In offline environments, change the controller image in the manifest to the private registry address before running.

2. The kubectl manifest uses `scheduler-plugins` by default; run the following command to add the Volcano parameter:

    ```bash
    kubectl -n rbgs-system patch deploy rbgs-controller-manager --type=json \
      -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--scheduler-name=volcano"}]'
    ```

    Expected output:

    ```text
    deployment.apps/rbgs-controller-manager patched
    ```

    > [!WARNING] Note
    > The patch is an append operation; rerunning it appends `--scheduler-name=volcano` again. Before rerunning, confirm with `kubectl -n rbgs-system get deploy rbgs-controller-manager -o jsonpath='{.spec.template.spec.containers[0].args}'` that the parameter does not exist yet.

3. On the management node, run the following command to wait for the controller to become available (up to 5 minutes, depending on image pulls):

    ```bash
    kubectl wait deploy/rbgs-controller-manager -n rbgs-system \
      --for=condition=available --timeout=5m
    ```

    Expected output:

    ```text
    deployment.apps/rbgs-controller-manager condition met
    ```

    An `error: timed out waiting for the condition on deployments/rbgs-controller-manager` output means a timeout; handle it per [Installation Failure Troubleshooting](#installation-failure-troubleshooting).

### Verify the Installation

Run the following commands as root on the Kubernetes management node; deploy Motor only after all of them pass.

1. Run the following commands to confirm the RBG controller Deployment and Pods are normal:

    ```bash
    kubectl -n rbgs-system get deploy rbgs-controller-manager
    kubectl -n rbgs-system get pods -l control-plane=rbgs-controller
    ```

    Expected output:

    ```text
    NAME                     READY   UP-TO-DATE   AVAILABLE   AGE
    rbgs-controller-manager  2/2     2            2           10m

    NAME                                           READY   STATUS    RESTARTS   AGE
    rbgs-controller-manager-<template hash>-<random suffix>   1/1     Running   0          10m
    rbgs-controller-manager-<template hash>-<random suffix>   1/1     Running   0          10m
    ```

    Success criteria: the Deployment's `READY` and `AVAILABLE` equal the replica count (both installation methods default to 2 replicas), and all Pods are `Running` with `READY` `1/1`.

2. Run the following command to confirm the controller uses volcano:

    ```bash
    kubectl -n rbgs-system get deploy rbgs-controller-manager \
      -o jsonpath='{.spec.template.spec.containers[0].args}'
    ```

    Expected output: the argument list contains `"--scheduler-name=volcano"`. The output after installing with the kubectl manifest and patching is:

    ```text
    ["--metrics-bind-address=:8443","--leader-elect","--health-probe-bind-address=:8081","--scheduler-name=volcano"]
    ```

    With the Helm installation, the output also contains the tuning parameters appended by the Chart, with `--scheduler-name=volcano` after `--kube-api-burst=30`:

    ```text
    ["--metrics-bind-address=:8443","--leader-elect","--health-probe-bind-address=:8081","--max-concurrent-reconciles=10","--kube-api-qps=20","--kube-api-burst=30","--scheduler-name=volcano","--enable-deprecated-workload-types=true"]
    ```

    Success criteria: the output contains `--scheduler-name=volcano`. When the parameter is missing, rerun the Helm installation command or the JSON patch per [Install RBG v0.8.0](#install-rbg-v080).

3. Run the following commands to confirm the CRDs are installed:

    ```bash
    kubectl get crd | grep workloads.x-k8s.io
    kubectl api-resources | grep workloads.x-k8s.io
    ```

    Success criteria: the first command's output contains the following 5 CRDs; with the Helm installation there are 10 lines in total, and with the kubectl manifest installation 8 lines, the missing two being `instances` and `instancesets` (the kubectl manifest `deploy/kubectl/manifests.yaml` does not include them, and Motor's deployment flow does not use them either). The second command's output contains at least the following CRDs (the ones checked by Motor's deployment flow):

    - `rolebasedgroups.workloads.x-k8s.io`
    - `coordinatedpolicies.workloads.x-k8s.io`
    - `roleinstancesets.workloads.x-k8s.io`
    - `roleinstances.workloads.x-k8s.io`
    - `rolebasedgroupscalingadapters.workloads.x-k8s.io`

    The remaining CRDs are `clusterengineruntimeprofiles`, `rolebasedgroupsets`, and `rolebasedgroupwarmups` (installed by both methods), plus `instances` and `instancesets` (Helm only), all ending with `.workloads.x-k8s.io`.

4. Run the following command to confirm the 5 CRDs checked by Motor all serve the `v1alpha2` version:

    ```bash
    for r in rolebasedgroups coordinatedpolicies roleinstancesets roleinstances rolebasedgroupscalingadapters; do
      kubectl get crd "$r.workloads.x-k8s.io" \
        -o jsonpath='{.metadata.name}{" "}{range .spec.versions[*]}{.name}={.served}{" "}{end}{"\n"}'
    done
    ```

    Expected output: 5 lines, each containing `v1alpha2=true`. Success criteria: all 5 lines are present with `v1alpha2=true`;
    otherwise Motor deployment reports `Missing served v1alpha2 CRD <name>`; handle it per [Installation Failure Troubleshooting](#installation-failure-troubleshooting).

`volcano-system` is for Volcano and `rbgs-system` for the RBG controller; Motor's RBG business workloads are deployed in the
business namespace corresponding to `motor_deploy_config.job_id`, with one RBG per business namespace.
After the verification passes, prepare `user_config.json` and deploy per [Configure Deployment and Verification by Hardware Scenario](#configure-deployment-and-verification-by-hardware-scenario).

## Configuration and Deployment

### RBG_config Fields

`rbg_config` is a configuration item inside the `motor_deploy_config` object of `user_config.json`, with the full path `motor_deploy_config.rbg_config`; it is not a standalone `rbg.config` file. All six of its top-level fields have defaults and only need to be filled in when changing the default behavior; omitted fields are handled by Motor with the defaults. This section first gives a complete example, then explains each field's type, default, and how to change it.

#### Complete rbg_config Example

The following is a configuration fragment for PD disaggregation without DP downgrade, with the example namespace `mindie`.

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

> [!NOTE] Note
> The example fills in all fields explicitly to explain the configuration structure; an actual deployment can omit the fields that keep the defaults per the table below. Merge the example into the complete `user_config.json` for your hardware field by field, keeping the original instance counts, Pod/NPU counts, image, weights, engine, and KV configuration; this fragment must not replace the whole file.

#### Field Types, Defaults, and How to Change Them

The fields in the table are all under `motor_deploy_config.rbg_config`, and all six top-level fields can be omitted:

| Field | Type and default | Purpose and value constraints |
|------|--------------|----------------|
| `name` | string; defaults to `logical_service_name` | RBG name, Pod name prefix, the `s-{name}-{role}` prefix of the native headless Services, and the value of the `rbg.workloads.x-k8s.io/group-name` label. Use lowercase letters, digits, and hyphens, starting and ending with a letter or digit, at most 63 characters; derived resource names must also pass the length validation |
| `logical_service_name` | string; defaults to `vllm` | The business Service name infix and the instance business identifier, for example `vllm-0`; use the same DNS name format as `name`. It has a different purpose from the engine's `served_model_name` and need not share the name |
| `gang_scheduling` | boolean; `true` on first deployment, omitted on update keeps the online value | Whether to create the RBG group-level PodGroup. When enabled, `volcano` must be used and the roles/components must have no dependencies; do not fill in the string `"true"` |
| `scheduler_name` | non-empty string; `volcano` on first deployment, omitted on update keeps the online value | The `schedulerName` of all role Pods. Must be `volcano` when Gang or Ascend hardware annotations are enabled; changing it does not configure the RBG controller's scheduler parameter |
| `restart_policy_by_role` | object; omitted engine roles usually default to `RecreateRoleInstanceOnPodRestart` | Keys are the enabled `prefill`, `decode`, `encode`, or `union`; values allow only `None` and `RecreateRoleInstanceOnPodRestart`. `None` disables the linked instance rebuild; Decode/Union meeting the DP downgrade conditions can only be `None`; do not fill in Controller, Coordinator, or disabled roles |
| `coordinated_policy` | object; first omission generates the default coordination policy, omitted on update usually keeps the online policy | `policies` must be a non-empty array; rule names must be unique, roles must not belong to different rules, and only the engine roles of the current business form can be referenced. `strategy` contains at least `scaling` or `rollingUpdate`; see the [complete rbg_config example](#complete-rbg_config-example) for the format |

The three outer fields in the example are under `motor_deploy_config` and must not go into `rbg_config`:

| Field | Example value | Notes |
|------|--------|------|
| `deploy_mode` | `rbg` | Selects the Motor RBG deployment entry; it must be set explicitly, otherwise the InferServiceSet is used by default |
| `job_id` | `mindie` | The business namespace, using the DNS name format above; the namespace must exist before deployment |
| `scheduling_queue` | `default` | The Volcano queue name, which must exist in advance; on first omission Motor does not specify a queue explicitly, and an omitted update keeps the online group queue. It controls the queue of the RBG group-level PodGroup only when gang scheduling is enabled |

> [!NOTE] Note
> `rollingUpdate` is an optional cross-role rolling update coordination; when not needed, delete the whole `rollingUpdate` object, and the default coordination policy contains only `scaling`. These parameters do not enable HPA; HPA is configured by `scaling_policy` at the top level of `user_config.json`, see [Scaling](#scaling).

<!-- -->

> [!IMPORTANT] Important
> Do not fill in `sp-block`, hardware policies, Pod/NPU counts, or `baseDelaySeconds` / `maxDelaySeconds` in `rbg_config`. `sp-block` and hardware policies are written automatically by the generator based on the hardware, see [Configure Deployment and Verification by Hardware Scenario](#configure-deployment-and-verification-by-hardware-scenario); the restart backoff times come from the RBG YAML template and are not read from this object.

<!-- -->

> [!IMPORTANT] Important
> Changing Gang, scheduler, queue, or the restart policy of active engines requires cleanup and redeployment; changing the RBG name, business name, or namespace should also be treated as a new deployment. For the cleanup method, see [Configuration Update and Cleanup](#configuration-update-and-cleanup). The coordination policy is resubmitted through the normal deployment command (see [A2 Deployment](#deployment)) and cannot be changed with `--update_config` or `--update_scaling_policy`. For the configuration source, see `lib/rbg/config.py`, `render.py`, and `scaling.py` of the Motor baseline in this document.

The values of `restart_policy_by_role` relate to the DP downgrade conditions:

- The DP downgrade conditions include enabling fault tolerance on the Controller with `enable_dp_scale_down`, and enabling fault tolerance on the corresponding Decode/Union engines.
- `restart_policy_by_role` uses the full role name as the key, for example `decode`.

The instance counts and replicas correspond as follows; these count fields are under `motor_deploy_config`, not in `rbg_config`:

- `p_instances_num`, `d_instances_num`, `e_instances_num`, `hybrid_instances_num`
  -> `spec.roles[].replicas`
- `single_p_instance_pod_num` / `single_d_instance_pod_num` / `single_e_instance_pod_num` /
  `single_hybrid_instance_pod_num` -> Pods per instance
- `p_pod_npu_num` / `d_pod_npu_num` / `e_pod_npu_num` / `hybrid_pod_npu_num` -> NPUs per engine Pod

### Configure Deployment and Verification by Hardware Scenario

RBG deployment starts from the existing `user_config.json` reference configuration matching the model, engine, and hardware. This chapter describes the configuration, deployment, and verification for the three scenarios of the Atlas 800I A2 inference server (A2), the Atlas 800I A3 SuperPoD server (A3), and the Ascend 950PR&950DT products (A5): the hardware-independent configuration steps are in [Common Configuration](#common-configuration), and the reference configuration differences of the three hardware types are in [Reference Configuration Differences Among the Three Hardware Types](#reference-configuration-differences-among-the-three-hardware-types); A2 gives the complete deployment and acceptance steps, and A3 and A5 list only the differences, linking repeated steps to the corresponding A2 sections.

#### Reference Configuration Differences Among the Three Hardware Types

The following shows the differences among the three hardware types using the repository's existing DeepSeek-V4.1-Flash vLLM reference configurations. The values in the table are taken from the linked original files; after migration, the [Scheduling Specification Limits](#scheduling-specification-limits) still need checking.

| Hardware and configuration source | `hardware_type` | P/D instance count | Pods per instance (P/D) | NPUs per Pod (P/D) | P DP x TP x PP | D DP x TP x PP | KV configuration |
|----------------|-----------------|------------|----------------------|----------------------|------------|------------|---------|
| [A2 configuration](../../../../model_configs/vllm/models/deepseek_v4.1_flash/A2/user_config.json) | `800I_A2` | 1 / 1 | 2 / 2 | 8 / 8 | 4x4x1 | 8x2x1 | mooncake |
| [A3 configuration](../../../../model_configs/vllm/models/deepseek_v4.1_flash/A3/user_config.json) | `800I_A3` | 1 / 1 | 1 / 1 | 16 / 16 | 4x4x1 | 8x2x1 | memcache standalone |
| [A5 configuration](../../../../model_configs/vllm/models/deepseek_v4.1_flash/A5/user_config.json) | `Ascend950` | 1 / 1 | 1 / 1 | 8 / 8 | 8x1x1 | 8x1x1 | memcache inprocess |

In these reference configurations, each instance's `Pods x NPUs per Pod` equals its `DP x TP x PP`: A2 and A3 have 16 NPUs per P/D instance and A5 has 8. The initial P+D total requests are 32, 32, and 16 NPUs respectively.

> [!IMPORTANT] Important
> The NPUs of each Pod must be provided by the same Kubernetes Node; scattered resources of multiple nodes must not be stitched into one Pod.

The engine and communication parameters must also be replaced as a set per hardware:

| Parameter (P / D) | A2 | A3 | A5 |
|---------------|----|----|----|
| `quantization` | `ascend` / `ascend` | `ascend` / `ascend` | `deepseek_v4_fp8` / `deepseek_v4_fp8` |
| `max-num-batched-tokens` | 4096 / 512 | 8192 / 512 | 5120 / 1024 |
| `max-num-seqs` | 16 / 72 | 16 / 72 | 16 / 64 |
| MooncakeHybridConnector `kv_port` | `30000` / `30100` | `30000` / `30100` | `26010` / `27010` |
| `HCCL_OP_EXPANSION_MODE` | `AIV` / not set | `AIV` / not set | `CCU_SCHED` / `CCU_SCHED` |
| `HCCL_BUFFSIZE` | 1024 / 1800 | 1024 / 4096 | 1024 / 1600 |
| `HCCL_CONNECT_TIMEOUT` | 1200 / 1200 | 1200 / 1200 | 1200 / 1200 |
| `HCCL_EXEC_TIMEOUT` | 204 / 204 | not set / not set | 2040 / 2040 |
| `MOTOR_ENABLE_IPC_HOST` (common) | 1 | 1 | 1 |

> [!NOTE] Note
> "Not set" means the original `env.json` does not have the item; do not fill it in with another hardware's value. The ports in the table are the initial values within the corresponding connector; do not change the A5 ports back to the A2 / A3 values; the runtime port allocation still follows the NodeManager configuration.

<!-- -->

> [!WARNING] Note
> Changing the hardware name alone is not enough. The cloud-native RBG example in this repository, [`k8s/configmap-user-config-rbg.yaml`](../../../cloud_native_deploy/k8s/configmap-user-config-rbg.yaml), has `hardware_type` `800I_A3`, single-Pod P/D with 16 NPUs per Pod; when using A2, A5, or another model, replace the corresponding hardware, counts, engine configuration, and `env.json`.

#### Common Configuration

The following configuration steps are hardware-independent and shared by the A2, A3, and A5 scenarios; hardware-specific configuration such as reference directories, instance counts, and engine and communication parameters is in the scenario sections.

1. Set the configuration directory `CONFIG_DIR` at the Motor source root and copy the reference configuration directory for your hardware (A2, A3, and A5 use the `A2`, `A3`, and `A5` subdirectories; the example is A2):

    ```bash
    CONFIG_DIR=/path/to/rbg-config
    cp -r model_configs/vllm/models/deepseek_v4.1_flash/A2 "$CONFIG_DIR"
    ls "$CONFIG_DIR"
    ```

    Replace `/path/to/rbg-config` with an actual writable path whose parent directory must already exist; the directory itself may not. The `ls` output should contain `env.json` and `user_config.json`.

2. Add `"deploy_mode": "rbg"` to `motor_deploy_config` in `$CONFIG_DIR/user_config.json`.

3. Replace the placeholders of `image_name` and `weight_mount_path` with actual values; change `job_id` to the business namespace (the example is `mindie`; a formal deployment creates the namespace automatically per this value, but before `--dry-run` it must be created manually). The `job_id` of the A2, A3, and A5 reference configurations in this repository is `mindie-motor`, different from the `mindie` in this document: when following this document, change it to `"job_id": "mindie"`; when keeping `mindie-motor`, change the `-n mindie` in the later commands to `-n mindie-motor` accordingly.

4. Fill in `rbg_config` as needed: add `name` / `logical_service_name` when customizing the RBG or business name, and fill in the other fields only when changing the default behavior, per [RBG_config fields](#rbg_config-fields). On first deployment, omitting `gang_scheduling` and `scheduler_name` defaults them to `true` and `volcano` respectively.

5. If the original configuration explicitly enables `motor_controller_config.fault_tolerance_config.enable_scale_p2d` or `motor_container_snapshot_config.enable_snapshot`, set them to `false` (RBG supports neither; see [Supported Scope](#supported-scope)).

6. Confirm that `$CONFIG_DIR/env.json` is the complete file for your hardware; the RBG adaptation does not convert one hardware's communication configuration into another's. `prefill_node_selector` / `decode_node_selector` only append business labels and cannot override the hardware labels required by the generator; for scheduling annotations, see [Scheduling Specification Limits](#scheduling-specification-limits).

#### A2 Scenario (Atlas 800I A2 Inference Server)

The common configuration of A2 is in [Common Configuration](#common-configuration); this section gives the complete deployment and acceptance steps for A2, and the identical steps of A3 and A5 link to this section, listing only the differences.

##### A2 Configuration

- Verify the instance counts, Pods per instance, NPUs per Pod, and the engine and communication parameters against the A2 column in [Reference Configuration Differences Among the Three Hardware Types](#reference-configuration-differences-among-the-three-hardware-types): the A2 reference configuration has `hardware_type` `800I_A2`, 1 P and 1 D instance, 2 Pods per instance, 8 NPUs per Pod, parallel configurations 4x4x1 and 8x2x1, and mooncake KV; `max-num-batched-tokens` is 4096 / 512, `HCCL_BUFFSIZE` is 1024 / 1800, and `HCCL_EXEC_TIMEOUT` is 204 / 204.
- The A2 reference configuration has 2 Pods per instance, so `rbg_config.gang_scheduling: false` must be set per [Gang Scheduling Limitations for Multi-Pod Instances](#gang-scheduling-limitations-for-multi-pod-instances), or a single-Pod-per-instance configuration must be used instead.
- The following fields are written automatically by the generator per the hardware and need no manual entry (for the handling, see [`_hardware` in `pods.py`](pods.py) and [`generator/engine.py`](../generator/engine.py)): the node selectors `accelerator=huawei-Ascend910` and `accelerator-type` on the cluster nodes (usually `module-910b-8` for A2); the NPU resource name `huawei.com/Ascend910`; and no `sp-block` or `huawei.com/schedule_policy` annotations.

##### Deployment

The following commands are run as root on the Kubernetes management node, in the `examples/deployer/` directory under the Motor source root. The node needs `python3` (3.11 or later), and the dependencies are installed by running `pip install -r examples/deployer/requirements.txt` at the source root; `kubectl` can use either the cluster administrator or the deployment account credentials. The deployment account needs RBG, HPA, and runtime resource permissions, which can be checked against the repository's [ClusterRole](../../../cloud_native_deploy/k8s/clusterrole.yaml) and the [Helm RBAC template](../../../cloud_native_deploy/helm/templates/rbac.yaml.tpl) (that ClusterRole is for the deployment side/Job and is a different set of permissions from the `mindie-controller-role-<namespace>-<rbg_name>` generated for the runtime components at deployment); the pre-check runs `kubectl auth can-i` with the current identity.

1. Confirm the business namespace and node labels meet the requirements. The namespace matches `job_id` in the configuration (the example is `mindie`): before a `--dry-run` preview, create the namespace; a formal deployment creates it automatically when it does not exist; only one RBG may be deployed per business namespace.

    ```bash
    kubectl create namespace mindie    # Ignore the error when it exists; it must exist before --dry-run
    kubectl get nodes -l accelerator=huawei-Ascend910 -L accelerator-type
    ```

    When the nodes lack the labels matching `hardware_type`, both the preview and the deployment exit with an error before submitting resources; for the label setup, see [environment preparation](../../../../docs/zh/user_guide/environment_preparation.md).

2. Enter `examples/deployer/` and set `CONFIG_DIR`, then preview the resources first (without writing to the cluster):

    ```bash
    cd examples/deployer
    CONFIG_DIR=/path/to/rbg-config
    python3 deploy.py --config_dir "$CONFIG_DIR" --dry-run
    ```

    The expected logs are as follows (intermediate output such as cluster queries omitted):

    ```text
    2026-01-01 10:00:00,000 - INFO - dry-run: skip set_env_to_shell
    2026-01-01 10:00:05,000 - INFO - RBG resources previewed at output_yamls/mindie/vllm; no cluster writes performed
    2026-01-01 10:00:05,000 - INFO - all deploy end (dry-run: kubectl apply skipped).
    ```

    Success criteria: `RBG resources previewed at output_yamls/<namespace>/<rbg_name>; no cluster writes performed` appears. The preview checks the business namespace, the RBG CRDs and the `v1alpha2` version, the deployment account permissions, and so on; any failure exits with an error, and no resources have been written at that point.

3. Run the deployment:

    ```bash
    python3 deploy.py --config_dir "$CONFIG_DIR"
    ```

    The expected logs of the first deployment (some `Created` lines and the final `all deploy end.` omitted):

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

    Success criteria: `RBG/<rbg_name> resources submitted; workload readiness and business inference are not verified` and `Deploy complete.` appear. Existing resources are not created again on redeployment, so the `Created` lines are not printed repeatedly. The resource submission itself usually completes within 1 minute; with HPA enabled, it also waits for the Adapter binding (up to about 240 seconds per role: 120 seconds waiting for the RoleInstanceSet to be ready, plus 120 seconds for the Adapter binding).

> [!IMPORTANT] Important
> Deployment, preview, `--update_config`, and `--update_instance_num` run the security pre-check by default. In production, configure the inference TLS and the management-plane API key; for the specific fields, see the [Deployer security pre-check](../../README_en.md#security-pre-check), and remove `--skip-check` from the Helm values / Job parameters; that parameter is only for isolated local or test environment verification and must not be used in production. When the security pre-check fails, the command outputs a prompt starting with `Deployment pre-check requires attention.` and ends with exit code 1, without submitting any resources.

<!-- -->

> [!IMPORTANT] Important
> `Deploy complete.` only means the resources have been submitted; it does not mean all workloads are ready or business inference has been verified. Continue with [Post-Deployment Acceptance](#post-deployment-acceptance).

By default, after `Deploy complete.` the command keeps showing the Pod startup progress: first waits for all engine Pods to enter Running with `Waiting for pod running: [n/N]`, then shows each Pod's startup progress from the engine logs, where `err:N` is the number of lines containing `ERROR` and does not necessarily mean a startup failure. The display only reads logs and does not affect the submitted resources; add `--nostep` at the end of the command to turn it off. When a Pod stays `Pending` for a long time, press Ctrl+C to exit the display — the submitted resources are unaffected — and handle it per [Deployment Failure Troubleshooting](#deployment-failure-troubleshooting).

For deploying through Helm or a Kubernetes Job, see [Deploying Through Helm or a Kubernetes Job](#deploying-through-helm-or-a-kubernetes-job) for the entry and cleanup.

When deployed with the A2 reference configuration (`gang_scheduling: false`), no group-level PodGroup is created and `scheduling_queue` has no effect; when switching to a single-Pod-per-instance configuration, gang scheduling is enabled by default. After the deployment, accept item by item per [Post-Deployment Acceptance](#post-deployment-acceptance).

##### Post-Deployment Acceptance

The deployment command printing `RBG/<rbg_name> resources submitted; workload readiness and business inference are not verified` and `Deploy complete.` only means the resources have been submitted. Log in to the Kubernetes management node as root and accept item by item in the following order; the deployment counts as successful only after all pass. The example namespace is `mindie`, the RBG name `vllm`, and `logical_service_name` `vllm`; replace them per the actual configuration. Unless otherwise stated, the commands can be run with the deployment account credentials.

Set the variables first:

```bash
NAMESPACE=mindie
RBG_NAME=vllm
```

1. Confirm the RBG and the accompanying resources are created.

    ```bash
    kubectl get rolebasedgroups.workloads.x-k8s.io -n "$NAMESPACE"
    kubectl get coordinatedpolicies.workloads.x-k8s.io -n "$NAMESPACE"
    kubectl get svc -n "$NAMESPACE"
    kubectl get configmap motor-config -n "$NAMESPACE"
    ```

    Pass criteria: the RBG `vllm` and the same-named CoordinatedPolicy are both in the lists; the Service list contains the Coordinator inference Service `mindie-motor-coordinator-infer-vllm-0-coordinator` and other business Services; `motor-config` exists. When `motor_deploy_config.coordinator_service_name` is configured, the inference Service name starts with that field's value. When HPA is configured, `vllm-prefill-hpa` and `vllm-decode-hpa` should also appear in `kubectl get hpa -n "$NAMESPACE"`.

2. Verify that the P/D `replicas` in the RBG, the Pods per instance, and the NPU `requests`/`limits` on the Pods match the selected reference configuration.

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

    Pass criteria: `replicas` equals the reference configuration's instance count, `size` equals the reference configuration's Pods per instance, and the role's Pod count equals their product; the NPU `limits` and `requests` both equal the reference configuration's NPUs per Pod. The A2 reference configuration outputs `replicas=1 size=2`, `limits=map[huawei.com/Ascend910:8]`, and `requests=8`; when using a single-Pod-per-instance configuration (option 2, see [Gang Scheduling Limitations for Multi-Pod Instances](#gang-scheduling-limitations-for-multi-pod-instances)), `size` is 1 and `limits` and `requests` are `huawei.com/Ascend910:16`. When an engine role uses `leaderWorkerPattern`, the Pods per instance sit in `.leaderWorkerPattern.size`.

3. Confirm that the P/D `schedulerName`, hardware selector, and custom supernode selector actually appear on the Pods.

    ```bash
    kubectl get pod "$PREFILL_POD" -n "$NAMESPACE" \
      -o jsonpath='schedulerName={.spec.schedulerName}{"\n"}nodeSelector={.spec.nodeSelector}{"\n"}annotations={.metadata.annotations}{"\n"}'
    ```

    Pass criteria: `schedulerName` is `volcano`; `nodeSelector` contains `accelerator=huawei-Ascend910` and the `accelerator-type` consistent with the cluster nodes, plus the custom labels configured in `prefill_node_selector` / `decode_node_selector`; `annotations` does not contain `sp-block` or `huawei.com/schedule_policy` (the A2 reference configuration does not add them). Verify the Decode role the same way.

4. The A2 reference configuration (option 1) turns off gang scheduling, so no group-level PodGroup is created and this step is skipped; when using a single-Pod-per-instance configuration with gang scheduling enabled (option 2), check the PodGroup as follows.

    ```bash
    kubectl get podgroups.scheduling.volcano.sh -n "$NAMESPACE" \
      -o custom-columns='NAME:.metadata.name,MIN_MEMBER:.spec.minMember,QUEUE:.spec.queue'
    kubectl get pods -n "$NAMESPACE" -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME" \
      -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.annotations.scheduling\.k8s\.io/group-name}{"\n"}{end}'
    ```

    Pass criteria: the `podgroups.scheduling.volcano.sh` list is non-empty; all Pods listed by the previous label selector have the same `scheduling.k8s.io/group-name` annotation, equal to some PodGroup's `NAME` in the list; that PodGroup's `MIN_MEMBER` equals the sum of all roles' `replicas` in the RBG (RBG v0.8.0's group-level `minMember` counts instances only, without multiplying the Pods per instance; for multi-Pod instances, see [Gang Scheduling Limitations for Multi-Pod Instances](#gang-scheduling-limitations-for-multi-pod-instances)); when `scheduling_queue` is configured, `QUEUE` equals it. When querying PodGroups requires read-only permissions beyond the deployment account, use an account with cluster-level read-only permissions.

    > [!WARNING] Note
    > When relying on Ascend hardware policies, also confirm the group-level NPU identification, the hardware annotations actually read, and the processors selected by the scheduler; checking only the P/D template annotations is not enough, and consistent P/D annotations or a passing Motor validation do not prove the hardware policy is in effect at the group level. Troubleshooting direction: check the logs of the `volcano-scheduler` component in the `volcano-system` namespace, verify that PodGroup's identification result and selected processors, and see [`sp-block` and Supernode Scheduling](#sp-block-and-supernode-scheduling).

5. When a target supernode constraint is configured, confirm that the nodes of the P/D Pods' `spec.nodeName` all belong to that supernode.

    ```bash
    kubectl get pods -n "$NAMESPACE" -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME" \
      -o custom-columns='NAME:.metadata.name,ROLE:.metadata.labels.rbg\.workloads\.x-k8s\.io/role-name,NODE:.spec.nodeName'
    kubectl get node "<*node name*>" --show-labels
    ```

    Pass criteria: for every row whose `ROLE` is `prefill` or `decode`, the node pointed to by `NODE` carries the same supernode label configured in `prefill_node_selector` / `decode_node_selector` (for example, `example.com/supernode=sp-01`). Checking the PodGroup name alone is not enough.

6. Confirm the NodeManagers finished registering, the engines started successfully, and the KV channels are normal.

    ```bash
    kubectl get pods -n "$NAMESPACE" -l "rbg.workloads.x-k8s.io/group-name=$RBG_NAME" -o wide
    curl -s "http://<node_ip>:31017/instances" -H "X-Motor-Management-Key: <key>"
    ```

    Pass criteria: all Pods are `Running` with all containers ready; the `count` returned by `/instances` equals the sum of P and D instances, and each instance's `status` is `active`, `pool` is `available`, and `healthy` is `true`. Engine Pods declare no readiness probe, so a Running Pod cannot replace this check. The instance query goes through the Coordinator observability Service (`mindie-motor-coordinator-obs-vllm-0-coordinator`); the example uses the default NodePort `31017` (changed by `motor_deploy_config.coordinator_obs_node_port`), and the actual port shown by `kubectl get svc -n mindie` prevails; when the management-plane API key is not enabled, the `X-Motor-Management-Key` header is not needed. The time for Pods to become ready and engines to load depends on image pulls and model size. When `motor_deploy_config.tls_config.mgmt_tls_config.enable_tls` is enabled, change `http://` to `https://` and specify the CA certificate with `--cacert`.

    When a Pod is abnormal, handle it as follows:

    - To rebuild a single Pod: run `kubectl delete pod <Pod name> -n mindie`, and the RBG controller recreates the Pod.
    - To rebuild a whole multi-Pod instance: operate on the corresponding RoleInstance, not just one of its Pods. For the composition of instance names, see [Roles in the Template](#roles-in-the-template).
    - When a Pod restarts due to a container failure, roles with `restart_policy_by_role` set to `RecreateRoleInstanceOnPodRestart` are rebuilt as whole RoleInstances by the RBG controller, with no manual intervention needed.

    > [!WARNING] Note
    > The re-pull after `ras_monitor` determines a fault still runs the legacy `delete.sh`, does not use the RBG cleanup flow, and does not keep data PVCs. RBG deployments should not use `ras_monitor` as the recovery entry; to redeploy the whole group, delete and redeploy per [Configuration Update and Cleanup](#configuration-update-and-cleanup).

7. Send actual inference requests. The following command applies to environments without inference TLS; when TLS is enabled, use the HTTPS method described at the end of this step.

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

    Pass criteria: a streaming JSON is returned, indicating normal inference. The inference entry is the Coordinator inference Service `mindie-motor-coordinator-infer-vllm-0-coordinator`, with Service port `1025`; the example uses the default NodePort `31015` (changed by `motor_deploy_config.coordinator_infer_node_port`, which allocates no NodePort when set to `"-"`; when any `*_node_port` field is set, `coordinator_infer_node_port`, `coordinator_obs_node_port`, and `controller_observability_node_port` must all be set), and the actual port shown by `kubectl get svc -n mindie` prevails. Fill `model` with the `served_model_name` configured in `user_config.json`. A `{"detail":"Service is not available"}` or `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` return means the service is not ready yet, usually because P/D or the Coordinator is not fully ready; wait and retry, and check the Pod logs. With inference TLS enabled, switch to the HTTPS address and add `curl --cacert` per [verifying the inference service over HTTPS](../../../../docs/zh/user_guide/deployment/k8s/README.md#verify-inference-tls).

> [!NOTE] Note
> When a target supernode is pinned, scaling still needs sufficient resources; when resources within the selector scope are insufficient, the new Pods wait for scheduling and are not automatically relaxed to other supernodes. Confirm the available resources in the supernode before scaling; see [Scaling](#scaling).

##### Gang Scheduling Limitations for Multi-Pod Instances

RBG v0.8.0's `api/workloads/v1alpha2/helper.go:GetGroupSize()` sums only the role `replicas` for `customComponentsPattern` roles when computing the group-level `minMember`, without multiplying the component `size`; with gang scheduling enabled, the group-level PodGroup's `minMember` takes that value. This is an RBG v0.8.0 limitation, and its impact on the three hardware types is as follows:

- The A2 reference configuration has 1 P and 1 D instance with 2 Pods each, 4 engine Pods in total, but only 2 are counted in `minMember` (plus the replicas of the actually enabled Controller, Coordinator, KV, and other roles). The resource values in the A2 reference configuration are correct, but the current group-level gang threshold does not cover all Pods.
- A3 and A5 currently have single-Pod P/D, so no engine Pods are undercounted, but the hardware scheduling integration conditions in [Scheduling Specification Limits](#scheduling-specification-limits) still apply.

When using multi-Pod instances (currently the A2 reference configuration), choose one of the following two options.

**Option 1: explicitly disable gang scheduling (keeping the reference configuration's resource values).** Add `"gang_scheduling": false` to `motor_deploy_config.rbg_config`, merged into `user_config.json` as in the following example:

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

The effects of disabling gang scheduling:

- No group-level PodGroup is created; `scheduling_queue` only sets the queue of the group-level PodGroup and thus no longer takes effect.
- Each Pod is scheduled independently by Volcano, no longer requiring all Pods to get resources simultaneously; each instance still starts after all its Pods are ready.
- Validations that apply only with gang scheduling are no longer executed, such as the requirement that the coordination policy's `scaling.maxSkew` be `"100%"` (its default is unchanged); the other fields such as `scheduler_name` keep their defaults (`volcano`). Change to `default-scheduler` only when the cluster does not use Volcano scheduling at all, because MindCluster does not support the Volcano scheduler and other schedulers managing the same node resources.
- The PodGroup check in [Post-Deployment Acceptance](#post-deployment-acceptance) no longer applies.
- To re-enable gang scheduling later, clean up and redeploy; see [Configuration Update and Cleanup](#configuration-update-and-cleanup).

**Option 2: switch to a single-Pod-per-instance configuration.** Set `single_p_instance_pod_num` / `single_d_instance_pod_num` to `1` and `p_pod_npu_num` / `d_pod_npu_num` to the total NPUs per instance, so the group-level count matches the actual Pod count. Before adopting it, confirm two points: a single Pod's NPUs can be provided by the same Kubernetes Node; and each instance's `Pods x NPUs per Pod` still equals the engine's `DP x TP x PP`. The repository's existing DeepSeek-V4.1-Flash A2 reference configuration has 2 Pods per instance; switching to a single Pod is a new resource specification, and this document provides no reference values for it.

> [!WARNING] Note
> Do not shrink the reference configuration's resources to bypass this limitation, and do not arbitrarily change Pod/NPU counts just to bypass validation.

#### A3 Scenario (Atlas 800I A3 SuperPoD Server)

The common configuration of A3 is in [Common Configuration](#common-configuration); the deployment and acceptance steps are the same as A2. Only A3's configuration differences are listed; for the identical steps, see [A2 Deployment](#deployment) and [A2 Post-Deployment Acceptance](#post-deployment-acceptance).

##### A3 Configuration

- The reference configuration directory is `model_configs/vllm/models/deepseek_v4.1_flash/A3/`; the other common configuration steps are in [Common Configuration](#common-configuration).
- Verify the values and the engine and communication parameters against the A3 column in [Reference Configuration Differences Among the Three Hardware Types](#reference-configuration-differences-among-the-three-hardware-types): `hardware_type` is `800I_A3`, 1 P and 1 D instance, 1 Pod per instance, 16 NPUs per Pod, parallel configurations 4x4x1 and 8x2x1, and memcache standalone KV; compared with A2, `max-num-batched-tokens` is 8192 / 512, `HCCL_BUFFSIZE` is 1024 / 4096, and `HCCL_EXEC_TIMEOUT` is not set ("not set" means the original `env.json` does not have the item; do not fill it in with another hardware's value).
- Before deploying DeepSeek-V4.1-Flash, confirm the Prefill `connectors` hierarchy per [MultiConnector Check](#atlas-800i-a3-superpod-server-deepseek-v41-flash-multiconnector-check) below.
- The following fields are written automatically by the generator and need no manual entry: the node selectors `accelerator=huawei-Ascend910` and `accelerator-type` (usually `module-a3-16` for A3); the NPU resource name `huawei.com/Ascend910`; and `sp-block=Pods per instance x NPUs per Pod`, which is `16` for both P and D in this reference configuration.
- For other reference configurations whose P/D Pods or NPUs per instance differ, the generated `sp-block` may differ (for example, DeepSeek-V3.1 A3 with P/D Pods per instance of 1 / 2 yields `16` / `32`), and default gang scheduling rejects it with `One RBG PodGroup cannot preserve different per-instance hardware scheduling policies`; see [Scheduling Specification Limits](#scheduling-specification-limits).

##### A3 Deployment

- The deployment steps are the same as [A2 Deployment](#deployment): the node label check command of step 1 is identical, and an A3 node's `accelerator-type` is usually `module-a3-16`.
- The A3 reference configuration enables gang scheduling by default, and a group-level PodGroup is created.

##### A3 Verification

- The acceptance steps are the same as [A2 Post-Deployment Acceptance](#post-deployment-acceptance); the A3 differences are:
  - Step 2 outputs `replicas=1 size=1`, `limits=map[huawei.com/Ascend910:16]`, and `requests=16`;
  - Step 3's `annotations` should contain `sp-block=16`;
  - Step 4 needs the group-level PodGroup check.

##### Atlas 800I A3 SuperPoD Server DeepSeek-V4.1-Flash MultiConnector Check

Before deploying DeepSeek-V4.1-Flash on A3, confirm the hierarchy of `connectors` in the Prefill configuration. Motor's [`_classify_vllm_multi_connector()`](../../../../motor/common/resources/dispatch.py) reads only `engine_config.kv_transfer_config.kv_connector_extra_config.connectors`; the legacy A3 reference configuration nests another `kv_transfer_config` inside `engine_config.kv_transfer_config` and puts `connectors` in the inner layer, which makes the dispatch profile `UNKNOWN`. The DeepSeek-V4.1-Flash A3 reference configuration in the main repository has been fixed, with `connectors` under `kv_connector_extra_config`; the A5 reference configuration's hierarchy is also correct.

> [!NOTE] Note
> The hierarchy issue comes from the `model_configs` reference configuration itself, not from RBG. The deployer's KV validation does not detect it, and a "successful deployment Job" must not be taken as the KV protocol being correct. Therefore, configuration directories copied from older versions still need the following check; if it passes, no change is needed.

1. On the configuration node, run the following command to check the Prefill and Decode `kv_transfer_config` in `CONFIG_DIR` (using the value from [Common Configuration](#common-configuration)):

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

   The command completes within seconds. When the hierarchy is correct, the expected output is:

   ```text
   prefill: nested kv_transfer_config=False, connectors under kv_connector_extra_config=2
   decode: nested kv_transfer_config=False, connectors under kv_connector_extra_config=2
   ```

2. Read the output. When both lines show `nested kv_transfer_config=False` and `connectors under kv_connector_extra_config=2`, the hierarchy is correct, no change is needed, and the rest of this subsection can be skipped.
3. Only when the Prefill line shows `nested kv_transfer_config=True` (with `connectors under kv_connector_extra_config=0`) is the configuration directory still the old reference configuration: replace Prefill's `engine_config.kv_transfer_config` with the complete object below; do not just merge recursively and leave the old inner `kv_transfer_config`. The replacement object keeps both connectors' roles, ports, and memcache parameters:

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

4. Rerun the command of step 1 and confirm the Prefill line matches the Decode line, i.e. Prefill's `connectors` path is the same as Decode's.
5. Confirm Decode keeps `kv_consumer` and the original `30100` port; do not copy the Prefill object to Decode as a whole.

> [!NOTE] Note
> A line showing `kv_transfer_config missing` means that role has no `kv_transfer_config`; confirm you copied the complete DeepSeek-V4.1-Flash A3 reference configuration. If the Decode line also shows an inner `kv_transfer_config`, adjust Decode to the same hierarchy, keeping `kv_consumer` and the `30100` port. These changes are made only in your copied configuration directory; the repository's `model_configs` files need no change.

#### A5 Scenario (Ascend 950PR&950DT Products)

The common configuration of A5 is in [Common Configuration](#common-configuration); the deployment and acceptance steps are the same as A2. Only A5's configuration differences are listed; for the identical steps, see [A2 Deployment](#deployment) and [A2 Post-Deployment Acceptance](#post-deployment-acceptance).

##### A5 Configuration

- The reference configuration directory is `model_configs/vllm/models/deepseek_v4.1_flash/A5/`; the other common configuration steps are in [Common Configuration](#common-configuration).
- Verify the values and the engine and environment parameters against the A5 column in [Reference Configuration Differences Among the Three Hardware Types](#reference-configuration-differences-among-the-three-hardware-types) and the details in [A5 Deployment Parameters](#ascend-950pr950dt-products-deepseek-v41-flash-deployment-parameters) below: `hardware_type` is `Ascend950`, 1 P and 1 D instance, 1 Pod per instance, 8 NPUs per Pod, parallel configurations both 8x1x1, and memcache inprocess KV; use the complete A5 `env.json` and do not mix in A2 or A3 values.
- Keep `motor_deploy_config.auto_gen_hccl_root_info: true`; the generator generates the HCCL root info volume for A5 Pods based on it.
- The following fields are written automatically by the generator and need no manual entry: the node selector `accelerator=huawei-npu` (with `accelerator-type` removed); the NPU resource name `huawei.com/npu`; `sp-block=8`; and `huawei.com/schedule_policy: chip8-node8`.
- For PD heterogeneous chip selection, verify `motor_engine_prefill_config.npu_chip_name` and `motor_engine_decode_config.npu_chip_name` respectively; their values are written into the `huawei.com/npu.chip.name` node selector (see [`apply_pd_heterogeneous_node_selector`](../generator/engine.py)).

##### A5 Deployment

- The deployment steps are the same as [A2 Deployment](#deployment); the node label check of step 1 changes to:

    ```bash
    kubectl get nodes -l accelerator=huawei-npu
    ```

- The A5 reference configuration enables gang scheduling by default, and a group-level PodGroup is created.

##### A5 Verification

- The acceptance steps are the same as [A2 Post-Deployment Acceptance](#post-deployment-acceptance); the A5 differences are:
  - Step 2's NPU resource name is `huawei.com/npu`; replace `huawei\.com/Ascend910` in the command with `huawei\.com/npu`; the output is `replicas=1 size=1`, `limits=map[huawei.com/npu:8]`, and `requests=8`;
  - Step 3's `nodeSelector` should be `accelerator=huawei-npu`, and `annotations` should contain `sp-block=8` and `huawei.com/schedule_policy=chip8-node8`;
  - Step 4 needs the group-level PodGroup check.

##### Ascend 950PR&950DT Products DeepSeek-V4.1-Flash Deployment Parameters

The complete A5 configuration is in `model_configs/vllm/models/deepseek_v4.1_flash/A5/`; the key parameters for RBG deployment are as follows. For engine and environment parameters not listed, the original file prevails; do not replace only the deployment resource fields:

| Field | A5 value |
|------|---------|
| `motor_deploy_config.hardware_type` | `Ascend950` |
| `motor_deploy_config.auto_gen_hccl_root_info` | `true` (keep the reference value; the generator creates the HCCL root info volume for A5 Pods based on it) |
| `p_instances_num` / `d_instances_num`, `single_p_instance_pod_num` / `single_d_instance_pod_num` | all `1` / `1` |
| `p_pod_npu_num` / `d_pod_npu_num` | `8` / `8` |
| P/D `data_parallel_size` / `tensor_parallel_size` / `pipeline_parallel_size` | all `8` / `1` / `1` |
| RBG-rendered P/D `sp-block` | `8` / `8` (generated value; does not mean supernode scheduling is enabled) |
| Default `huawei.com/schedule_policy` | `chip8-node8` (non-supernode policy) |
| P/D `quantization`, `max-num-batched-tokens`, `max-num-seqs` | `deepseek_v4_fp8`; `5120` / `1024`; `16` / `64` |
| KV and ports | `memcache` + `inprocess`; MooncakeHybridConnector `kv_port` is `26010` / `27010` |
| P/D `HCCL_OP_EXPANSION_MODE`, `HCCL_BUFFSIZE`, `HCCL_CONNECT_TIMEOUT`, `HCCL_EXEC_TIMEOUT` | `CCU_SCHED`; `1024` / `1600`; `1200` / `1200`; `2040` / `2040` |
| Common `MOTOR_ENABLE_IPC_HOST` | `1` (generates `hostIPC: true` for engine Pods) |

> [!IMPORTANT] Important
> The P/D `engine_config`, `kv_transfer_config`, and the complete `env.json` must be kept as a whole from the A5 reference configuration: for example, `served_model_name` is `dsv41`, `max-model-len` is `1048576`, `gpu_memory_utilization` is `0.9` / `0.92`, `kv_connector` is `MultiConnector`, `kv_role` is `kv_producer` / `kv_consumer`, the two `kv_connector_extra_config` sit under `kv_transfer_config`; `AscendStoreConnector`'s `lookup_rpc_port` stays the string `"0"`, `use_layerwise` stays `false`, and confirm the runtime image contains the default client configuration `/usr/local/Ascend/Motor/conf/mmc-local-inprocess.conf`. For environment variables, keep `OMP_PROC_BIND` as the string `"false"`, `OMP_NUM_THREADS` as `10`, `VLLM_USE_V2_MODEL_RUNNER` as `1`, and `ASCEND_LOCAL_COMM_RES` as `"{\"version\":\"1.3\"}"`; do not apply the A2/A3 values.

<!-- -->

> [!WARNING] Note
> `enforce-eager` and `speculative-config.enforce_eager` are at different levels and must not replace each other. A5 Decode's recalculation switch is inside `additional-config.scheduler_config` and must not copy A3's flat form.

Merge the following fragment into the original reference configuration; do not replace the whole file with it (the example namespace is `mindie`):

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
    "image_name": "<*actual image*>",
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

> [!WARNING] Note
> The original A5 `user_config.json` still contains the `image_name`, `weight_mount_path`, and model path placeholders, has `job_id` as the reference value `mindie-motor`, and has no `deploy_mode` or `rbg_config`; it must not be submitted as is. Merge the fragment field by field: the two `engine_config` entries modify only `model` and must not overwrite the original objects, losing the parallelism, quantization, MultiConnector, and other engine parameters; `kv_cache_store_config` and the complete `env.json` must also be kept.

<!-- -->

> [!IMPORTANT] Important
> Use the complete A5 `env.json`; do not apply A3's `HCCL_OP_EXPANSION_MODE` and other environment variables.

Three more points when merging:

- The example `weight_mount_path` is the host `/mnt/weight`, which `set_weight_mount()` mounts to the same path inside the container; the example weight directory is `/mnt/weight/DeepSeek-V4.1-Flash`, and the P/D `model` must be changed to the actual directory at the same time. The weights must be accessible on all candidate engine nodes and the Coordinator nodes that need to mount them.
- The two selectors are empty in the example and do not require the cluster to have custom labels in advance. To keep P/D on the same specified supernode, fill both objects with the same real member label, for example `example.com/supernode=sp-01`; maintain that label accurately yourself — it is not a Motor-generated label and does not replace the hardware topology or scheduling integration.
- This example omits the restart policy and the coordination policy in `rbg_config`, using the defaults. To configure all fields explicitly, merge the object from the [complete rbg_config example](#complete-rbg_config-example) and adjust the restart policy per whether DP downgrade is enabled.

> [!IMPORTANT] Important
> The resource and environment parameters above are taken from the A5 reference configuration. The default `chip8-node8` does not enable the supernode policy, and RBG scheduling integration still needs verification per [`sp-block` and Supernode Scheduling](#sp-block-and-supernode-scheduling); a completed configuration merge does not mean the scheduling and inference acceptance has passed, and the post-deployment checks per [Post-Deployment Acceptance](#post-deployment-acceptance) are still required.

### Deploying Through Helm or a Kubernetes Job

Both Helm and the Kubernetes Job run the same `deploy.py` inside the container, and the RBG configuration fields and cluster requirements are the same as [Configure Deployment and Verification by Hardware Scenario](#configure-deployment-and-verification-by-hardware-scenario). When using `examples/cloud_native_deploy/helm/values-rbg.yaml` or `k8s/configmap-user-config-rbg.yaml` as the starting point, change the following before deploying:

1. Change `image_name` from an empty string to the actual Motor runtime image, and fill in the model path. The empty image in the example cannot be used for deployment.
2. Verify `prefill_node_selector` and `decode_node_selector`. The example fills in `node-role.kubernetes.io/prefill: "true"` and `node-role.kubernetes.io/decode: "true"`, which are written as is into the engine Pods' `nodeSelector`; when the cluster nodes lack these labels, change them to actual node labels or empty objects `{}` first, otherwise the Prefill and Decode Pods stay Pending.
3. Verify the hardware type, instance counts, Pods per instance, and NPUs per Pod per [Configure Deployment and Verification by Hardware Scenario](#configure-deployment-and-verification-by-hardware-scenario). The example uses `hardware_type: "800I_A3"` with 16 NPUs per Pod.

Note the entry difference for cleanup:

- Helm: use `--set operation=cleanup`, and `--values` must point to an RBG values file that keeps `deploy_mode: rbg`. The Chart sets `MOTOR_DEPLOY_MODE=rbg` for the cleanup Job accordingly; with the default values that do not contain `deploy_mode: rbg`, the legacy non-RBG cleanup flow runs.
- Kubernetes Job: `k8s/cleanup-job.yaml` does not detect the deployment mode; set its `MOTOR_DEPLOY_MODE` to `"rbg"` before applying.

> [!WARNING] Note
> The legacy non-RBG cleanup flow does not delete the RoleBasedGroup and its Pods, yet deletes `motor-config`, all Deployments, and Services in the namespace. A later RBG cleanup then deletes nothing because `motor-config` is missing. Before cleaning up RBG through Helm or a Job, make sure `deploy_mode: rbg` or `MOTOR_DEPLOY_MODE: "rbg"` is set.

## Scaling

This chapter covers manual scaling, HPA automatic scaling, and hot updates of existing HPA policies. The commands are run as root on the Kubernetes management node in the `examples/deployer/` directory, with the `CONFIG_DIR` from [Common Configuration](#common-configuration).

### Manual Scaling

Manual scaling only allows changing the existing instance count fields, without changing the Pods per instance, image, or other configuration. When the target role has `scalingAdapter` enabled, a corresponding Adapter, or an HPA, manual scaling is rejected.

1. Log in to the Kubernetes management node as root, enter the `examples/deployer/` directory, and set `CONFIG_DIR` (see [Common Configuration](#common-configuration)).
2. Modify the existing instance count fields in `$CONFIG_DIR/user_config.json` (`p_instances_num`, `d_instances_num`, `e_instances_num`, `hybrid_instances_num`), keeping the other fields the same as at deployment.
3. Run the manual scaling command.

    ```bash
    python3 deploy.py --config_dir "$CONFIG_DIR" --update_instance_num
    ```

    Expected logs:

    ```text
    2026-01-01 10:00:05,000 - INFO - instance num update end.
    ```

4. Confirm the target role's `replicas` in the RBG has the new value (`RBG_NAME` and `NAMESPACE` consistent with [Post-Deployment Acceptance](#post-deployment-acceptance); the example is `vllm` and `mindie`):

    ```bash
    kubectl get rolebasedgroups.workloads.x-k8s.io "$RBG_NAME" -n "$NAMESPACE" \
      -o jsonpath='{.spec.roles[?(@.name=="prefill")].replicas}{"\n"}'
    ```

    The expected output is the new Prefill instance count (the example is `2`). The time for the new Pods from scaling up to enter Running depends on image pulls and model size.

Rules of manual scaling:

- Only the existing instance count fields may be modified; adding or removing instance count fields fails with `motor_deploy_config.<field> cannot be added or removed during manual scaling`.
- Only the instance count may be modified; any other change is rejected (`manual RBG scaling only allows instance number changes; other changes: ...`); resubmit image and environment variable changes through the normal deployment entry, see [Configuration Update and Cleanup](#configuration-update-and-cleanup).
- The `decode` instance count may be scaled to 0; the other engine roles must have at least 1.
- The target role must be released from HPA/Adapter management, otherwise `role '<role>' is managed by scalingAdapter and cannot be scaled manually`, `role '<role>' is managed by an HPA and cannot be scaled manually`, or `role '<role>' still has a ScalingAdapter and cannot be scaled manually` is reported respectively.
- Before any deployment, `ConfigMap motor-config not found. Please deploy once before scaling.` is reported.

### Enabling, Keeping, or Disabling HPA

Before enabling HPA, complete the Coordinator metric collection and the External Metrics Adaptor integration; see the [K8s metrics collection example](../../../features/observability/k8s/README.md). In an RBG deployment, the collection entry of the Coordinator metrics is the observability Service `mindie-motor-coordinator-obs-{logical_service_name}-0-coordinator`: port `1027`, path `/metrics`, default NodePort `31017` (changed by `motor_deploy_config.coordinator_obs_node_port`). The Service carries the label `app: mindie-motor-coordinator`, and the repository's [ServiceMonitor example](../../../features/observability/k8s/servicemonitor.yaml) selects targets by this label; when Prometheus collects multiple deployments, add `rbg.workloads.x-k8s.io/group-name: <rbg_name>` to the ServiceMonitor's `spec.selector.matchLabels` to collect only this RBG group. When configuring HPA per role, the metrics must be collected with a per-role view, using `?type=role&role=prefill` and `?type=role&role=decode` in the scrape path. For the deployment and integration of the External Metrics Adaptor and Prometheus Adapter, see the [auto scaling guide](../../../../docs/zh/user_guide/features/scaling_deployment/auto_scaling.md).

> [!NOTE] Note
> The inference and management Services of Controller and Coordinator do not carry the `app` label, to prevent the ServiceMonitor from scraping the same Pod repeatedly through multiple Services. After deployment, `kubectl get svc -n mindie --show-labels | grep coordinator-obs` confirms the observability Service's labels.

1. Log in to the Kubernetes management node as root, enter the `examples/deployer/` directory, and set `CONFIG_DIR` (see [Common Configuration](#common-configuration)).
2. Add the following example at the top level of the existing `user_config.json` (at the same level as `motor_deploy_config`).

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

3. Resubmit through the normal deployment entry.

    ```bash
    python3 deploy.py --config_dir "$CONFIG_DIR"
    ```

    Expected result: the logs contain `Created HorizontalPodAutoscaler/vllm-prefill-hpa in mindie` and `Created HorizontalPodAutoscaler/vllm-decode-hpa in mindie`, ending with `RBG/vllm resources submitted; workload readiness and business inference are not verified` and `Deploy complete.`. The deployment command waits for the RBG controller to create and bind each role's Adapter (up to about 240 seconds per role); a timeout reports `Adapter <namespace>/<rbg_name>-<role>: ...`, in which case confirm the RBG controller is running normally (see [Verify the Installation](#verify-the-installation)).

4. Confirm the HPAs and Adapters are created.

    ```bash
    kubectl get hpa -n mindie
    kubectl get rolebasedgroupscalingadapters.workloads.x-k8s.io -n mindie
    ```

    Pass criteria: the HPA list contains `vllm-prefill-hpa` and `vllm-decode-hpa`, and the Adapter list contains `vllm-prefill` and `vllm-decode`; the HPA's `TARGETS` column shows the actual utilization and target (for example, `.../80%`) once the metrics are available, or `<unknown>` before the metrics are integrated.

The fields of `scaling_policy` are as follows:

| JSON path | Description | How to change |
|-----------|------|--------|
| `scaling_policy` | HPA scaling configuration; omission usually keeps the online HPA | Add to enable or adjust HPA; an explicit `{}` disables all managed HPAs |
| `scaling_policy.prefill` | The Prefill role's HPA configuration object | Delete the whole `prefill` object when the Prefill HPA is not needed |
| `scaling_policy.prefill.min_replicas` | The Prefill HPA's minimum instance count | Per the business minimum, usually >= 1 and not greater than `max_replicas` |
| `scaling_policy.prefill.max_replicas` | The Prefill HPA's maximum instance count | Per the capacity ceiling, must be >= `min_replicas` |
| `scaling_policy.prefill.metric` | The metric name used for Prefill scaling | Default `motor_prefill_utilization`; change to the metric name actually exposed by the Coordinator/External Metrics Adaptor |
| `scaling_policy.prefill.target` | The Prefill target utilization | `0.8` means 80%; adjust per the actual level |
| `scaling_policy.decode` | The Decode role's HPA configuration object | Delete the whole `decode` object when the Decode HPA is not needed |
| `scaling_policy.decode.min_replicas` | The Decode HPA's minimum instance count | Per the business minimum, usually >= 1 and not greater than `max_replicas` |
| `scaling_policy.decode.max_replicas` | The Decode HPA's maximum instance count | Per the capacity ceiling, must be >= `min_replicas` |
| `scaling_policy.decode.metric` | The metric name used for Decode scaling | Default `motor_decode_utilization`; must match the actually exposed metric name |
| `scaling_policy.decode.target` | The Decode target utilization | `0.8` means 80%; adjust per the actual level |

The `metric` name must match the name exposed by the Coordinator metric collection and the External Metrics Adaptor. Resubmit through the normal deployment entry after changes; `--update_config` does not update HPAs.

The target role must have a positive instance count. The deployment flow enables the role's ScalingAdapter, waits for its binding and the `scale` subresource initialization, then creates `{rbg_name}-{role}-hpa`. The HPA's `scaleTargetRef` points to `RoleBasedGroupScalingAdapter/{rbg_name}-{role}` and adjusts the full instance count without changing the Pods per instance. The External metric selector contains `kubernetes_namespace={job_id}` and `infer_huawei_com_inferservice_name={logical_service_name}-0`.

| Intent when resubmitting the configuration | Top-level `scaling_policy` | Behavior |
|--------------------|----------------------|------|
| Enable or adjust HPA | Non-empty objects for the roles | Generates and submits these roles' HPAs, removing managed HPAs no longer listed |
| Keep the online HPA | Field omitted | Usually kept; the HPA of a role disabled to 0 replicas is removed |
| Disable all managed HPAs | Explicit `{}` | Deletes the managed HPAs, disables, and waits for the corresponding Adapters to be removed |

The operations above use the normal deployment entry and cannot be done with `--update_config`. Only after disabling HPA and confirming the Adapters are removed can `--update_instance_num` be used for manual scaling; on a normal deployment resubmission, roles not managed by an Adapter take the instance counts from the configuration.

### Hot-Updating Existing P/D HPAs

Use `--update_scaling_policy policy.json` to hot-update existing P/D HPAs. The command does not read `--config_dir`; it obtains the deployment configuration from the cluster's `motor-config`.

1. Log in to the Kubernetes management node as root and enter the `examples/deployer/` directory.
2. Create `policy.json`. For example, with the namespace `mindie`:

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

3. Run the hot-update command.

    ```bash
    python3 deploy.py --update_scaling_policy policy.json
    ```

    Expected output (stdout, the update result printed as JSON):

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

    Success criteria: `updated` lists the names of the updated HPAs. `kubectl get hpa vllm-prefill-hpa -n mindie -o jsonpath='{.spec.maxReplicas}'` can confirm `maxReplicas` has become `6`.

The fields of `policy.json` are as follows:

| JSON path | Description | How to change |
|-----------|------|--------|
| `namespace` | Target namespace | Must match `motor_deploy_config.job_id`; the namespace may contain only one managed RBG |
| `roles` | The set of role HPAs to update | The current entry supports only `prefill` and `decode`, and both roles can be written at once |
| `roles.prefill` | The Prefill role's HPA update fragment | Write only the fields to change; create the HPA through a normal deployment first when the role has none |
| `roles.prefill.spec` | An HPA `spec` fragment, not a complete HPA object | Write only the fields under `spec`, not `metadata` or `status` |
| `roles.prefill.spec.maxReplicas` | The updated maximum instance count | Adjust per the capacity ceiling, must be >= the current `minReplicas` |

To update Decode at the same time, add it with the same structure under `roles.decode.spec`. This entry requires exactly one managed RBG in the namespace and an existing HPA for the specified roles; it does not create missing HPAs or modify `scaleTargetRef`. Objects are merged field by field, and arrays are replaced as a whole. After a successful update, to keep the new policy in subsequent deployments, maintain the `scaling_policy` in the original deployment configuration accordingly; the update command does not write back to the original configuration.

> [!NOTE] Note
> The command cannot be combined with `--dry-run`, `--update_config`, or `--update_instance_num`, otherwise `RBG scaling-policy update cannot be combined with --dry-run or another update operation` is reported.

## Supported Scope

- Only one RBG per namespace, with the runtime ConfigMap fixed as `motor-config`.
- RBG's linked instance rebuilds are done by `restartPolicy`. `ras_monitor` still deletes and redeploys the whole service through the legacy `delete.sh`, without the data-PVC-retention semantics of an RBG-specific cleanup flow, and is not recommended as the instance-recovery entry for RBG; `kubectl delete pod` only rebuilds a single Pod and cannot replace a full instance rebuild. See the [ras_monitor description](../../../features/fault_tolerance/ras_monitor/README_en.md).
- P2D is not supported; explicitly setting `enable_scale_p2d=true` raises an error (`RBG deployment does not implement P2D`), and omitting or disabling it resolves to `false`.
- Container snapshots are not supported; setting `motor_container_snapshot_config.enable_snapshot=true` raises an error (`RBG deployment does not implement container snapshot`).
- A completed normal deployment Job means the resources have been submitted, not that all workloads are ready or business inference has been verified; complete [Post-Deployment Acceptance](#post-deployment-acceptance) after deployment.
- RBG v0.8.0's group-level gang member count counts only role `replicas` without multiplying the Pods per instance; for deploying with multi-Pod instances (for example, the A2 reference configuration), see [Configure Deployment and Verification by Hardware Scenario](#configure-deployment-and-verification-by-hardware-scenario).

## Scheduling Specification Limits

This section is the reference for Motor RBG's scheduling limits and principles: it first summarizes the scheduling limits to know before deployment, then explains how to set the Volcano queue, and finally explains Ascend Volcano's supernode scheduling and `sp-block` handling and the adaptation boundary of the current Motor RBG adapter.
The limits to know before deployment are summarized in the table below; the rest is for migrating hardware specifications or troubleshooting supernode scheduling.

The table lists the current Motor RBG adapter's explicit limits, with the validation implemented in `validate_rbg_gang_configuration()` of
[`config.py`](config.py):

| Configuration or specification | Current behavior |
|------------|----------|
| `huawei.com/schedule_policy: *-sp` supernode policies | The current Motor RBG adapter rejects them at rendering; disabling `gang_scheduling` does not make them usable. This is a limitation of the Motor RBG adapter, not of Ascend Volcano |
| Active roles with hardware scheduling annotations using different `(sp-block, huawei.com/schedule_policy)` combinations within one RBG | Rejected when gang scheduling is enabled; the current adapter cannot preserve different per-instance hardware scheduling policies in one RBG PodGroup |
| Active roles using different `schedulerName` | Rejected; with `sp-block` or hardware scheduling policies present, all active roles must also use `volcano`; likewise `volcano` when gang scheduling is enabled |
| Serial role creation, role dependencies, or component `depends-on` dependencies | Rejected when gang scheduling is enabled; roles must use `podManagementPolicy: Parallel` |

> [!NOTE] Note
> "Active roles" in the table are roles with `replicas` greater than 0; disabled roles with `replicas` 0 do not participate in the validations above.

<!-- -->

> [!IMPORTANT] Important
> When migrating from InferServiceSet to RBG, check the `huawei.com/schedule_policy` and `sp-block` in each `motor_engine_*_config.additional_annotations` and the custom templates.
> Deployments relying on the unsupported specifications above must not simply switch `deploy_mode` and continue.
> Disabling gang scheduling only relaxes part of the validations; a passing source validation is not proof that the hardware deployment scheme has been verified.

**Queue settings**

The Volcano queue is set through `motor_deploy_config.scheduling_queue`; for the field description, see [RBG_config fields](#rbg_config-fields). How the field is written and its usage limits:

- Motor's [`render.py`](render.py) writes the value into the RBG's `rbg.workloads.x-k8s.io/group-gang-scheduling-volcano-queue` annotation,
  the same key read by RBG v0.8.0's [`Volcano PodGroupManager`](https://github.com/sgl-project/rbg/blob/v0.8.0/pkg/scheduler/volcano/manager.go).
- With gang scheduling enabled, the group-level `PodGroup.spec.queue` uses this queue; when gang scheduling is off, no group-level PodGroup is created.
- Confirm the target Volcano queue exists before use, and that `scheduler_name` is `volcano`.
- Changes to gang scheduling, the scheduler, or `scheduling_queue` cannot be made online; clean up and redeploy, see [Configuration Update and Cleanup](#configuration-update-and-cleanup).

### `sp-block` and Supernode Scheduling

mind-cluster v26.2.0's Ascend Volcano implements supernode scheduling and `sp-block` handling for A3 and A5; the integration boundary of the current Motor RBG adapter is as follows:

- A3's `sp-block` specifies the number of NPUs in a logical supernode: taking DeepSeek-V4.1-Flash's A3 reference configuration as an example, P and D are each a single 16-NPU Pod, `sp-block=16` corresponds to one node per block, and the two logical blocks of P and D are not guaranteed to come from the same physical supernode. A5's default injected `chip8-node8` is an in-node interconnect policy; generating `sp-block=8` at the same time does not enable supernode scheduling automatically; only A5 policies ending with `-sp`, such as `chip8-node8-ra64-sp`, read `sp-block` for supernode affinity scheduling, and the current adapter rejects `*-sp` policies at rendering.
- RBG's gang scheduling binds Pods through the group-level PodGroup and `scheduling.k8s.io/group-name` and does not automatically generate a same-physical-supernode constraint for P/D; disabling Gang does not remove the hardware annotations injected by Motor either, and `scheduler_name` must still be `volcano` when those annotations exist.
- RBG v0.8.0's PodGroup does not set `spec.minResources`, and MindCluster v26.2.0's group-level NPU identification also depends on the PodGroup's `volcano.sh/schedule.plugin` annotation (not injected by Motor currently); `getJobAnnotationFromJobInfo()` falls back to reading Pod annotations but takes only one Task, while the group contains non-NPU roles at the same time. Therefore consistent P/D annotations or a passing Motor validation are not enough to prove the hardware policy reliably takes effect at the group level; complete the actual scheduling verification, with the check items in [Post-Deployment Acceptance](#post-deployment-acceptance).

To require P/D on the same specified supernode, set the same label that accurately identifies that supernode's members for `prefill_node_selector` / `decode_node_selector` as a static scope constraint (for the configuration method, see [Configure Deployment and Verification by Hardware Scenario](#configure-deployment-and-verification-by-hardware-scenario)); the constraint does not complete the scheduling integration above and does not replace the real topology information required by the hardware policies; verify node membership, hardware scheduling, and business inference separately.

> [!IMPORTANT] Important
> Do not claim a problem is solved by only changing annotations or disabling Gang; the capability scope of `sp-block` and the scheduling policies is subject to the mind-cluster v26.2.0 and RBG v0.8.0 source. The current adapter's validation is implemented in `validate_rbg_gang_configuration()` of [`config.py`](config.py), and the annotation generation is in [`pods.py`](pods.py) and [`render.py`](render.py).

## Appendix

This appendix summarizes the other commands and frequently asked questions after the deployment, for on-demand reference.

### Other Commands

| Command | Purpose | Expected result | Details |
|------|------|----------|----------|
| `python3 deploy.py --config_dir "$CONFIG_DIR" --update_config` | Update only the whitelisted runtime configuration, without actively restarting Pods | Prints `Configmap refreshed.`; non-whitelisted changes are ignored with a warning | [Configuration Update and Cleanup](#configuration-update-and-cleanup) |
| `python3 deploy.py --config_dir "$CONFIG_DIR" --update_instance_num` | Manual scaling: instance counts only; the target role must be released from HPA/Adapter management | Prints `instance num update end.`; the target role's `replicas` in the RBG becomes the new value | [Scaling](#scaling) |
| `python3 deploy.py --update_scaling_policy policy.json` | Hot-update existing P/D HPAs; the `policy.json` format is in the details | Prints `updated`, `namespace`, and `changes` as JSON | [Scaling](#scaling) |
| `MOTOR_DEPLOY_MODE=rbg bash ../cloud_native_deploy/cleanup.sh "$NAMESPACE"` | Clean up the RBG and accompanying resources | Ends with `RBG cleanup completed for namespace: mindie` | [Configuration Update and Cleanup](#configuration-update-and-cleanup) |

In the table, `$CONFIG_DIR` is the configuration directory set in [Common Configuration](#common-configuration), and `$NAMESPACE` is the business namespace of `job_id` (`cleanup.sh` must be run in the `examples/deployer/` directory).

`--update_config` merges only whitelisted changes into the online baseline; non-whitelisted changes are ignored with a warning (`The following config items are not in the update whitelist and have been ignored: ...`); it modifies only the `user_config.json` in `motor-config`, not `env.json`, the startup scripts, or the Pod template.

> [!NOTE] Note
> In RBG mode, `--update_config` and `--update_instance_num` cannot be used at the same time, otherwise `RBG requires selecting only one update operation` is reported.

### FAQ

#### Installation Failure Troubleshooting

| Symptom | Common cause | Handling |
|------|----------|----------|
| `helm upgrade --install ... --wait` reports `Error: timed out waiting for the condition` | The controller or CRD Upgrader image pull failed; the CRD Upgrader Job did not complete; insufficient node resources | Run `kubectl -n rbgs-system get pods` to check the Pod status. On `ImagePullBackOff` or `ErrImagePull`, run `kubectl -n rbgs-system describe pod <Pod name>` for the cause, import the images per [Image Preparation](#image-preparation) or switch to the private registry address, then rerun the installation command. When the CRD Upgrader Job fails, Helm does not continue installing the controller; run `kubectl -n rbgs-system get jobs` and `kubectl -n rbgs-system logs job/rbgs-crds-upgrade-080-16705159` for the cause |
| `kubectl wait` reports `error: timed out waiting for the condition on deployments/rbgs-controller-manager` | The controller image pull failed, or the Pod was not scheduled | Run `kubectl -n rbgs-system get pods` and `kubectl -n rbgs-system describe pod <Pod name>`, fix the image or scheduling issue per the events, then rerun `kubectl wait` |
| A JSON patch error contains `add operation does not apply: doc is missing path` | The target Deployment's container has no `args` field, usually because the manifest was modified, or the Deployment was not created by the upstream manifest | Run `kubectl -n rbgs-system get deploy rbgs-controller-manager -o jsonpath='{.spec.template.spec.containers[0].args}'` to check the argument list; reapply the upstream manifest or switch to the Helm installation if necessary |
| Motor deployment reports `Missing served v1alpha2 CRD <name>` | The RBG CRDs are not installed, or the `v1alpha2` version is not served | Complete [Install RBG v0.8.0](#install-rbg-v080). The Helm method installs the CRDs through the CRD Upgrader Job; you can also manually run `kubectl apply --server-side -f config/crd/bases/` per the upstream guidance, then install the controller with `--set crdUpgrade.enabled=false`. Then check per [Verify the Installation](#verify-the-installation) |
| Motor deployment reports `Deployment namespace must exist and not be terminating` | The business namespace does not exist or is being deleted | Create the namespace per the steps in [A2 Deployment](#deployment), or wait for the deletion to complete and create it again |
| Motor deployment reports `RuntimeError: Command failed (exit 1)` at the pre-check stage, or the error carries `Error from server (Forbidden)` | The deployment account lacks permissions | Check the deployment account permissions against the repository's [ClusterRole](../../../cloud_native_deploy/k8s/clusterrole.yaml) (a cluster administrator can self-check item by item with `kubectl auth can-i`), fill in the gaps, and redeploy |
| The controller arguments lack `--scheduler-name=volcano` | The Helm installation did not set `controller.features.gangScheduling.schedulerName=volcano`, or the kubectl method did not run the JSON patch | For Helm, rerun the installation command with `--set controller.features.gangScheduling.schedulerName=volcano`; for kubectl, first check whether the argument already exists, then run the patch per [Install RBG v0.8.0](#install-rbg-v080) |

#### Deployment Failure Troubleshooting

- The command fails before submitting resources (configuration validation failure or the cluster checks above failing): no RBG resources have been submitted; fix the issue per the error and rerun. For common configuration errors and handling, see [Scheduling Specification Limits](#scheduling-specification-limits).
- The logs show `RBG operation stopped; prior successful requests remain applied; runtime configuration may already be updated`: the previous requests already took effect; fix the issue and rerun the same command — the deployment command can be submitted repeatedly.
- A Pod stays Pending for a long time: run `kubectl describe pod <Pod name> -n mindie` for the scheduling events, and check the node labels, NPU resources, and PVC; with gang scheduling off (for example, the A2 reference configuration), each Pod is scheduled independently and only some Pods may come up, while an instance waits for all its Pods to be ready before starting; troubleshoot the same way. When a container does not start, check the image and mounts; when a Pod is Running but the service is unavailable, check the Pod logs, the probes, and the Node Manager and engine states.
- `No node in cluster with label accelerator=huawei-Ascend910 for hardware_type=...`, `Matched nodes for hardware_type=... do not have label accelerator-type`, or `No node in cluster matches nodeSelector for ...`: the cluster nodes lack the labels matching `hardware_type`, or no node satisfies the labels in `prefill_node_selector` / `decode_node_selector`; label the nodes per [environment preparation](../../../../docs/zh/user_guide/environment_preparation.md) and retry.
- `CRD <name> does not support generated ...; upgrade RBG` or `CRD <name> does not support restartPolicyConfig.<field>=...; upgrade RBG`: the RBG CRDs in the cluster are too old; reinstall or upgrade the CRDs per [Install RBG v0.8.0](#install-rbg-v080).
- `motor_deploy_config NodePorts [...] must all be set together`: `coordinator_infer_node_port`, `coordinator_obs_node_port`, and `controller_observability_node_port` must all be set together; `NodePort <port> occupied by unverified Service/...`: the NodePort is already used by another Service; change the port or release the occupant first.

#### Configuration Update and Cleanup

When modifying a running RBG, choose the entry by the change:

| Change | Entry |
|----------|------|
| Images, environment variables, and updatable Pod template fields | Resubmit through the normal deployment entry; the affected roles may roll |
| Whitelisted runtime configuration supporting hot loading | `--update_config`, see [Other Commands](#other-commands) |
| Instance counts | `--update_instance_num` or HPA, see [Scaling](#scaling) |
| Gang scheduling, scheduler, `scheduling_queue`, the instance pattern / Pods per instance / restart policy of active engine roles, and the RBG name, business name, namespace | Rejected by the update checks; clean up first, then deploy with the new configuration |

To update the configuration, modify `$CONFIG_DIR/user_config.json` (`CONFIG_DIR` per [Common Configuration](#common-configuration)) and rerun `python3 deploy.py --config_dir "$CONFIG_DIR"`; ending with `RBG/<rbg_name> resources submitted; workload readiness and business inference are not verified` and `Deploy complete.` means the submission succeeded. The following changes are rejected and require cleanup before redeployment:

- `Changing gang, scheduler or queue requires redeployment`: changing gang scheduling, the scheduler, or `scheduling_queue`.
- `Updating RBG cannot change deployment identity`: changing `logical_service_name`.
- `Namespace <namespace> already contains RBG '<old name>'; requested '<new name>'`: changing `rbg_config.name`.
- `Changing role pattern requires redeployment` or `Changing member count or restart policy requires redeployment`: changing an engine role's instance pattern, Pods per instance, or restart policy.
- Changing `job_id` (namespace) does not raise an error; it is treated as a fresh deployment in the new namespace, and the original namespace's resources need separate cleanup.

For cleanup, run the following command at the Motor source root (first enter `examples/deployer/` and set `NAMESPACE` consistent with `job_id`; the example is `mindie`):

```bash
cd examples/deployer
# Clean up RBG: the command line must carry MOTOR_DEPLOY_MODE=rbg; deletion via the TUI also works
MOTOR_DEPLOY_MODE=rbg bash ../cloud_native_deploy/cleanup.sh "$NAMESPACE"
```

`RBG cleanup completed for namespace: <namespace>` is expected. The TUI deletion and `cleanup.sh` use the same RBG cleanup flow: they first handle the managed HPAs, then delete the RBG and wait for its Pods, RoleInstances, RoleInstanceSets, and Adapters to exit, and finally clean up the business Services, coordination policy, runtime SA/RBAC, and `motor-config`. Data PVCs and external resources are kept.

> [!WARNING] Note
> `MOTOR_DEPLOY_MODE=rbg` must be set when calling `cleanup.sh`. Without it, the legacy non-RBG cleanup flow runs: it does not delete the RoleBasedGroup and its Pods, yet deletes `motor-config`, all Deployments, and Services; after that, `cleanup.sh` no longer runs the RBG cleanup because `motor-config` is missing. The legacy `delete.sh` also lacks the cleanup order and data retention semantics above.
