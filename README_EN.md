<!-- The complete wordmark below serves as the README title. -->
<!-- markdownlint-disable-file MD041 -->

<p align="center">
    <img alt="MindIE Motor" src="./docs/en/assets/mindie-motor-logo.svg" width="100%">
</p>

<div align="center">

<a href="https://www.hiascend.com/forum/"><img alt="Community: MindIE Motor" src="./docs/en/assets/badges/community.svg" width="218" height="28"></a>
<a href="./LICENSE.md"><img alt="License: MulanPSL 2" src="./docs/en/assets/badges/license.svg" width="174" height="28"></a>
<a href="https://mindie-motor.readthedocs.io/"><img alt="Docs: Read the Docs" src="./docs/en/assets/badges/docs.svg" width="176" height="28"></a>
<a href="https://zread.ai/Ascend/MindIE-Motor"><img alt="Zread: Ask AI" src="./docs/en/assets/badges/zread.svg" width="147" height="28"></a>
<a href="https://deepwiki.com/Ascend/MindIE-Motor"><img alt="DeepWiki: Ask AI" src="./docs/en/assets/badges/deepwiki.svg" width="172" height="28"></a>

</div>

## ✨ Latest News

- [2026.11.11]: 🚀 MindIE Motor 3.3.0b1 released, bundled with vLLM-Ascend 0.32 RC version
- [2026.10.28]: 🚀 MindIE Motor 3.2.0 released, bundled with vLLM-Ascend 0.30.0
- [2026.10.28]: 🚀 Optimized the Docker-only deployment solution, greatly simplifying the deployment process
- [2026.10.28]: 🚀 Support deploying inference services across super nodes on Ascend 950PR & 950DT products
- [2026.10.28]: 🚀 Support card-level scale-in in fault scenarios, where faulty cards exit the service and the remaining cards continue inference
- [2026.10.28]: 🚀 Support HPA-based automatic scaling, adjusting the ratio of Prefill and Decode instances based on business traffic
- [2026.08.19]: 🚀 MindIE Motor 3.1.0 released, bundled with vLLM-Ascend 0.23.0
- [2026.08.19]: 🚀 The code repository was renamed from MindIE PyMotor to MindIE Motor
- [2026.08.19]: 🚀 Support the SGLang inference engine
- [2026.08.19]: 🚀 Support integration with the MemCache pooling backend to improve KV Cache utilization
- [2026.08.19]: 🚀 Support deploying inference services on Ascend 950PR & 950DT product series
- [2026.08.19]: 🚀 Support D2D weight loading, where the restarted engine loads weights from memory to shorten service startup time
- [2026.03]: 🚀 MindIE Motor officially open sourced

## ℹ️ Introduction

MindIE Motor is a request scheduling framework for distributed inference of large language models, providing one-click PD disaggregation and PD aggregation deployment. Based on a cloud-native plug-in architecture, it integrates the native engines of [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend) and [SGLang](https://github.com/sgl-project/sglang), and combines high-performance scheduling with load balancing to build highly available and scalable large-scale inference services.

<a href="./docs/en/imgs/MindIE-Motor-architecture-en.png" title="Click to view the full-size image">
<img src="./docs/en/imgs/MindIE-Motor-architecture-en.png" alt="MindIE Motor architecture" width="100%"/>
</a>

## 🗺️ Roadmap

- 2026 Q3: [Issue link](https://gitcode.com/Ascend/MindIE-Motor/issues/350) ✅ (completed)
- 2026 Q4: [Issue link](https://gitcode.com/Ascend/MindIE-Motor/issues/849) 🚧 (in development)

<a id="service-deployment"></a>

## 🖥️ Service Deployment

The recommended deployment solutions are shown in the table below. For the full set of deployment solutions (PD aggregation, cloud platform, Slurm, and other scenarios), see [Full Deployment Method Description](./docs/en/user_guide/deployment/README.md).

<p style="font-size:0;line-height:0"><img alt="Deployment solution comparison table" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-label.svg" width="8.86%"><img alt="k8s cluster deployment" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-k8s.svg" width="30.36%"><img alt="docker only deployment, including cloud platform scenarios" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-docker.svg" width="30.36%"><img alt="coordinator only deployment" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-coordinator.svg" width="30.36%"><img alt="Deployment tutorial" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-doc-label.svg" width="8.86%"><a href="./docs/en/user_guide/deployment/README.md#k8s-pd-disaggregation"><img alt="View k8s cluster deployment tutorial" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-doc-k8s.svg" width="30.36%"></a><a href="./docs/en/user_guide/deployment/docker/host/pd_disaggregation_deployment.md"><img alt="View docker only deployment tutorial" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-doc-docker.svg" width="30.36%"></a><a href="./docs/en/user_guide/deployment/standalone.md"><img alt="View coordinator only deployment tutorial" style="vertical-align:top" src="./docs/en/imgs/deploy/deploy-doc-coordinator.svg" width="30.36%"></a></p>
<table>
         <tr><th id="commonly-used-models" style="font-size:18px" align="center" colspan="5">🤖 Commonly Used Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2</th>
          <th align="center">Atlas 800I A3</th>
          <th align="center">Ascend 950PR & 950DT products</th>
          <th align="center">Adaptation status</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V4-Flash</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v3.1/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.3-Flash</td><td align="center"><a href="./model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.3</td><td align="center"><a href="./model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.2</td><td align="center"><a href="./model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.2/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>GLM-5.1</td><td align="center"><a href="./model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.1/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Kimi K3.1 PRO</td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td><td align="center">Pending adaptation (expected in December)</td></tr>
        <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">Completed</td></tr>
       <tr><td>Qwen3-235B</td><td align="center"><a href="./model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">Completed</td></tr>
        <tr><td colspan="5">The adaptation status is subject to the MindIE Motor configuration links in this table.</td></tr>
      </table>

## ⚙️ Feature Introduction

For the coverage of engines and deployment methods, see [Supported Features List](./docs/en/user_guide/features/supported_features.md). The table below lists only the main capability entry points.

<table>
  <tr>
    <td valign="top">
      <table>
        <tr><th style="font-size:18px" align="center" colspan="2">⚡ Extreme Performance</th></tr>
        <tr><td align="left" width="320">PD disaggregation</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/pd_disaggregation.md">link</a></td></tr>
        <tr><td align="left" width="320">EPD disaggregation (multimodal)</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/EPD_disaggregation.md">link</a></td></tr>
        <tr><td align="left" width="320">KV Cache affinity scheduling</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kvcache_affinity.md">link</a></td></tr>
        <tr><td align="left" width="320">Agent Hint session affinity and scheduling</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/agent_hint.md">link</a></td></tr>
        <tr><td align="left" width="320">Dynamic bucket scheduling</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/dynamic_bucket.md">link</a></td></tr>
        <tr><td align="left" width="320">Mooncake KV Cache pooling backend</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kv_cache_store/mooncake.md">link</a></td></tr>
        <tr><td align="left" width="320">MemCache KV Cache pooling backend</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kv_cache_store/memcache.md">link</a></td></tr>
        <tr><td align="left" width="320">Yuanrong KV Cache pooling backend</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kv_cache_store/yuanrong.md">link</a></td></tr>
        <tr><td align="left" width="320">UCM KV Cache pooling backend</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kv_cache_store/ucm.md">link</a></td></tr>
        <tr><td align="left" width="320">max_tokens adaptation</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/max_tokens_adaptation.md">link</a></td></tr>
      </table>
    </td>
    <td class="gap" width="24" style="border:none;padding:0;background:transparent"><img alt="" src="./docs/en/imgs/gap.png" width="24" height="1"></td>
    <td valign="top">
      <table>
        <tr><th style="font-size:18px" align="center" colspan="2">🛡️ Stability and Reliability</th></tr>
        <tr><td align="left" width="320">Request rescheduling</td><td align="center" width="72"><a href="./docs/en/user_guide/features/fault_tolerance/request_rescheduler.md">link</a></td></tr>
        <tr><td align="left" width="320">Scale-in P while preserving D</td><td align="center" width="72"><a href="./docs/en/user_guide/features/fault_tolerance/scale_p2d.md">link</a></td></tr>
        <tr><td align="left" width="320">Active/standby switchover</td><td align="center" width="72"><a href="./docs/en/user_guide/features/fault_tolerance/standby.md">link</a></td></tr>
        <tr><td align="left" width="320">Abnormal instance restart</td><td align="center" width="72"><a href="./docs/zh/design/fault_tolerance/overview.md">link</a></td></tr>
        <tr><td align="left" width="320">KV pooling migration capability</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md">link</a></td></tr>
        <tr><td align="left" width="320">Simulated inference health probing</td><td align="center" width="72"><a href="./docs/en/user_guide/features/fault_tolerance/sim_inference.md">link</a></td></tr>
        <tr><td align="left" width="320">Service rate limiting</td><td align="center" width="72"><a href="./docs/en/user_guide/features/fault_tolerance/rate_limiting.md">link</a></td></tr>
        <tr><td align="left" width="320">RAS monitor service health monitoring</td><td align="center" width="72"><a href="./examples/features/fault_tolerance/ras_monitor/readme.md">link</a></td></tr>
        <tr><td align="left" width="320">Automatic elastic scaling</td><td align="center" width="72"><a href="./docs/en/user_guide/features/scaling_deployment/auto_scaling.md">link</a></td></tr>
        <tr><td align="left" width="320">Manual scaling</td><td align="center" width="72"><a href="./docs/en/user_guide/features/scaling_deployment/manual_scaling.md">link</a></td></tr>
        <tr><td align="left" width="320">Container snapshot</td><td align="center" width="72"><a href="./docs/en/user_guide/features/scaling_deployment/container_snapshot.md">link</a></td></tr>
        <tr><td align="left" width="320">D2D weight loading</td><td align="center" width="72"><a href="./docs/en/user_guide/features/scaling_deployment/startup_acceleration.md">link</a></td></tr>
        <tr><td align="left" width="320">Data obfuscation inference (PMCC)</td><td align="center" width="72"><a href="./docs/en/user_guide/features/maintenance_testing_security/data_obfuscation.md">link</a></td></tr>
        <tr><td align="left" width="320">Precision detection</td><td align="center" width="72"><a href="./docs/en/user_guide/features/maintenance_testing_security/precision_detection.md">link</a></td></tr>
        <tr><td align="left" width="320">Request latency tracing</td><td align="center" width="72"><a href="./docs/en/user_guide/features/maintenance_testing_security/tracing.md">link</a></td></tr>
      </table>
    </td>
  </tr>
</table>

## 🚀 Quick Start

- **Image acquisition**: Click the [link](https://www.hiascend.com/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4), switch to the "Image Download" tab, and obtain the official complete MindIE Motor image.
- **Environment preparation**: For software and hardware preparation before installation, see [Environment Preparation](./docs/en/user_guide/environment_preparation.md).
- **Quick deployment**: For service startup, API invocation, precision and performance testing, and service shutdown, see [Quick Deployment](./docs/en/user_guide/quick_start.md).

## 📦 Installation Guide

### Hardware Configuration

**Node Description**

- **General-purpose compute node**: Centered on the CPU with strong versatility, responsible for conventional logic tasks such as instance management and request scheduling.
- **Intelligent compute node**: Centered on AI chips such as NPU / GPU, excelling at large-scale parallel computing and responsible for heavy-load AI tasks such as model inference.
- **Collaboration method**: The general-purpose compute node is responsible for instance management and request scheduling, while the intelligent compute node is responsible for model inference, with the two dividing responsibilities and collaborating. The general-purpose compute node is optional; when it is not configured, the Controller, Coordinator, and inference engine all run on the intelligent compute node.

> **Deployment recommendation**: The inference engine (such as vLLM) is deployed on the intelligent compute node; the Controller and Coordinator are preferably deployed on the general-purpose compute node.

**Configuration Requirements**

| Node Type | Configuration Item | Recommended Configuration | Minimum Requirements |
| --- | --- | --- | --- |
| General-purpose computing | CPU core count and frequency | 2 × 48 cores, 2.6 GHz | 20 cores |
| General-purpose computing | Memory (DRAM) | 8 × 32 GB (256 GB in total) | 8 GB |
| Intelligent computing | CPU core count and frequency | 128 cores | 64 cores |
| Intelligent computing | Memory (DRAM) | 1,000 GB | 256 GB |
| General-purpose computing, intelligent computing | Hard disk | 12 × 1,920 GB SATA SSD (6 Gb/s) | No explicit limit |

> The minimum CPU requirement for general-purpose computing is calculated by the number of instances. Each Controller instance requires 4 cores, and each Coordinator instance requires 16 cores, totaling 20 cores when one instance of each is deployed.

### Component Description

| Component | Version Requirement | Description |
| --- | --- | --- |
| Docker | 18.x.x or later | Host machine container |
| Python | 3.11 or later | Host machine runtime environment |
| Kubernetes | 1.17.x or later | Cluster orchestration platform |

> The host machine must have Docker and Python installed; the cluster must run Kubernetes.

### Image Installation

For the build steps based on the vLLM-Ascend or SGLang base image, see [Preparing the MindIE Motor Image](./docs/en/user_guide/maintenance/build_motor_image_from_vllm_ascend.md).

## 🔀 Release Notes

For the version 3.3.0 release notes, see [English](./docs/en/release_note_motor_en.md) or [中文](./docs/zh/release_note_motor.md).

## 🛠️ Contribution Guide

For the contribution process, see [Contribution Guide](./contributing_en.md).

Do not report security issues in public issues. Contact the maintainers according to [Security Issue Feedback](./security_en.md).

## 🤝 Contact Us

If you have any community contribution ideas (code merging, bug feedback, issue progress tracking, topic discussion, etc.), you are welcome to join the community communication group or privately message the community administrator. We will assist you throughout the entire contribution process.

<table>
  <tr>
    <td align="center" width="33%">
      <img src="./docs/en/imgs/community-repo-owner.jpg" alt="Community code repository owner" width="220"><br>
      <b>Community code repository owner</b>
    </td>
    <td align="center" width="33%">
      <img src="./docs/en/imgs/community-wechat-group.jpg" alt="Community open source communication group" width="220"><br>
      <b>Community open source communication group</b>
    </td>
    <td align="center" width="33%">
      <img src="./docs/en/imgs/community-admin.jpg" alt="Community administrator" width="220"><br>
      <b>Community administrator</b>
    </td>
  </tr>
</table>

For MindIE series TC/SIG meetings, see [Ascend Meeting Center](https://meeting.ascend.osinfra.cn/). For technical communication, see [Ascend Forum](https://www.hiascend.com/forum/).

## ⚖️ License

🔹 [License Statement](./LICENSE_EN.md)<br>
🔹 [Security Issue Feedback](./security_en.md)<br>
