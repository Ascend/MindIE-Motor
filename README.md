<!-- The complete wordmark below serves as the README title. -->
<!-- markdownlint-disable-file MD041 -->

<p align="center">
    <img alt="MindIE Motor" src="./docs/zh/assets/mindie-motor-logo.svg" width="100%">
</p>

<div align="center">

<a href="https://www.hiascend.com/forum/"><img alt="Community: MindIE Motor" src="./docs/zh/assets/badges/community.svg" width="218" height="28"></a>
<a href="./LICENSE.md"><img alt="License: MulanPSL 2" src="./docs/zh/assets/badges/license.svg" width="174" height="28"></a>
<a href="https://mindie-motor.readthedocs.io/"><img alt="Docs: Read the Docs" src="./docs/zh/assets/badges/docs.svg" width="176" height="28"></a>
<a href="https://zread.ai/Ascend/MindIE-Motor"><img alt="Zread: Ask AI" src="./docs/zh/assets/badges/zread.svg" width="147" height="28"></a>
<a href="https://deepwiki.com/Ascend/MindIE-Motor"><img alt="DeepWiki: Ask AI" src="./docs/zh/assets/badges/deepwiki.svg" width="172" height="28"></a>

</div>

## ✨ 最新消息

- [2026.11.11]: 🚀 MindIE Motor 3.3.0b1 发布，配套 vLLM-Ascend 0.32 RC 版本
- [2026.10.28]: 🚀 MindIE Motor 3.2.0 发布，配套 vLLM-Ascend 0.30.0 版本
- [2026.10.28]: 🚀 优化 Docker only 部署方案，部署流程大幅简化
- [2026.10.28]: 🚀 支持Ascend 950PR&950DT系列产品部署跨超节点的推理服务
- [2026.10.28]: 🚀 支持故障场景下的卡级缩容，故障卡退出服务，其余卡继续推理
- [2026.10.28]: 🚀 支持基于 HPA 的自动扩缩容，按业务流量调整 Prefill 与 Decode 实例配比
- [2026.08.19]: 🚀 MindIE Motor 3.1.0 发布，配套 vLLM-Ascend 0.23.0 版本
- [2026.08.19]: 🚀 代码仓由 MindIE PyMotor 更名为 MindIE Motor
- [2026.08.19]: 🚀 支持 SGLang 推理引擎
- [2026.08.19]: 🚀 支持对接 MemCache 池化后端，提高KV Cache缓存利用率
- [2026.08.19]: 🚀 支持在Ascend 950PR&950DT系列产品上部署推理服务
- [2026.08.19]: 🚀 支持 D2D 权重加载，重启引擎从内存加载权重，缩短服务启动时间
- [2026.03]: 🚀 MindIE Motor 正式开源

## ℹ️ 简介

MindIE Motor 是面向大语言模型分布式推理的请求调度框架，提供一键式 PD 分离与 PD 混部部署。它基于云原生插件化架构，对接 [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend) 与 [SGLang](https://github.com/sgl-project/sglang) 原生引擎，结合高性能调度与负载均衡，构建高可用、可扩展的大规模推理服务。

<a href="./docs/zh/imgs/MindIE-Motor-architecture-zh.png" title="点击查看大图">
<img src="./docs/zh/imgs/MindIE-Motor-architecture-zh.png" alt="MindIE Motor 架构" width="100%"/>
</a>

## 🗺️ 路线图（roadmap）

- 2026 Q3：[Issue链接](https://gitcode.com/Ascend/MindIE-Motor/issues/350) ✅（已完成）
- 2026 Q4：[Issue链接](https://gitcode.com/Ascend/MindIE-Motor/issues/849) 🚧（开发中）

<a id="service-deployment"></a>

## 🖥️ 服务部署

推荐的部署方案如下表所示，如需了解全量部署方案（PD 混部、云平台、Slurm等场景）见 [全量部署方式说明](./docs/zh/user_guide/deployment/README.md)。

<p style="font-size:0;line-height:0"><img alt="部署方案对比表" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-label.svg" width="8.86%"><img alt="k8s集群部署" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-k8s.svg" width="30.36%"><img alt="docker only部署，包含云平台场景" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-docker.svg" width="30.36%"><img alt="coordinator only部署" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-coordinator.svg" width="30.36%"><img alt="部署教程" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-label.svg" width="8.86%"><a href="./docs/zh/user_guide/deployment/README.md#k8s-pd-disaggregation"><img alt="查看 k8s集群部署教程" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-k8s.svg" width="30.36%"></a><a href="./docs/zh/user_guide/deployment/docker/host/pd_disaggregation_deployment.md"><img alt="查看 docker only 部署教程" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-docker.svg" width="30.36%"></a><a href="./docs/zh/user_guide/deployment/standalone.md"><img alt="查看 coordinator only 部署教程" style="vertical-align:top" src="./docs/zh/imgs/deploy/deploy-doc-coordinator.svg" width="30.36%"></a></p>

<table>
         <tr><th id="常用模型" style="font-size:18px" align="center" colspan="5">🤖 常用模型</th></tr>
        <tr>
          <th align="left">模型</th>
          <th align="center">Atlas 800I A2推理服务器</th>
          <th align="center">Atlas 800I A3超节点服务器</th>
          <th align="center">Ascend 950PR&950DT系列产品</th>
          <th align="center">适配状态</th>
        </tr>
        <tr><td>DeepSeek-V4.1-Flash</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4.1_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4.1_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4.1_flash/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>DeepSeek-V4-Pro</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_pro/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_pro/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_pro/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>DeepSeek-V4-Flash</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v4_flash/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>DeepSeek-V3.1</td><td align="center"><a href="./model_configs/vllm/models/deepseek_v3.1/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v3.1/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/deepseek_v3.1/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>GLM-5.3-Flash</td><td align="center"><a href="./model_configs/vllm/models/glm_5.3_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3_flash/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>GLM-5.3</td><td align="center"><a href="./model_configs/vllm/models/glm_5.3/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.3/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>GLM-5.2</td><td align="center"><a href="./model_configs/vllm/models/glm_5.2/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.2/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.2/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>GLM-5.1</td><td align="center"><a href="./model_configs/vllm/models/glm_5.1/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.1/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/glm_5.1/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>Kimi K3.1 PRO</td><td align="center">A2</td><td align="center">A3</td><td align="center">950</td><td align="center">待适配（预计12月份）</td></tr>
        <tr><td>MiniMax-M3.1-Flash</td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/minimax_m3.1_flash/A5">950</a></td><td align="center">已完成</td></tr>
        <tr><td>Qwen3.8-Flash-Next</td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A3">A3</a></td><td align="center"><a href="./model_configs/vllm/models/qwen3.8_flash_next/A5">950</a></td><td align="center">已完成</td></tr>
       <tr><td>Qwen3-235B</td><td align="center"><a href="./model_configs/vllm/models/qwen_235b/A2">A2</a></td><td align="center"><a href="./model_configs/vllm/models/qwen_235b/A3">A3</a></td><td align="center">—</td><td align="center">已完成</td></tr>
        <tr><td colspan="5">适配状态以本表中的 MindIE Motor 配置链接为准。</td></tr>
      </table>

## ⚙️ 功能介绍

引擎与部署方式的覆盖范围见 [特性支持列表](./docs/zh/user_guide/features/supported_features.md)。下表只列主要能力入口。

<table>
  <tr>
    <td valign="top">
      <table>
        <tr><th style="font-size:18px" align="center" colspan="2">⚡ 极致性能</th></tr>
        <tr><td align="left" width="320">PD 分离</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/pd_disaggregation.md">链接</a></td></tr>
        <tr><td align="left" width="320">EPD 分离（多模态）</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/EPD_disaggregation.md">链接</a></td></tr>
        <tr><td align="left" width="320">KV Cache 亲和性调度</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kvcache_affinity.md">链接</a></td></tr>
        <tr><td align="left" width="320">Agent Hint 会话亲和与调度</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/agent_hint.md">链接</a></td></tr>
        <tr><td align="left" width="320">动态分桶调度</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/dynamic_bucket.md">链接</a></td></tr>
        <tr><td align="left" width="320">Mooncake KV Cache 池化后端</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/mooncake.md">链接</a></td></tr>
        <tr><td align="left" width="320">MemCache KV Cache 池化后端</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/memcache.md">链接</a></td></tr>
        <tr><td align="left" width="320">Yuanrong KV Cache 池化后端</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/yuanrong.md">链接</a></td></tr>
        <tr><td align="left" width="320">UCM KV Cache 池化后端</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/ucm.md">链接</a></td></tr>
        <tr><td align="left" width="320">max_tokens 自适应</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/max_tokens_adaptation.md">链接</a></td></tr>
      </table>
    </td>
    <td class="gap" width="24" style="border:none;padding:0;background:transparent"><img alt="" src="./docs/zh/imgs/gap.png" width="24" height="1"></td>
    <td valign="top">
      <table>
        <tr><th style="font-size:18px" align="center" colspan="2">🛡️ 稳定可靠</th></tr>
        <tr><td align="left" width="320">请求重调度</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/request_rescheduler.md">链接</a></td></tr>
        <tr><td align="left" width="320">缩P保D</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/scale_p2d.md">链接</a></td></tr>
        <tr><td align="left" width="320">主备倒换</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/standby.md">链接</a></td></tr>
        <tr><td align="left" width="320">异常实例重启</td><td align="center" width="72"><a href="./docs/zh/design/fault_tolerance/overview.md">链接</a></td></tr>
        <tr><td align="left" width="320">KV 池化迁移能力</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md">链接</a></td></tr>
        <tr><td align="left" width="320">虚推健康探测</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/sim_inference.md">链接</a></td></tr>
        <tr><td align="left" width="320">服务限流</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/fault_tolerance/rate_limiting.md">链接</a></td></tr>
        <tr><td align="left" width="320">RAS monitor 服务健康监控</td><td align="center" width="72"><a href="./examples/features/fault_tolerance/ras_monitor/readme.md">链接</a></td></tr>
        <tr><td align="left" width="320">自动弹性扩缩容</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/auto_scaling.md">链接</a></td></tr>
        <tr><td align="left" width="320">手动扩缩容</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/manual_scaling.md">链接</a></td></tr>
        <tr><td align="left" width="320">容器快照</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/container_snapshot.md">链接</a></td></tr>
        <tr><td align="left" width="320">D2D 权重加载</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/scaling_deployment/startup_acceleration.md">链接</a></td></tr>
        <tr><td align="left" width="320">数据混淆推理（PMCC）</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/maintenance_testing_security/data_obfuscation.md">链接</a></td></tr>
        <tr><td align="left" width="320">精度检测</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/maintenance_testing_security/precision_detection.md">链接</a></td></tr>
        <tr><td align="left" width="320">请求耗时追踪</td><td align="center" width="72"><a href="./docs/zh/user_guide/features/maintenance_testing_security/tracing.md">链接</a></td></tr>
      </table>
    </td>
  </tr>
</table>

## 🚀 快速入门

- **镜像获取**：单击 [链接](https://www.hiascend.com/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4)，切换至“镜像下载”页签，即可获取官方完整的 MindIE Motor 镜像。
- **快速部署**：启动服务、接口调用、精度与性能测试、停止服务见 [快速部署](./docs/zh/user_guide/quick_start.md)。

## 📦 部署指南

<h3 style="margin-left: 1.25em">硬件要求</h3>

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
    <th align="left" rowspan="2">配置</th>
    <th align="center" colspan="2">通算</th>
    <th align="center" colspan="2">智算</th>
  </tr>
  <tr>
    <th align="center">推荐配置</th>
    <th align="center">最低要求</th>
    <th align="center">推荐配置</th>
    <th align="center">最低要求</th>
  </tr>
  <tr>
    <td>CPU</td>
    <td align="center">2 × 48 核，2.6 GHz</td>
    <td align="center">20 核</td>
    <td align="center">128 核</td>
    <td align="center">64 核</td>
  </tr>
  <tr>
    <td>内存</td>
    <td align="center">8 × 32 GB（总计 256 GB）</td>
    <td align="center">8 GB</td>
    <td align="center">1,000 GB</td>
    <td align="center">256 GB</td>
  </tr>
  <tr>
    <td>硬盘</td>
    <td align="center">12 × 1,920 GB SATA SSD（6 Gb/s）</td>
    <td align="center">无明确限制</td>
    <td align="center">12 × 1,920 GB SATA SSD（6 Gb/s）</td>
    <td align="center">无明确限制</td>
  </tr>
</table>

<p><b>节点说明</b></p>

<ul>
<li><b>通算节点</b>：以 CPU 为核心，负责实例管理、请求调度等强逻辑性任务。</li>
<li><b>智算节点</b>：以 NPU / GPU 等 AI 芯片为核心，擅长大规模并行计算，负责模型推理等重负载并行计算任务。</li>
</ul>

</div>

<h3 style="margin-left: 1.25em">软件要求</h3>

<div style="margin-left: 2.75em">

<table width="100%">
  <tr>
    <th align="left">组件</th>
    <th align="center">Kubernetes 部署</th>
    <th align="center">Docker only部署</th>
    <th align="center">Coordinator only部署</th>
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

<p>依赖软件说明与安装方式见 <a href="./docs/zh/user_guide/environment_preparation.md">环境准备</a>。</p>

</div>

<h3 style="margin-left: 1.25em">服务部署</h3>

<div style="margin-left: 2.75em">

<p>MindIE Motor提供多种服务部署方式，各部署方式差异与使用详见 <a href="./docs/zh/user_guide/deployment/README.md">部署方式说明</a>。</p>

</div>

## 🔀 版本说明

3.3.0 版本说明书见 [中文](./docs/zh/release_note_motor.md) 和 [English](./docs/en/release_note_motor_en.md)。

## 🛠️ 贡献指南

贡献流程见 [贡献者指南](./contributing.md)。

安全问题请不要写进公开 Issue，按 [安全问题反馈](./security.md) 联系维护者。

## 🤝 联系我们

如有任何社区贡献想法（代码合入、Bug 反馈、Issue进展跟踪、议题讨论等），欢迎加入社区交流群，或私聊社区管理员，我们将全程协助您完成贡献。

<table>
  <tr>
    <td align="center" width="33%">
      <img src="./docs/zh/imgs/community-repo-owner.jpg" alt="社区代码仓仓主" width="220"><br>
      <b>社区代码仓仓主</b>
    </td>
    <td align="center" width="33%">
      <img src="./docs/zh/imgs/community-wechat-group.jpg" alt="社区开源交流群" width="220"><br>
      <b>社区开源交流群</b>
    </td>
    <td align="center" width="33%">
      <img src="./docs/zh/imgs/community-admin.jpg" alt="社区管理员" width="220"><br>
      <b>社区管理员</b>
    </td>
  </tr>
</table>

MindIE 系列 TC/SIG 会议见 [Ascend 会议中心](https://meeting.ascend.osinfra.cn/)。技术交流见 [昇腾论坛](https://www.hiascend.com/forum/)。

## ⚖️ 许可说明

🔹《[许可证声明](./LICENSE.md)》<br>
🔹《[安全问题反馈](./security.md)》<br>
