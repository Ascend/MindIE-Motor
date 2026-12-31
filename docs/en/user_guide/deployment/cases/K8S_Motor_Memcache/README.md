# MindIE Motor + MemCache + K8s Full-Process Deployment Guide

This document describes the K8s full-process deployment solution of MindIE Motor combined with the MemCache multi-level cache, covering hardware and software version requirements, K8s and MindCluster prerequisite environment installation, Motor+MemCache solution deployment, and inference service verification. It is intended for deployment personnel who build large model inference services on the Atlas 800I A3 SuperPoD.

> **Keywords**: [Scenario: inference] [Model: DeepSeek-V4-Flash] [Framework: vLLM-Ascend]

## Table of Contents

- [MindIE Motor + MemCache + K8s Full-Process Deployment Guide](#mindie-motor--memcache--k8s-full-process-deployment-guide)
  - [Table of Contents](#table-of-contents)
  - [1. Background](#1-background)
    - [1.1 Hardware Environment](#11-hardware-environment)
    - [1.2 Software Versions](#12-software-versions)
    - [1.3 Model Specifications](#13-model-specifications)
    - [1.4 Business Background](#14-business-background)
    - [1.5 Deployment Pain Points](#15-deployment-pain-points)
  - [2. Component Introduction](#2-component-introduction)
    - [2.1 MindIE Motor Introduction](#21-mindie-motor-introduction)
    - [2.2 MemCache Introduction](#22-memcache-introduction)
  - [3. Version Requirements](#3-version-requirements)
    - [3.1 MindIE Motor+MemCache](#31-mindie-motormemcache)
    - [3.2 MindCluster Version](#32-mindcluster-version)
    - [3.3 K8s Version](#33-k8s-version)
  - [4. Step-by-Step Deployment Tutorial](#4-step-by-step-deployment-tutorial)
    - [4.1 Prerequisites (K8s Installation)](#41-prerequisites-k8s-installation)
    - [4.2 Prerequisites (MindCluster Installation)](#42-prerequisites-mindcluster-installation)
    - [4.3 Motor+MemCache Solution Deployment](#43-motormemcache-solution-deployment)

## 1. Background

### 1.1 Hardware Environment

| Item | Configuration |
| --- | --- |
| Server model | Atlas 800I A3 SuperPoD server |
| Number of servers | 2 |
| NPU cards per server | 8 |
| Total NPU cards | 16 |

### 1.2 Software Versions

| Software Name | Version |
| --- | --- |
| vLLM-Ascend | v0.30.0RC2 |
| HDK | Ascend HDK 25.5.3 |
| CANN | 9.1.0 |

### 1.3 Model Specifications

| Model Series | Detailed Model | Download Address |
| --- | --- | --- |
| DeepSeek | DeepSeek-V4-Flash-0731 | [DeepSeek-V4-Flash-0731](https://www.modelscope.cn/models/deepseek-ai/DeepSeek-V4-Flash-0731) |

### 1.4 Business Background

A customer builds an inference service based on the DeepSeek-V4-Flash model with an A3 dual-machine deployment architecture. The current service has two core pain points: first, model service processes frequently shut down abnormally and cannot be automatically recovered and restarted after faults, directly interrupting online services and severely affecting business continuity; second, model inference performance is weak and response speed is slow, failing to meet the latency and throughput requirements of the business side.

To resolve the preceding stability and performance bottlenecks, the MindIE Motor inference framework is planned to be introduced, together with the MemCache multi-level cache solution, to transform and optimize the original inference link. On one hand, the framework capability is used to achieve fast automatic recovery after service exceptions, ensuring fault self-healing; on the other hand, the multi-level cache mechanism is used to reuse inference KV caches, reducing repeated computing overhead, improving model inference throughput and reducing response latency overall, improving service performance, and supporting stable and efficient business operation.

### 1.5 Deployment Pain Points

The deployment documents of the current MindIE Motor solution are fragmented: the Motor, K8s, MindCluster, and MemCache multi-level KV cache deployment guides are independent and scattered, lacking a unified end-to-end handbook. Users need to splice multiple documents, align version dependencies, and sort out the component startup order on their own, resulting in a high entry barrier and a long implementation period.

## 2. Component Introduction

### 2.1 MindIE Motor Introduction

MindIE Motor is a high-performance scheduling framework of Ascend for large model inference. It supports fault self-healing and elastic scheduling, and can be combined with KV multi-level caching to reduce inference latency and improve service stability and throughput.

| Component / Module | Positioning and Core Functions | Key Features |
| :--- | :--- | :--- |
| **Coordinator (scheduler)** | Unified request entry and data flow hub, responsible for receiving, scheduling, and forwarding high-concurrency requests | OpenAI-compatible interfaces, request routing, load balancing scheduling (dispatching to the Prefill/Decode instance with the lowest load), global request management, and faulty instance isolation |
| **Controller (controller)** | Cluster status control and RAS decision center | Fault isolation/restart/self-healing, PD instance identity assignment and dynamic adjustment, status and Metrics reporting, and instance status push |
| **NodeManager (node manager)** | Node-level service management | Starts the native inference engine process of this node (vLLM/SGLang) and registers with the Controller, monitors subprocess health, and reports heartbeats |
| **Deployer (deployer)** | Reference scripts for service deployment in Kubernetes/Docker/Slurm scenarios | One-click start/stop, health probe configuration, log collection, and automatic container startup and environment variable configuration |

```text
                  ┌──────────────┐
  User requests ─▶ │  Coordinator │  (Endpoint / Router / Scheduler / RequestManager / InstanceManager)
                  └──────┬───────┘
                         │ forwarding
         ┌───────────────┼───────────────┐
         ▼               ▼               ▼
    Prefill instance  Decode instance  ... (multiple instances)
    (NodeManager + native inference engine vLLM/SGLang)
         ▲               ▲
         └───────┬───────┘
                 │ status control
          ┌──────┴───────┐
          │  Controller  │  (FaultManager / InsManager / EventPusher)
          └──────────────┘
                 │
          Deployer / MindCluster
```

Official link: [MindIE Motor code repository](https://gitcode.com/Ascend/MindIE-Motor)

### 2.2 MemCache Introduction

MemCache is a distributed KV Cache multi-level cache engine built by Ascend for large model inference. Based on the MemFabric high-speed transmission foundation, it supports HBM, DDR, and SSD to build layered storage pools, achieving cross-node KV cache sharing, hot/cold data automatic scheduling, cache eviction, and prefetching.

MemCache consists of two core components: MetaService and LocalService:

- **MetaService**: the cache cluster metadata management service, responsible for cache shard allocation, node online/offline awareness, and cache entry routing mapping.
- **LocalService**: the cache data carrying node, providing local media read/write capabilities and storing the real KV cache data.

Official link: [MemCache code repository](https://gitcode.com/Ascend/memcache)

## 3. Version Requirements

### 3.1 MindIE Motor+MemCache

Use the officially released MindIE Motor image, which has integrated the Motor + vLLM-Ascend + MemCache components.

Image link: [MindIE Motor image tags](https://quay.io/repository/ascend/mindie-motor?tab=tags) (select the required version)

### 3.2 MindCluster Version

Select version 26.0.0.

### 3.3 K8s Version

MindCluster 26.0.0 supports Kubernetes 1.17.x to 1.34.x (1.19.x or later is recommended).

The version matching relationship can be viewed on the MindCluster official website: [Environment Preparation](https://www.hiascend.com/document/detail/zh/mindcluster/2600/clustersched/dlug/docs/zh/scheduling/installation_guide/02_environment_setup.md)

## 4. Step-by-Step Deployment Tutorial

The deployment of MindIE Motor depends on Kubernetes and MindCluster as the prerequisite foundation environments:

- **Kubernetes**: provides container orchestration, resource scheduling, service lifecycle management, and fault self-healing capabilities, supporting the containerized deployment and elastic control of inference instances and cache components.
- **MindCluster**: provides hardware-layer capabilities for Ascend clusters, such as NPU resource management, device topology awareness, communication link management, and cluster status monitoring.

### 4.1 Prerequisites (K8s Installation)

RKE2 is the enterprise-level Kubernetes distribution released by Rancher (the community edition of RKE Government). It provides one-click scripts for fast K8s cluster deployment, balancing security compliance and simple deployment, supports Linux servers and Linux worker nodes, is managed by systemd, has the built-in containerd container runtime, and does not depend on Docker.

Official link: [RKE2 Quickstart](https://docs.rancher.cn/docs/rke2/install/quickstart)

**0) Disable the firewall**

```bash
systemctl stop firewalld && systemctl disable firewalld
```

**1) Confirm that the hostname of each node is correctly set and the names are not duplicated**

View the current host name:

```bash
hostname
```

Change the current host name:

```bash
hostnamectl set-hostname <xxx>
```

**2) Confirm that the time zone settings of all nodes are consistent**

View the current time:

```bash
date
```

**3) Set password-free access between nodes**

Generate a key pair on Node1, and append its own public key to `authorized_keys`:

```bash
# Generate a key pair; -N "" indicates an empty password, without interaction
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ""

# Append the local public key to authorized_keys
cat ~/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys
```

Node2, Node3, ... Noden each generate a key pair:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ""
```

On Node1, aggregate the public keys of all nodes, and distribute the merged `authorized_keys` to all nodes (before execution, ensure that Node1 can log in to each node password-free):

> [!NOTE] Note
> On the first execution, Node1 cannot yet log in to other nodes password-free, and the aggregation command prompts for the root password of each node. You can also use `ssh-copy-id` to complete the first public key distribution in batches, and then repeat the preceding commands for password-free access.

```bash
ssh root@xx.xx.xx.02 "cat ~/.ssh/id_ed25519.pub" >> ~/.ssh/authorized_keys
ssh root@xx.xx.xx.03 "cat ~/.ssh/id_ed25519.pub" >> ~/.ssh/authorized_keys
...
ssh root@xx.xx.xx.0n "cat ~/.ssh/id_ed25519.pub" >> ~/.ssh/authorized_keys

# Copy the merged authorized_keys to all nodes
scp ~/.ssh/authorized_keys root@xx.xx.xx.02:~/.ssh/
scp ~/.ssh/authorized_keys root@xx.xx.xx.03:~/.ssh/
...
scp ~/.ssh/authorized_keys root@xx.xx.xx.0n:~/.ssh/
```

> [!NOTE] Note
> `scp` uses overwrite semantics for same-named files, replacing the original `authorized_keys` of the target node entirely. If keys injected by the O&M team or cloud initialization already exist on a node, you are advised to back up the original file on the target node first (for example, `cp ~/.ssh/authorized_keys ~/.ssh/authorized_keys.bak`) before distribution.

Run the following command on all nodes to set the `.ssh` directory permissions:

```bash
chmod 700 ~/.ssh
chmod 600 ~/.ssh/authorized_keys
```

**4) Divide the K8s Master nodes and Node nodes**

> [!NOTE] Note
>
> - If there are no additional general-purpose computing resources as Master nodes, intelligent computing nodes can be used for deployment, and 1-3 nodes are recommended as Masters. For example, with 4 intelligent computing resources in total, 3 serve as Master nodes (also serving as Node nodes), and 1 serves only as a Node node.
> - Obtain rke2.zip through a trusted channel from the deployment implementer. You are advised to confirm the content of the `deploy-rke2.sh` script in the package before running it as root. If conditions permit, you can also refer to [RKE2 Quickstart](https://docs.rancher.cn/docs/rke2/install/quickstart) to use the official RKE2 installation method, with the installation version and verification values subject to the official release.

Run the following command on Node1 (the first Master node):

```bash
cd /xx/rke2
./deploy-rke2.sh \
--node-ip xx.xx.xx.01 \
--data-dir /data-rke2

# --data-dir is the data directory of rke2, which can be customized; just ensure that the directory exists
```

Run the following command on Node2:

```bash
cd /xx/rke2
./deploy-rke2.sh \
--server xx.xx.xx.01 \
--node-ip xx.xx.xx.02 \
--data-dir /data-rke2

# --server fills in the IP address of Node1, as the primary node of the Master nodes
# --data-dir is the data directory of rke2, which can be customized; just ensure that the directory exists
```

Install K8s on the other nodes in the same way. If a node is only a Node node and not a Master node, run the following command:

```bash
cd /xx/rke2
./deploy-rke2.sh \
--server xx.xx.xx.01 \
--node-ip xx.xx.xx.04 \
--agent \
--data-dir /data-rke2

# Add --agent to indicate that this node is only a Node node
```

After the installation succeeds, the following log is displayed:

```output
level=info msg="Running kube-apiserver --advertise-port=6443 ..."
```

**Environment variable settings**

Run the following command to set environment variables for using the kubectl command:

```bash
source ~/.bashrc
```

> [!NOTE] Note
> `source ~/.bashrc` only loads the existing environment variable configuration of the current user. The kubectl-related configuration must be written into `~/.bashrc` in advance (such as `export KUBECONFIG=<kubeconfig path>` and `export PATH=$PATH:<kubectl directory>`) to take effect. The paths are subject to the actual installation output (usually `/etc/rancher/rke2/rke2.yaml` and `/var/lib/rancher/rke2/bin`).

**Check whether K8s is installed successfully**

```bash
kubectl get nodes
```

The returned result is as follows:

```output
NAME            STATUS   ROLES                       AGE     VERSION
rke2-server-1   Ready    control-plane,etcd,master   5h39m   v1.26.4+rke2r1
```

If all nodes are in the Ready state, the installation is successful.

**5) Environment cleanup when K8s installation fails**

```bash
# Uninstall
/usr/local/bin/rke2-uninstall.sh

# Clean up data (replace with the --data-dir directory set during deployment)
rm -rf /data-rke2/*

# Clean up container residuals
pkill -f '/var/lib/rancher/rke2/bin/containerd'
```

### 4.2 Prerequisites (MindCluster Installation)

The following is the list of components to be installed:

| Component | Image Name | Image Tag | Node for Pulling the Image |
| --- | --- | --- | --- |
| Volcano | `volcanosh/vc-scheduler`<br>`volcanosh/vc-controller-manager` | Select the image as needed:<br>v1.7.0-v26.0.0<br>v1.9.0-v26.0.0 | Management node |
| Ascend Operator | `ascend-operator` | v26.0.0 | Management node |
| Infer Operator | `infer-operator` | v26.0.0 | Management node |
| ClusterD | `clusterd` | v26.0.0 | Management node |
| NodeD | `noded` | v26.0.0 | Compute node |
| NPU Exporter | `npu-exporter` | v26.0.0 | Compute node |
| Ascend Device Plugin | `ascend-k8sdeviceplugin` | v26.0.0 | Compute node |

> [!NOTE] Note
> The management node is the K8s Master node, and the compute node is the K8s Node node.

**0) Install Ascend Docker Runtime**

Before installing the preceding components, the Ascend Docker Runtime component must be installed on **all compute nodes** first.

Docker Runtime package download: [Obtaining Software Packages](https://www.hiascend.com/document/detail/zh/mindcluster/2600/clustersched/dlug/docs/zh/scheduling/installation_guide/03_installation/manual_installation/00_obtaining_software_packages.md)

![Ascend Docker Runtime package download page](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/05-docker-runtime-download.png)

Install and deploy according to the **Installing Ascend Docker Runtime in Containerd Scenarios** section:

Link: [Installing Ascend Docker Runtime](https://www.hiascend.com/document/detail/zh/mindcluster/2600/clustersched/dlug/docs/zh/scheduling/installation_guide/03_installation/manual_installation/02_ascend_docker_runtime.md)

![Installing Ascend Docker Runtime in Containerd scenarios](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/06-ascend-docker-runtime-install.png)

**1) Download the MindCluster component image files (starting the component services in container mode)**

Download link: [Preparation Before Installation >> Preparing Images](https://www.hiascend.com/document/detail/zh/mindcluster/2600/clustersched/dlug/docs/zh/scheduling/installation_guide/03_installation/manual_installation/01_preparing_for_installation.md)

![MindCluster preparing images](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/07-mindcluster-prepare-images.png)

**2) Download the deploy YAML files of the component images**

Download on the "Obtaining Software Packages >> Downloading Software Packages" page:

Link: [Downloading Software Packages](https://www.hiascend.com/document/detail/zh/mindcluster/2600/clustersched/dlug/docs/zh/scheduling/installation_guide/03_installation/manual_installation/00_obtaining_software_packages.md#%E4%B8%8B%E8%BD%BD%E8%BD%AF%E4%BB%B6%E5%8C%85)

![Downloading the component deploy yaml files](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/08-mindcluster-download-packages.png)

**3) Place the downloaded component package files on the corresponding management nodes (K8s Master nodes) and compute nodes (K8s Node nodes)**

The image import commands are as follows (the tar package name is subject to the actually downloaded file name):

```bash
# Management node
ctr -n k8s.io images import scheduler.tar --all-platforms
ctr -n k8s.io images import manager.tar --all-platforms
ctr -n k8s.io images import operator.tar --all-platforms
ctr -n k8s.io images import infer_operator.tar --all-platforms
ctr -n k8s.io images import clusterd.tar --all-platforms

# Compute node
ctr -n k8s.io images import noded.tar --all-platforms
ctr -n k8s.io images import npu_exporter.tar --all-platforms
ctr -n k8s.io images import k8sdeviceplugin.tar --all-platforms
```

**4) Execute the steps according to the official guide**

Create node labels >> Create users >> Create log directories >> Create namespaces

Link: [Creating Node Labels](https://www.hiascend.com/document/detail/zh/mindcluster/2600/clustersched/dlug/docs/zh/scheduling/installation_guide/03_installation/manual_installation/01_preparing_for_installation.md#%E5%88%9B%E5%BB%BA%E8%8A%82%E7%82%B9%E6%A0%87%E7%AD%BE)

![MindCluster creating node labels](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/09-mindcluster-node-labels.png)

**5) Run the MindCluster components**

Query the loaded image list:

```bash
crictl images
```

For example:

```output
swr.cn-south-1.myhuaweicloud.com/ascendhub/ascend-operator:v26.0.0
swr.cn-south-1.myhuaweicloud.com/ascendhub/infer-operator:v26.0.0
swr.cn-south-1.myhuaweicloud.com/ascendhub/clusterd:v26.0.0
```

Use the correct `image name:version` to replace the image URL in the K8s deployment YAML:

After `vi xxx.yaml`, enter `/url`, press Enter > find the corresponding URL and replace it. Then run the following command to run the component container. Take operator as an example; the other components are installed in the same way:

```bash
# Install
kubectl apply -f ascend-operator-v26.0.0.yaml

# Query the component status; Running indicates a successful installation
kubectl -n mindx-dl get pods
```

**6) Common K8s commands**

```bash
kubectl -n xxx get pods                        # Query the pod list
kubectl -n mindx-dl logs xxx-5d98d5f45d-nplnr  # Query pod logs
kubectl delete -f xxx-v1.9.0.yaml              # Completely delete the pod + yaml configuration
kubectl delete pod xxx -n xxx                  # Delete only the pod; the pod is automatically restarted after deletion
kubectl create ns xxx                          # Create a namespace
```

### 4.3 Motor+MemCache Solution Deployment

**1) Download the Motor deployment scripts + required image files to the server directory**

- Deployment script link: [MindIE Motor deployment script repository](https://gitcode.com/Ascend/MindIE-Motor).
- Enter the `examples` folder and download the current directory.

![Downloading the MindIE Motor examples directory](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/10-motor-examples-download.png)

- Image download link: [MindIE Motor image tags](https://quay.io/repository/ascend/mindie-motor?tab=tags) (select the required version)

**2) Use deploy.py in the deployer folder to generate user_config.json and env.json**

In the `examples/deployer/config_tool` directory:

- `run_dp_template_prefill.sh`: the prefill node startup script template.
- `run_dp_template_decode.sh`: the decode node startup script template.

Replace the content of the preceding two template files with the Prefill/Decode startup script content you actually use (including the MemCache configuration).

![prefill/decode template files in the config_tool directory](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/11-config-tool-templates.png)

Then return to the `examples/deployer` directory and run the following script to automatically generate `user_config.json` and `env.json`:

```bash
python3 deploy.py --mode general_config --deploy-scenario separate --hardware-type A3
```

The configuration files are generated in the `config_tool/output_config` directory. Open the generated `user_config.json` and manually complete two modifications:

1. Modify the model weight path (`weight_mount_path`) and the image address (`image_name`).
2. At the outermost level of the file (at the same level as `motor_deploy_config`), add `kv_cache_store_config` (`general_config` does not automatically generate this field; on the Atlas 800I A3 SuperPoD server, `"local_service_mode": "standalone"` must be explicitly set to enable the independent LocalService):

   ```json
   {
     "version": "v2.0",
     "motor_deploy_config": { ... },
     "kv_cache_store_config": {
       "backend": "memcache",
       "local_service_mode": "standalone"
     }
   }
   ```

**3) MemCache configuration**

Modify `mmc-local-standalone.conf` and `mmc-local-inprocess.conf` in the `examples/deployer/startup/roles/kv_store_backends/memcache` directory.

![MemCache configuration files](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/12-memcache-config-files.png)

> **Note**: The Atlas 800I A3 SuperPoD server uses the `standalone` mode, and the two conf files have different responsibilities: `mmc-local-inprocess.conf` is the client configuration of the vLLM worker. Under standalone on the Atlas 800I A3 SuperPoD server, keep `dram.size = 0GB`, `storage.enabled = false`, and `ubsio.disk.path` empty; `mmc-local-standalone.conf` is the configuration of the independent LocalService, which opens the DRAM pool and SSD, with `ubsio.standalone.device_count` set to `1`. Fill in the protocol based on the hardware: the Atlas 800I A2 inference server uses `device_rdma`, the Atlas 800I A3 SuperPoD server uses `device_sdma`, and the Device UB of the Ascend 950PR&950DT products uses `device_urma` in both inprocess and standalone modes; both conf files in standalone must configure this protocol.

For the detailed MemCache configuration, see [KV Pooling Capability](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md)

**4) Start the model**

Create the Motor namespace:

```bash
kubectl create ns mindie-motor
```

Modify `job_id` in the `user_config.json` file to the namespace name of the Motor deployment:

![job_id configuration example in user_config.json](../../../../../zh/user_guide/deployment/cases/K8S_Motor_Memcache/img/13-user-config-job-id.png)

```json
"job_id": "mindie-motor",
```

In the `examples/deployer` directory, run the following command on the primary Master node of the cluster to start the model service with one click:

```bash
python3 deploy.py --config_dir <*directory where user_config.json and env.json are placed*>
```

If the command indicates that the Inference TLS or API Key security pre-check failed, see [Pre-deployment Security Check](../../k8s/README.md#deployment-security-precheck) to complete the security configuration. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command.

When the deployment command is complete, `all deploy end.` and `Deploy complete.` appear in the log.

**5) Verify the service**

View the service status:

```bash
kubectl get pods -n mindie-motor -o wide
```

After all Pods are in the Running (or Completed) state, you can verify the inference service. When inference TLS is enabled, use an HTTPS address and `curl --cacert` according to the [HTTPS verification method](../../k8s/README.md#verify-inference-tls). The following HTTP example applies to an isolated test environment with inference TLS disabled.

```bash
curl -X POST http://<master_node_ip>:31015/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<served_model_name>",
    "messages": [{"role": "user", "content": "who are you?"}],
    "max_tokens": 36,
    "stream": true
  }'
```

- If `{"error":{"message":"Service is not available","type":"Service Unavailable","param":null,"code":503}}` is returned, the service is not ready yet, mostly because P/D or the Coordinator is not fully ready. Wait and retry, and check the logs of each Pod.
- If streaming JSON is returned, inference is working normally.

**6) Clean up the environment**

If the model service deployment fails and the Motor environment needs to be cleaned up for redeployment, run the following command in the `examples/deployer` directory:

```bash
bash delete.sh xxx   # xxx is the name of the namespace where the model service is deployed
```
