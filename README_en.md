<!-- The complete wordmark below serves as the README title. -->
<!-- markdownlint-disable-file MD041 -->

<p align="center">
    <img alt="MindIE Motor" src="./docs/zh/assets/mindie-motor-logo.svg" width="100%">
</p>

<div align="center">

<a href="https://www.hiascend.com/forum/"><img alt="Community: MindIE Motor" src="./docs/zh/assets/badges/community.svg" width="218" height="28"></a>
<a href="./LICENSE"><img alt="License: MulanPSL 2" src="./docs/zh/assets/badges/license.svg" width="174" height="28"></a>
<a href="https://mindie-motor.readthedocs.io/"><img alt="Docs: Read the Docs" src="./docs/zh/assets/badges/docs.svg" width="176" height="28"></a>
<a href="https://zread.ai/Ascend/MindIE-Motor"><img alt="Zread: Ask AI" src="./docs/zh/assets/badges/zread.svg" width="147" height="28"></a>
<a href="https://deepwiki.com/Ascend/MindIE-Motor"><img alt="DeepWiki: Ask AI" src="./docs/zh/assets/badges/deepwiki.svg" width="172" height="28"></a>

</div>

## ✨ Latest News

- [2026.11.11]: 🚀 MindIE Motor 3.3.0b1 released, bundled with vLLM-Ascend 0.32 RC
- [2026.10.28]: 🚀 MindIE Motor 3.2.0 released, bundled with vLLM-Ascend 0.30.0
- [2026.10.28]: 🚀 Docker-only deployment optimized, with a greatly simplified deployment process
- [2026.10.28]: 🚀 Supported deploying inference services across supernodes on Ascend 950PR&950DT products
- [2026.10.28]: 🚀 Supported card-level scale-in in fault scenarios: faulty cards exit the service while the other cards keep serving inference
- [2026.10.28]: 🚀 Supported HPA-based auto scaling, adjusting the Prefill-to-Decode instance ratio according to service traffic
- [2026.08.19]: 🚀 MindIE Motor 3.1.0 released, bundled with vLLM-Ascend 0.23.0
- [2026.08.19]: 🚀 The repository was renamed from MindIE PyMotor to MindIE Motor
- [2026.08.19]: 🚀 Supported the SGLang inference engine
- [2026.08.19]: 🚀 Supported the MemCache pooled backend, improving KV Cache utilization
- [2026.08.19]: 🚀 Supported deploying inference services on Ascend 950PR&950DT products
- [2026.08.19]: 🚀 Supported D2D weight loading, where a restarted engine loads weights from memory to shorten service startup time
- [2026.03]: 🚀 MindIE Motor officially open-sourced

## ℹ️ Introduction

MindIE Motor is a request scheduling framework for distributed inference of large language models, providing one-click PD-disaggregated and PD-colocated deployment. Built on a cloud-native plugin architecture, it integrates the [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend) and [SGLang](https://github.com/sgl-project/sglang) native engines, combining high-performance scheduling and load balancing to build highly available and scalable large-scale inference services.

<a href="./docs/zh/imgs/MindIE-Motor-architecture-zh.png" title="Click to view the full image">
<img src="./docs/zh/imgs/MindIE-Motor-architecture-zh.png" alt="MindIE Motor architecture" width="100%"/>
</a>

## 🗺️ Roadmap

- 2026 Q3: [Issue link](https://gitcode.com/Ascend/MindIE-Motor/issues/350) ✅ (completed)
- 2026 Q4: [Issue link](https://gitcode.com/Ascend/MindIE-Motor/issues/849) 🚧 (in development)

<a id="service-deployment"></a>

## 🖥️ Service Deployment

The recommended deployment solutions are shown in the table below. For the full set of deployment solutions (PD colocation, cloud platform, Slurm, and other scenarios), see the [full deployment guide](./docs/zh/user_guide/deployment/README.md).

<p style="font-size:0;line-height:0"><img alt="Deployment solution comparison table" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-label.svg" width="8.86%"><img alt="Kubernetes cluster deployment" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-k8s.svg" width="30.36%"><img alt="Docker-only deployment, including cloud platform scenarios" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-docker.svg" width="30.36%"><img alt="Coordinator-only deployment" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-coordinator.svg" width="30.36%"><img alt="Deployment tutorials" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-label.svg" width="8.86%"><a href="./docs/en/user_guide/deployment/README.md#k8s-pd-disaggregation"><img alt="View the Kubernetes cluster deployment tutorial" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-k8s.svg" width="30.36%"></a><a href="./docs/zh/user_guide/deployment/docker/host/pd_disaggregation_deployment.md"><img alt="View the Docker-only deployment tutorial" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-docker.svg" width="30.36%"></a><a href="./docs/zh/user_guide/deployment/standalone.md"><img alt="View the Coordinator-only deployment tutorial" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-coordinator.svg" width="30.36%"></a></p>

<table>
         <tr><th id="common-models" style="font-size:18px" align="center" colspan="5">🤖 Common Models</th></tr>
        <tr>
          <th align="left">Model</th>
          <th align="center">Atlas 800I A2 inference server</th>
          <th align="center">Atlas 800I A3 SuperPoD server</th>
          <th align="center">Ascend 950PR&950DT products</th>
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
        <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">Completed</td></tr>
        <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">Completed</td></tr>
       <tr><td>Qwen3-235B</td><td align="center"><a href="./model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">Completed</td></tr>
        <tr><td colspan="5">The adaptation status is subject to the MindIE Motor configuration links in this table.</td></tr>
      </table>

## ⚙️ Feature Overview

For the coverage of engines and deployment modes, see the [supported features list](./docs/zh/user_guide/features/supported_features.md). The table below lists only the main capability entries.

<table>
  <tr>
    <td valign="top">
      <table>
        <tr><th style="font-size:18px" align="center" colspan="2">⚡ High Performance</th></tr>
        <tr><td align="left" width="320">PD disaggregation</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/pd_disaggregation.md">Link</a></td></tr>
        <tr><td align="left" width="320">EPD disaggregation (multimodal)</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/EPD_disaggregation.md">Link</a></td></tr>
        <tr><td align="left" width="320">KV Cache affinity scheduling</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kvcache_affinity.md">Link</a></td></tr>
        <tr><td align="left" width="320">Agent Hint session affinity and scheduling</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/agent_hint.md">Link</a></td></tr>
        <tr><td align="left" width="320">Dynamic bucket scheduling</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/dynamic_bucket.md">Link</a></td></tr>
        <tr><td align="left" width="320">Mooncake KV Cache pooled backend</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/mooncake.md">Link</a></td></tr>
        <tr><td align="left" width="320">MemCache KV Cache pooled backend</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md">Link</a></td></tr>
        <tr><td align="left" width="320">Yuanrong KV Cache pooled backend</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/yuanrong.md">Link</a></td></tr>
        <tr><td align="left" width="320">UCM KV Cache pooled backend</td><td align="center" width="72"><a href="./docs/en/user_guide/features/inference_scheduling/kv_cache_store/ucm.md">Link</a></td></tr>
        <tr><td align="left" width="320">max_tokens adaptation</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/max_tokens_adaptation.md">Link</a></td></tr>
      </table>
    </td>
    <td class="gap" width="24" style="border:none;padding:0;background:transparent"><img alt="" src="./docs/zh/imgs/gap.png" width="24" height="1"></td>
    <td valign="top">
      <table>
        <tr><th style="font-size:18px" align="center" colspan="2">🛡️ Reliability</th></tr>
        <tr><td align="left" width="320">Request rescheduling</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/request_rescheduler.md">Link</a></td></tr>
        <tr><td align="left" width="320">Scale-in P while keeping D</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/scale_p2d.md">Link</a></td></tr>
        <tr><td align="left" width="320">Active/standby switchover</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/standby.md">Link</a></td></tr>
        <tr><td align="left" width="320">Abnormal instance restart</td><td align="center" width="72"><a href="./docs/en/design/fault_tolerance/overview.md">Link</a></td></tr>
        <tr><td align="left" width="320">KV pooled migration capability</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md">Link</a></td></tr>
        <tr><td align="left" width="320">Simulated-inference health probing</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/sim_inference.md">Link</a></td></tr>
        <tr><td align="left" width="320">Service rate limiting</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/rate_limiting.md">Link</a></td></tr>
        <tr><td align="left" width="320">RAS monitor service health monitoring</td><td align="center" width="72"><a href="./examples/features/fault_tolerance/ras_monitor/README_en.md">Link</a></td></tr>
        <tr><td align="left" width="320">Automatic elastic scaling</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/auto_scaling.md">Link</a></td></tr>
        <tr><td align="left" width="320">Manual scaling</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/manual_scaling.md">Link</a></td></tr>
        <tr><td align="left" width="320">Container snapshot</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/container_snapshot.md">Link</a></td></tr>
        <tr><td align="left" width="320">D2D weight loading</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/startup_acceleration.md">Link</a></td></tr>
        <tr><td align="left" width="320">Data obfuscation inference (PMCC)</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/maintenance_testing_security/data_obfuscation.md">Link</a></td></tr>
        <tr><td align="left" width="320">Precision detection</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/maintenance_testing_security/precision_detection.md">Link</a></td></tr>
        <tr><td align="left" width="320">Request duration tracing</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/maintenance_testing_security/tracing.md">Link</a></td></tr>
      </table>
    </td>
  </tr>
</table>

## 🚀 Quick Start

- **Obtain the image**: click [here](https://www.hiascend.com/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4), switch to the "Image Download" tab, and get the official complete MindIE Motor image.
- **Quick deployment**: for starting the service, invoking interfaces, precision and performance tests, and stopping the service, see [Quick Deployment](./docs/zh/user_guide/quick_start.md).

## 📦 Deployment Guide

<h3 style="margin-left: 1.25em">Hardware Requirements</h3>

<div style="margin-left: 2.75em">

<table width="100%" style="table-layout: fixed">
  <colgroup>
    <col style="width: 12%">
    <col style="width: 22%">
    <col style="width: 22%">
    <col style="width: 22%">
    <col style="width: 22%">
  </colgroup>
  <tr>
    <th align="left" rowspan="2">Configuration</th>
    <th align="center" colspan="2">General-purpose computing</th>
    <th align="center" colspan="2">AI computing</th>
  </tr>
  <tr>
    <th align="center">Recommended</th>
    <th align="center">Minimum</th>
    <th align="center">Recommended</th>
    <th align="center">Minimum</th>
  </tr>
  <tr>
    <td>CPU</td>
    <td align="center">2 x 48 cores, 2.6 GHz</td>
    <td align="center">20 cores</td>
    <td align="center">128 cores</td>
    <td align="center">64 cores</td>
  </tr>
  <tr>
    <td>Memory</td>
    <td align="center">8 x 32 GB (256 GB in total)</td>
    <td align="center">8 GB</td>
    <td align="center">1,000 GB</td>
    <td align="center">256 GB</td>
  </tr>
  <tr>
    <td>Disk</td>
    <td align="center">12 x 1,920 GB SATA SSD (6 Gb/s)</td>
    <td align="center">No explicit limit</td>
    <td align="center">12 x 1,920 GB SATA SSD (6 Gb/s)</td>
    <td align="center">No explicit limit</td>
  </tr>
</table>

<p><b>Node notes</b></p>

<ul>
<li><b>General-purpose computing nodes</b>: CPU-centric, responsible for strongly logical tasks such as instance management and request scheduling.</li>
<li><b>AI computing nodes</b>: centered on AI chips such as NPUs / GPUs, strong at large-scale parallel computing and responsible for compute-intensive parallel tasks such as model inference.</li>
</ul>

</div>

<h3 style="margin-left: 1.25em">Software Requirements</h3>

<div style="margin-left: 2.75em">

<table width="100%">
  <tr>
    <th align="left">Component</th>
    <th align="center">Kubernetes deployment</th>
    <th align="center">Docker-only deployment</th>
    <th align="center">Coordinator-only deployment</th>
  </tr>
  <tr>
    <td>Ascend HDK</td>
    <td align="center">✅</td>
    <td align="center">✅</td>
    <td align="center">✅</td>
  </tr>
  <tr>
    <td>Docker ≥ 16.x.x</td>
    <td align="center">✅</td>
    <td align="center">✅</td>
    <td align="center">✅</td>
  </tr>
  <tr>
    <td>Python ≥ 3.11</td>
    <td align="center">✅</td>
    <td align="center">✅</td>
    <td align="center">✅</td>
  </tr>
  <tr>
    <td>Kubernetes ≥ 1.17.x</td>
    <td align="center">✅</td>
    <td align="center">—</td>
    <td align="center">—</td>
  </tr>
  <tr>
    <td>MindCluster</td>
    <td align="center">✅</td>
    <td align="center">—</td>
    <td align="center">—</td>
  </tr>
</table>

<p>For the dependency descriptions and installation methods, see <a href="./docs/zh/user_guide/environment_preparation.md">Environment Preparation</a>.</p>

</div>

<h3 style="margin-left: 1.25em">Service Deployment</h3>

<div style="margin-left: 2.75em">

<p>MindIE Motor provides multiple service deployment modes. For the differences and usage of each mode, see <a href="./docs/zh/user_guide/deployment/README.md">Deployment Modes</a>.</p>

</div>

## 🔀 Version Notes

The current stable version is 3.3.0. For component bundling, compatibility, and update notes, see the [version compatibility notes](./docs/en/release_note_motor.md).

## 🛠️ Contribution Guide

For the contribution workflow, see the [Contributor Guide](./contributing_en.md).

Do not report security issues in public Issues. Contact the maintainers following the [security issue reporting](./security_en.md) instructions.

## 🤝 Contact Us

For any community contribution ideas (code merges, bug feedback, issue tracking, topic discussions, and so on), join the community chat group or message the community administrators directly. We will assist you throughout the contribution.

<table>
  <tr>
    <td align="center" width="33%">
      <img src="./docs/zh/imgs/community-repo-owner.jpg" alt="Community repository owner" width="220"><br>
      <b>Community repository owner</b>
    </td>
    <td align="center" width="33%">
      <img src="./docs/zh/imgs/community-wechat-group.jpg" alt="Community open-source chat group" width="220"><br>
      <b>Community open-source chat group</b>
    </td>
    <td align="center" width="33%">
      <img src="./docs/zh/imgs/community-admin.jpg" alt="Community administrators" width="220"><br>
      <b>Community administrators</b>
    </td>
  </tr>
</table>

For MindIE series TC/SIG meetings, see the [Ascend meeting center](https://meeting.ascend.osinfra.cn/). For technical discussions, see the [Ascend forum](https://www.hiascend.com/forum/).

## ⚖️ License

🔹 [License statement](./LICENSE)<br>
🔹 [Security issue reporting](./security_en.md)<br>
