
# MindIE Motor简介

**MindIE Motor**是面向大语言模型（LLM）分布式推理，如**PD分离推理**（Prefill与Decode阶段分离）的请求调度框架。MindIE Motor通过开放、可扩展的推理服务化平台架构，对接[vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)和[SGLang](https://github.com/sgl-project/sglang)原生推理引擎，旨在满足大语言模型的高性能推理需求。

>[!NOTE] 说明
>MindIE Motor的软件定位与基本功能保持不变，对接vLLM-Ascend与SGLang原生推理引擎。

## 核心能力

MindIE Motor主要提供以下两个方面的能力：

- **PD分离的请求调度**：主要将外部的客户请求分发到负载最低的Prefill/Decode实例上，起到**负载均衡**的作用。
- **RAS（Reliability, Availability and Serviceability）**：增强PD分离服务的**可靠性、可用性和可服务性**。

## 系统架构

MindIE Motor与周边组件交互架构如图1所示，展示Coordinator、Controller、Deployer、NodeManager四大模块的协作调用关系及对外推理引擎接口。

**图1 MindIE Motor架构图**

![架构图](./imgs/MindIE_Motor_Architecture.png)

## 关键组件与模块说明

MindIE Motor核心组件定义如下：

### Coordinator

作为用户推理请求的**统一入口**，负责接收高并发请求，执行请求调度、管理与转发，是整个集群的数据流枢纽。

- **Endpoint**：对外提供RESTful接口，包括业务面接口OpenAI接口；管理面接口：健康探针、Metrics等。
- **Router**：提供请求路由转发能力。
- **Scheduler**：负载均衡调度器。
- **RequestManager**：请求管理器，负责请求全局信息的统计与管理。
- **InstanceManager**：同步实例的健康状态，辅助负载均衡调度，隔离故障实例。

### Controller

作为集群的**状态管控器和决策大脑**，负责全局业务状态管控及RAS能力决策。

- **FaultManager**：故障管理模块，负责接收故障上报并执行隔离、重启、自愈恢复等操作。
- **InstanceManager**：维护实例注册信息与健康状态，管理实例在初始化、不可用、可用、暂停和删除状态之间的转换，执行故障隔离与恢复流程，并同步 ETCD 持久化状态。
- **InstanceAssembler**：负责实例注册与组装、等待Pod就绪、下发启动命令以及重注册恢复。
- **CCAEReporter**：运维管理信息上报，将实例状态及Metrics信息同步至[CCAE](https://www.hiascend.com/software/ccae)等运维管理平台。
- **EventPusher**：事件推送器，同步实例状态信息给Coordinator。

### Deployer

基于Kubernetes的推理**服务部署**参考脚本，提供服务启动、停止、弹性伸缩等能力。

- **Deploy**：一键启动服务、停止脚本工具。
- **Probe**：[健康探针](https://kubernetes.io/zh-cn/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)配置脚本。
- **LogCollector**：Kubernetes日志收集脚本。
- **BootHelper**：容器启动脚本，自动配置环境变量。

### NodeManager

 节点级服务管理器，提供如下能力：

- **节点级服务进程启动**：向Controller注册，获取实例身份，并直接拉起本节点的原生vLLM或SGLang进程。
- **节点级健康状态管理**：监控推理服务子进程状态，并向Controller上报健康状态和心跳。

### 周边组件

- **[vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)**：原生推理引擎，提供模型实例加速能力。支持范围见[支持的推理引擎](./user_guide/supported_inference_engines.md)。
- **[SGLang](https://github.com/sgl-project/sglang)**：原生推理引擎，提供模型实例加速能力。支持范围见[支持的推理引擎](./user_guide/supported_inference_engines.md)。
- **[MindCluster](https://gitcode.com/Ascend/mind-cluster)**：昇腾集群使能组件，提供Kubernetes底层支持能力，PD分离CRD和配套Operator。
- **[CCAE](https://www.hiascend.com/software/ccae)**（可选）：华为算存网一体化运维可视化平台。
