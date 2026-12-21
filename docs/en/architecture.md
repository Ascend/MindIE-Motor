
# MindIE Motor Introduction

**MindIE Motor** is a request scheduling framework for distributed inference of large language models (LLMs), such as **PD disaggregation inference** (separation of the Prefill and Decode phases). Through an open and scalable inference service platform architecture, MindIE Motor connects to the [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend) and [SGLang](https://github.com/sgl-project/sglang) native inference engines, aiming to meet the high-performance inference requirements of LLMs.

>[!NOTE] Note
>MindIE Motor's software positioning and basic functions remain unchanged. It connects to the vLLM-Ascend and SGLang native inference engines.

## Core Capabilities

MindIE Motor primarily provides the following two capabilities:

- **PD disaggregation request scheduling**: mainly distributes external client requests to the Prefill/Decode instance with the lowest load, thus achieving **load balancing**.
- **RAS (Reliability, Availability and Serviceability)**: enhances the **reliability, availability, and serviceability** of the PD disaggregation service.

## System Architecture

The interaction architecture of MindIE Motor and its peripheral components is shown in Figure 1, illustrating the cooperative invocation relationships among the four modules of Coordinator, Controller, Deployer, and NodeManager, as well as the external inference engine interfaces.

**Figure 1 MindIE Motor architecture diagram**

![Architecture diagram](./imgs/MindIE_Motor_Architecture.png)

## Key Components and Modules

The core components of MindIE Motor are defined as follows:

### Coordinator

As the **unified entry point** for user inference requests, it receives high-concurrency requests, performs request scheduling, management, and forwarding, and serves as the data flow hub of the entire cluster.

- **Endpoint**: provides RESTful APIs externally, including the data-plane OpenAI API and management-plane APIs such as health probes and metrics.
- **Router**: provides request routing and forwarding capabilities.
- **Scheduler**: load balancing scheduler.
- **RequestManager**: request manager, responsible for collecting and managing global request information.
- **InstanceManager**: synchronizes instance health status, assists load balancing scheduling, and isolates faulty instances.

### Controller

As the **status controller and decision-making brain** of the cluster, it is responsible for global service status management and RAS capability decision-making.

- **FaultManager**: fault management module, responsible for receiving fault reports and performing operations such as isolation, restart, and self-healing recovery.
- **InstanceManager**: maintains instance registration information and health status, manages transitions among the instance lifecycle states (initial, inactive, active, paused, and deleted), handles fault isolation and recovery workflows, and synchronizes persistent state with ETCD.
- **InstanceAssembler**: handles instance registration and assembly, waits for Pods to become ready, dispatches startup commands, and performs recovery after re-registration.
- **CCAEReporter**: O&M management information reporting, which synchronizes instance status and Metrics information to O&M management platforms such as [CCAE](https://www.hiascend.com/software/ccae).
- **EventPusher**: event pusher, which synchronizes instance status information to the Coordinator.

### Deployer

Reference scripts for Kubernetes-based inference **service deployment**, providing capabilities such as service startup, shutdown, and elastic scaling.

- **Deploy**: a one-click tool for service startup and shutdown scripts.
- **Probe**: [health probe](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/) configuration script.
- **LogCollector**: Kubernetes log collection script.
- **BootHelper**: container startup script that automatically configures environment variables.

### NodeManager

 Node-level service manager, providing the following capabilities:

- **Node-level service process startup**: registers with the Controller, obtains an instance identity, and directly starts the native vLLM or SGLang process on the local node.
- **Node-level health status management**: monitors the status of inference service subprocesses and reports health status and heartbeats to the Controller.

### Peripheral Components

- **[vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)**: native inference engine, providing model instance acceleration capabilities. For the supported scope, see [Supported Inference Engines](./user_guide/supported_inference_engines.md).
- **[SGLang](https://github.com/sgl-project/sglang)**: native inference engine, providing model instance acceleration capabilities. For the supported scope, see [Supported Inference Engines](./user_guide/supported_inference_engines.md).
- **[MindCluster](https://gitcode.com/Ascend/mind-cluster)**: Ascend cluster enablement component, providing underlying Kubernetes support capabilities, PD disaggregation CRDs, and supporting operators.
- **[CCAE](https://www.hiascend.com/software/ccae)** (optional): a visualized O&M platform that integrates computing, storage, and network resources.
