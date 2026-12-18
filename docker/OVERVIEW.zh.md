# MindIE-Motor

> [English](./OVERVIEW.md) | 中文

## 快速参考

- MindIE-Motor 由 [MindIE community](https://www.hiascend.com/cn/developer/software/mindie) 维护

- 从哪里获取帮助

    - [AscendHub 镜像仓库](https://www.hiascend.com/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4)
    - [MindIE-Motor 文档](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docs/zh/index.md)
    - [昇腾开发者社区](https://www.hiascend.com/developer)
    - [问题反馈](https://gitcode.com/Ascend/MindIE-Motor/issues)

## MindIE-Motor

提供一键式 PD 分离部署，基于云原生插件化架构灵活适配多种推理引擎（vLLM、SGLang），结合高性能调度与负载均衡能力，构建高可用、可扩展的大规模推理服务。

## 支持的 Tags 及 Dockerfile 链接

官方发布镜像名称为 `mindie-motor`，仓库地址为 [AscendHub mindie-motor](https://www.hiascend.com/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4)。每个 Tag 均为多架构镜像（`arm64` / `x86_64`）。

### Tag 规范

当前发布镜像 Tag 遵循以下格式：

```text
<Motor版本>-<推理引擎版本>-<芯片系列>-<操作系统>-<python版本>
```

| 字段 | 示例值 | 说明 |
|---|---|---|
| `Motor版本` | `3.1.1`、`3.2.0b3` | MindIE-Motor 版本号 |
| `引擎版本` | `0.23.0.post1`、`0.26.0rc2` | 配套 vllm-ascend 版本 |
| `芯片系列` | `a2`、`a3`、`a5` | 目标昇腾芯片系列 |
| `操作系统` | `ubuntu22.04`、`openeuler24.03` | 基础操作系统 |
| `python版本` | `py3.12` | Python 版本 |

3.0.x 历史 Tag 使用另一套命名，见 [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md)。

### 最新专用镜像 vllm_ascend_deepseek_v4.1_flash

如下所示是 MindIE-Motor 在 AscendHub 最新发布的 DeepSeek V4.1 Flash 专用镜像，用于配套 vllm-ascend 的 `deepseek-v4.1-flash` 镜像发布。其 Tag 不遵循上述通用格式。历史版本所有的 Tag 请参考 [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md)

| Tag | Dockerfile | 架构 | 镜像内容 |
|---|---|---|---|
| `vllm_ascend_deepseek_v4.1_flash-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |
| `vllm_ascend_deepseek_v4.1_flash-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |
| `vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |
| `vllm_ascend_deepseek_v4.1_flash-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |

### 最新版本 MindIE-Motor 3.1.1

如下所示是 MindIE-Motor 在 AscendHub 最新发布的 3.1.1 版本的所有镜像，为配套 vLLM-Ascend v0.23.0.post1 版本发布的 Motor 镜像。历史版本所有的 Tag 请参考 [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md)

| Tag | Dockerfile | 架构 | 镜像内容 |
|---|---|---|---|
| `3.1.1-vllm_ascend0.23.0.post1-a2-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a2-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a3-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a5-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |

### 最新 Beta 版本 MindIE-Motor 3.2.0b3

如下所示是 MindIE-Motor 在 AscendHub 发布的 3.2.0b3 版本的所有镜像，为配套 vLLM-Ascend 0.26.0rc2 版本发布的 Motor 镜像，vLLM-Ascend 解决了某些关键问题。历史版本所有的 Tag 请参考 [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md)

| Tag | Dockerfile | 架构 | 镜像内容 |
|---|---|---|---|
| `3.2.0b3-vllm_ascend0.26.0rc2-a2-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a2-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a3-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a5-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |

### MindIE-Motor 3.2.0

如下所示是 MindIE-Motor 在 AscendHub 发布的 3.2.0 版本中 vLLM-Ascend 与 SGLang 的镜像（2026/10/30）。历史版本所有的 Tag 请参考 [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md)。

#### vLLM-Ascend 镜像

以下镜像配套 vLLM-Ascend v0.30.0 发布。

| Tag | Dockerfile | 架构 | 镜像内容 |
|---|---|---|---|
| `3.2.0-vllm_ascend0.30.0-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |

#### SGLang 镜像

以下镜像配套 SGLang v0.5.21 发布。

| Tag | Dockerfile | 架构 | 镜像内容 |
|---|---|---|---|
| `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0 / SGLang 0.5.21 |
| `3.2.0-sglang0.5.21-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0 / SGLang 0.5.21 |

## 快速开始

### 前置要求（可选）

- 宿主机上已经安装好固件与驱动，具体可参考[环境准备](https://www.hiascend.com/document/detail/zh/mindie/latest/mindiemotor/motordev/docs/zh/user_guide/environment_preparation.md)。
- 宿主机上已经安装好 Docker 和 k8s。

### 使用 Motor

参考[快速入门](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docs/zh/user_guide/quick_start.md)

### 如何本地构建

每个 Dockerfile 会在构建时自动 clone 指定分支与 commit 的源码，并在镜像内执行 `build.sh` 安装 `motor` / `ccae_reporter`，**无需本地源码或构建上下文**。将 `<tag>` 替换为目标组合后，在项目根目录执行：

```bash
TAG="3.1.1-vllm_ascend0.23.0.post1-a2-ubuntu22.04-py3.12"

docker build --network=host \
    --platform=linux/arm64 \
    -t "mindie-motor:${TAG}" \
    -f "docker/mindie-motor-vllm/${TAG}/Dockerfile" \
    .
```

各 Dockerfile 头部注释中已写明对应的 `--platform`、源码仓库信息与完整 `docker build` 命令，可直接复制使用。

`master` Dockerfile 会在构建阶段安装 gcc / curl / libzmq，由 `build.sh` 探测或 rustup 安装 cargo，把必需的 `libmindie_workload_shm.so` 与（有 libzmq 时的）`kv-conductor` 打进 wheel（缺 `.so` 拒绝出包）。默认 `SKIP_WORKLOAD_SHM_BUILD=0` 与 `SKIP_KV_CONDUCTOR_BUILD=0`，即使构建上下文里已有宿主机编好的 `.so`/二进制也会在镜像内重编（避免 glibc/ABI 不一致）。本地 `bash build.sh` 则是已有产物跳过 cargo。缺 libzmq/pkg-config 时 `build.sh` 会自动跳过 kv-conductor，不会在脚本里 apt 安装 libzmq。即使已有头文件也要跳过时用 `--build-arg SKIP_KV_CONDUCTOR_BUILD=1`。请勿在与运行镜像不同的 OS 上交叉拷贝 `.so`（glibc 可能对不上）。

---

## 许可证

查看这些镜像中包含的 Motor 的[许可证信息](https://gitcode.com/Ascend/MindIE-Motor/blob/master/LICENSE)。

与所有容器镜像一样，预装软件包（Python、系统库等）可能受其自身许可证约束。
