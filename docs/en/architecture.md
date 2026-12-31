# MindIE Motor Introduction

**MindIE Motor** is a request scheduling framework for distributed inference of large language models (LLMs), such as **PD-disaggregated inference** (separating the Prefill and Decode phases). Through an open, extensible inference service platform architecture, MindIE Motor integrates the [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend) and [SGLang](https://github.com/sgl-project/sglang) native inference engines, aiming to meet the high-performance inference needs of large language models.

>[!NOTE] Note
>MindIE Motor's software positioning and basic functions remain unchanged, integrating the vLLM-Ascend and SGLang native inference engines.

## Core Capabilities

MindIE Motor mainly provides the following two capabilities:

- **PD-disaggregated request scheduling**: mainly dispatches external client requests to the least-loaded Prefill/Decode instances, acting as a **load balancer**.
- **RAS (Reliability, Availability and Serviceability)**: enhances the **reliability, availability, and serviceability** of PD-disaggregated services.

## System Architecture

The interaction architecture between MindIE Motor and its surrounding components is shown in Figure 1, which shows the cooperative call relationships of the four modules — Coordinator, Controller, Deployer, NodeManager — and the external inference engine interfaces.

**Figure 1 MindIE Motor architecture**

![Architecture](../zh/imgs/MindIE_Motor_Architecture.png)

## Key Components and Modules

The core components of MindIE Motor are defined as follows:

### Coordinator

As the **unified entry** for user inference requests, it receives high-concurrency requests and performs request scheduling, management, and forwarding. It is the data flow hub of the entire cluster.

- **Endpoint**: provides RESTful interfaces externally, including the business-plane OpenAI interface; management-plane interfaces: health probes, Metrics, and so on.
- **Router**: provides request routing and forwarding.
- **Scheduler**: the load balancing scheduler.
- **RequestManager**: the request manager, responsible for the statistics and management of global request information.
- **InstanceManager**: synchronizes instance health states, assists load balancing scheduling, and isolates faulty instances.

### Controller

As the cluster's **state controller and decision-making brain**, it is responsible for global business state management and RAS capability decisions.

- **FaultManager**: the fault management module, responsible for receiving fault reports and performing isolation, restart, and self-healing recovery operations.
- **InsManager**: the instance manager, responsible for assigning and dynamically adjusting PD instance identities (Prefill or Decode).
- **EventPusher**: the event pusher, synchronizing instance state information to the Coordinator.

### Deployer

A Kubernetes-based inference **service deployment** reference script set, providing service start, stop, and elastic scaling capabilities.

- **Deploy**: one-click service start and stop script tools.
- **Probe**: [health probe](https://kubernetes.io/zh-cn/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/) configuration scripts.
- **LogCollector**: Kubernetes log collection scripts.
- **BootHelper**: the container startup script, configuring environment variables automatically.
- **CCAE Reporter** (optional): a separately deployed northbound adaptation service that reports the Controller's instance states, alarms, and Metrics to O&M management platforms such as CCAE; it does not start with Controller / Coordinator.

### NodeManager

The node-level service manager, providing the following capabilities:

- **Node-level service process startup**: registers with the Controller, obtains the instance identity, and directly starts the native vLLM or SGLang process on this node.
- **Node-level health state management**: monitors the inference service subprocess states, and reports health states and heartbeats to the Controller.

### Surrounding Components

- **[vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)**: the native inference engine, providing model instance acceleration. For the supported scope, see [supported inference engines](./user_guide/supported_inference_engines.md).
- **[SGLang](https://github.com/sgl-project/sglang)**: the native inference engine, providing model instance acceleration. For the supported scope, see [supported inference engines](./user_guide/supported_inference_engines.md).
- **[MindCluster](https://gitcode.com/Ascend/mind-cluster)**: the Ascend cluster enablement component, providing underlying Kubernetes support, PD disaggregation CRDs, and the supporting Operator.
- **[CCAE](https://www.hiascend.com/software/ccae)** (optional): Huawei's compute-storage-network integrated O&M visualization platform.
