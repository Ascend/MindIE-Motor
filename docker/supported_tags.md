# Supported Tags

A full list of MindIE-Motor tags published on [AscendHub](https://www.hiascend.com/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4). See [OVERVIEW](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/OVERVIEW.md) / [中文](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/OVERVIEW.zh.md) for the latest-version summary and quick start.

The official image name is `mindie-motor`. Each tag is a multi-arch image (`arm64` / `x86_64`).

## MindIE-Motor 3.3.0b5

Released to pair with the vllm-ascend v0.35.0rc2 images.

Current published tag format:

```text
<MotorVersion>-vllm_ascend<EngineVersion>-<ChipSeries>-<OperatingSystem>-<PythonVersion>
<MotorVersion>-sglang<EngineVersion>-<ChipSeries>-<OperatingSystem>-<PythonVersion>
```

Dedicated image tag format: `vllm_ascend_<ModelName>-<ChipSeries>-<OperatingSystem>-<PythonVersion>`

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.3.0b5-vllm_ascend0.35.0rc2-a2-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 |
| `3.3.0b5-vllm_ascend0.35.0rc2-a2-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 |
| `3.3.0b5-vllm_ascend0.35.0rc2-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 |
| `3.3.0b5-vllm_ascend0.35.0rc2-a3-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 |
| `3.3.0b5-vllm_ascend0.35.0rc2-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 |
| `3.3.0b5-vllm_ascend0.35.0rc2-a5-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 |

## MindIE-Motor 3.3.0b3

Released to pair with the vllm-ascend v0.35.0rc1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.3.0b3-vllm_ascend0.35.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b3-vllm_ascend0.35.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b3-vllm_ascend0.35.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b3-vllm_ascend0.35.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b3-vllm_ascend0.35.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b3-vllm_ascend0.35.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b3-vllm_ascend0.35.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b3-vllm_ascend0.35.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b3-vllm_ascend0.35.0rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b3-vllm_ascend0.35.0rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b3-vllm_ascend0.35.0rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b3-vllm_ascend0.35.0rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.3.0b2

Released to pair with the vllm-ascend v0.34.0rc1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.3.0b2-vllm_ascend0.34.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b2-vllm_ascend0.34.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b2-vllm_ascend0.34.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b2-vllm_ascend0.34.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b2-vllm_ascend0.34.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b2-vllm_ascend0.34.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b2-vllm_ascend0.34.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b2-vllm_ascend0.34.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b2-vllm_ascend0.34.0rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b2-vllm_ascend0.34.0rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b2-vllm_ascend0.34.0rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b2-vllm_ascend0.34.0rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.3.0b1

Released to pair with the vllm-ascend v0.32.0rc1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.3.0b1-vllm_ascend0.32.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b1-vllm_ascend0.32.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b1-vllm_ascend0.32.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b1-vllm_ascend0.32.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b1-vllm_ascend0.32.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b1-vllm_ascend0.32.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b1-vllm_ascend0.32.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b1-vllm_ascend0.32.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b1-vllm_ascend0.32.0rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b1-vllm_ascend0.32.0rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.3.0b1-vllm_ascend0.32.0rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.3.0b1-vllm_ascend0.32.0rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.1

Released to pair with the vllm-ascend v0.30.0.post2 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.1-vllm_ascend0.30.0.post2-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.1-vllm_ascend0.30.0.post2-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.1-vllm_ascend0.30.0.post2-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.1-vllm_ascend0.30.0.post2-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.1-vllm_ascend0.30.0.post2-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.1-vllm_ascend0.30.0.post2-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.1-vllm_ascend0.30.0.post2-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.1-vllm_ascend0.30.0.post2-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.1-vllm_ascend0.30.0.post2-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.1-vllm_ascend0.30.0.post2-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.1-vllm_ascend0.30.0.post2-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.1-vllm_ascend0.30.0.post2-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.0

SGLang v0.5.21 镜像，与 vLLM-Ascend v0.30.0 并列发布

### vLLM-Ascend Images

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0-vllm_ascend0.30.0-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0-vllm_ascend0.30.0-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0-vllm_ascend0.30.0-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0-vllm_ascend0.30.0-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0-vllm_ascend0.30.0-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0-vllm_ascend0.30.0-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

### SGLang Images

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-sglang/3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0-sglang0.5.21-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-sglang/3.2.0-sglang0.5.21-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.0b6

Released to pair with the vllm-ascend v0.32.0rc1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0b6-vllm_ascend0.32.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b6-vllm_ascend0.32.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b6-vllm_ascend0.32.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b6-vllm_ascend0.32.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b6-vllm_ascend0.32.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b6-vllm_ascend0.32.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b6-vllm_ascend0.32.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b6-vllm_ascend0.32.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b6-vllm_ascend0.32.0rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b6-vllm_ascend0.32.0rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b6-vllm_ascend0.32.0rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b6-vllm_ascend0.32.0rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.0b5

Released to pair with the vllm-ascend v0.32.0rc1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0b5-vllm_ascend0.32.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b5-vllm_ascend0.32.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b5-vllm_ascend0.32.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b5-vllm_ascend0.32.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b5-vllm_ascend0.32.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b5-vllm_ascend0.32.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b5-vllm_ascend0.32.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b5-vllm_ascend0.32.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b5-vllm_ascend0.32.0rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b5-vllm_ascend0.32.0rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b5-vllm_ascend0.32.0rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b5-vllm_ascend0.32.0rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.0b4

Released to pair with the vllm-ascend v0.27.1rc1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0b4-vllm_ascend0.27.1rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b4-vllm_ascend0.27.1rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b4-vllm_ascend0.27.1rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b4-vllm_ascend0.27.1rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b4-vllm_ascend0.27.1rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b4-vllm_ascend0.27.1rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b4-vllm_ascend0.27.1rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b4-vllm_ascend0.27.1rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b4-vllm_ascend0.27.1rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b4-vllm_ascend0.27.1rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b4-vllm_ascend0.27.1rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b4-vllm_ascend0.27.1rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.1.1

Released to pair with the vllm-ascend v0.23.0.post1 images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.1.1-vllm_ascend0.23.0.post1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.1-vllm_ascend0.23.0.post1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.1.1-vllm_ascend0.23.0.post1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.1-vllm_ascend0.23.0.post1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.1.1-vllm_ascend0.23.0.post1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.1-vllm_ascend0.23.0.post1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.1.1-vllm_ascend0.23.0.post1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.1-vllm_ascend0.23.0.post1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.1.1-vllm_ascend0.23.0.post1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.1-vllm_ascend0.23.0.post1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.1.1-vllm_ascend0.23.0.post1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.1-vllm_ascend0.23.0.post1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.0b3

Released to pair with the vllm-ascend v0.26.0rc2 images, in which vllm-ascend fixes several critical issues.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0b3-vllm_ascend0.26.0rc2-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b3-vllm_ascend0.26.0rc2-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b3-vllm_ascend0.26.0rc2-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b3-vllm_ascend0.26.0rc2-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b3-vllm_ascend0.26.0rc2-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b3-vllm_ascend0.26.0rc2-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b3-vllm_ascend0.26.0rc2-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## vllm_ascend_deepseek_v4.1_flash

Dedicated images for DeepSeek V4.1 Flash, released to pair with the vllm-ascend `deepseek-v4.1-flash` images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `vllm_ascend_deepseek_v4.1_flash-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `vllm_ascend_deepseek_v4.1_flash-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `vllm_ascend_deepseek_v4.1_flash-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

## MindIE-Motor 3.2.0b1

Released to pair with the vllm-ascend v0.26.0rc images.

| Tag | Dockerfile | Architecture |
|---|---|---|
| `3.2.0b1-vllm_ascend0.26.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b1-vllm_ascend0.26.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b1-vllm_ascend0.26.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b1-vllm_ascend0.26.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b1-vllm_ascend0.26.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b1-vllm_ascend0.26.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b1-vllm_ascend0.26.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b1-vllm_ascend0.26.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b1-vllm_ascend0.26.0rc1-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b1-vllm_ascend0.26.0rc1-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 |
| `3.2.0b1-vllm_ascend0.26.0rc1-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0b1-vllm_ascend0.26.0rc1-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 |

### Base image and dependency vulnerability risk

The base image may contain unfixed vulnerabilities. These tags are built from the vllm-ascend `v0.26.0rc1` images. The Atlas 800I A2 openEuler Dockerfile uses `quay.nju.edu.cn/ascend/vllm-ascend:v0.26.0rc1-openeuler`. Atlas 800I A3 and Ascend 950PR&950DT products use `v0.26.0rc1-a3-openeuler` and `v0.26.0rc1-a5-openeuler`. The Ubuntu tags use the matching `v0.26.0rc1` tags without the openEuler suffix.

vLLM `0.26.0rc1` has multiple disclosed CVEs. Examples:

- [CVE-2026-71486](https://nvd.nist.gov/vuln/detail/CVE-2026-71486): resource exhaustion that can lead to denial of service.
- [CVE-2026-73556](https://nvd.nist.gov/vuln/detail/CVE-2026-73556): ReDoS that can exhaust CPU.
- [CVE-2026-73557](https://nvd.nist.gov/vuln/detail/CVE-2026-73557): a race condition.

These issues are fixed in the vLLM 0.26.0 release.

The vulnerability status of the underlying openEuler base image is unknown. The Dockerfiles do not pin a specific openEuler minor version. openEuler 24.03 has published vulnerabilities, such as [CVE-2026-63387](https://nvd.nist.gov/vuln/detail/CVE-2026-63387) in libevent. If the base image is unpatched, that risk is inherited by the final image.

## MindIE-Motor 3.1.0

| Tag | Dockerfile | Architecture | Updated |
|---|---|---|---|
| `3.1.0-vllm_ascend0.23.0-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0-vllm_ascend0.23.0-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/18 |
| `3.1.0-vllm_ascend0.23.0-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0-vllm_ascend0.23.0-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/18 |
| `3.1.0-vllm_ascend0.23.0-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0-vllm_ascend0.23.0-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/18 |
| `3.1.0-vllm_ascend0.23.0-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0-vllm_ascend0.23.0-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/18 |
| `3.1.0-vllm_ascend0.23.0-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0-vllm_ascend0.23.0-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/18 |
| `3.1.0-vllm_ascend0.23.0-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0-vllm_ascend0.23.0-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/18 |

## vllm_ascend_kimi_k3

Dedicated images for Kimi K3.

| Tag | Dockerfile | Architecture | Updated |
|---|---|---|---|
| `vllm_ascend_kimi_k3-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_kimi_k3-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/03 |
| `vllm_ascend_kimi_k3-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_kimi_k3-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/03 |
| `vllm_ascend_kimi_k3-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_kimi_k3-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/03 |
| `vllm_ascend_kimi_k3-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_kimi_k3-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/08/03 |

## MindIE-Motor 3.1.0b1

| Tag | Dockerfile | Architecture | Updated |
|---|---|---|---|
| `3.1.0b1-vllm_ascend0.23.0rc1-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0b1-vllm_ascend0.23.0rc1-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/07/23 |
| `3.1.0b1-vllm_ascend0.23.0rc1-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0b1-vllm_ascend0.23.0rc1-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/07/23 |
| `3.1.0b1-vllm_ascend0.23.0rc1-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0b1-vllm_ascend0.23.0rc1-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | 2026/07/23 |
| `3.1.0b1-vllm_ascend0.23.0rc1-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.1.0b1-vllm_ascend0.23.0rc1-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | 2026/07/23 |

## MindIE-Motor 3.0.0b2

3.0.x historical tag format: `<MotorVersion>-vllm-ascend-<EngineVersion>-<ProductSeries>-<PythonVersion>-<OperatingSystem>-lts`

| Tag | Dockerfile | Architecture | Updated |
|---|---|---|---|
| `3.0.0b2-vllm-ascend-v0.20.2rc1-800I-A2-py3.11-Ubuntu24.04-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0b2-800I-A2-py3.11-Ubuntu24.04-lts/Dockerfile) | arm64 / x86_64 | 2026/06/08 |
| `3.0.0b2-vllm-ascend-v0.20.2rc1-800I-A2-py3.11-openEuler24.03-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0b2-800I-A2-py3.11-openEuler24.03-lts/Dockerfile) | arm64 / x86_64 | 2026/06/08 |
| `3.0.0b2-vllm-ascend-v0.20.2rc1-800I-A3-py3.11-Ubuntu24.04-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0b2-800I-A3-py3.11-Ubuntu24.04-lts/Dockerfile) | arm64 / x86_64 | 2026/06/08 |
| `3.0.0b2-vllm-ascend-v0.20.2rc1-800I-A3-py3.11-openEuler24.03-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0b2-800I-A3-py3.11-openEuler24.03-lts/Dockerfile) | arm64 / x86_64 | 2026/06/08 |

## MindIE-Motor 3.0.0

| Tag | Dockerfile | Architecture | Updated |
|---|---|---|---|
| `3.0.0-vllm-ascend-v0.18.0-800I-A2-py3.11-Ubuntu24.04-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0-800I-A2-py3.11-Ubuntu24.04-lts/Dockerfile) | arm64 / x86_64 | 2026/05/18 |
| `3.0.0-vllm-ascend-v0.18.0-800I-A2-py3.11-openEuler24.03-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0-800I-A2-py3.11-openEuler24.03-lts/Dockerfile) | arm64 / x86_64 | 2026/05/18 |
| `3.0.0-vllm-ascend-v0.18.0-800I-A3-py3.11-Ubuntu24.04-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0-800I-A3-py3.11-Ubuntu24.04-lts/Dockerfile) | arm64 / x86_64 | 2026/05/18 |
| `3.0.0-vllm-ascend-v0.18.0-800I-A3-py3.11-openEuler24.03-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0-800I-A3-py3.11-openEuler24.03-lts/Dockerfile) | arm64 / x86_64 | 2026/05/18 |

## MindIE-Motor 3.0.0b1

| Tag | Dockerfile | Architecture | Updated |
|---|---|---|---|
| `3.0.0b1-vllm-ascend-deepseekv4-800I-A2-py3.11-Ubuntu24.04-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0b1-800I-A2-py3.11-Ubuntu24.04-lts/Dockerfile) | arm64 / x86_64 | 2026/05/15 |
| `3.0.0b1-vllm-ascend-deepseekv4-800I-A3-py3.11-Ubuntu24.04-lts` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.0.0b1-800I-A3-py3.11-Ubuntu24.04-lts/Dockerfile) | arm64 / x86_64 | 2026/05/15 |

## Image Version Notes

| Version | Description | Notes |
|---|---|---|
| 3.3.0b5 | Released to pair with the vllm-ascend v0.35.0rc2 images. | vllm-ascend 0.35.0rc2, chips a2 / a3 / a5. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `cbc13a7747b8c8787c4a7c8ac7f3bf4df0c9674d` |
| 3.3.0b3 | Released to pair with the vllm-ascend v0.35.0rc1 images. | vllm-ascend 0.35.0rc1, chips a2 / a3 / a5. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `931d6551596c739115b552af7d0a6bd8a1eaa742` |
| 3.3.0b2 | Released to pair with the vllm-ascend v0.34.0rc1 images. | vllm-ascend 0.34.0rc1, chips a2 / a3 / a5. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `0f6f2f8f5f7db750050aff17bbed4460dfadb4b9` |
| 3.3.0b1 | Released to pair with the vllm-ascend v0.32.0rc1 images. | vllm-ascend 0.32.0rc1, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `a8336f470cea1119d5b5c68475a2127d615f8d7f` |
| 3.2.1 | Released to pair with the vllm-ascend v0.30.0.post2 images. | vllm-ascend 0.30.0.post2, chips a2 / a3 / a5. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `48588906c6c3c802e04aab2b37fad87d6e1dcbae` |
| 3.2.0 | SGLang v0.5.21 镜像，与 vLLM-Ascend v0.30.0 并列发布 | 2026/10/30: vLLM-Ascend 0.30.0, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products; SGLang 0.5.21, chips a3 / 950. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `v3.2.0`, commit `8dc4d50ba2a55f6e324e03f8a6bddb29d88c010e` |
| 3.2.0b6 | Released to pair with the vllm-ascend v0.32.0rc1 images. | vllm-ascend 0.32.0rc1, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `25c34ef0e16315910a876a58ba9478514a400f1d` |
| 3.2.0b5 | Released to pair with the vllm-ascend v0.32.0rc1 images. | vllm-ascend 0.32.0rc1, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `25c34ef0e16315910a876a58ba9478514a400f1d` |
| 3.2.0b4 | Released to pair with the vllm-ascend v0.27.1rc1 images | vllm-ascend 0.27.1rc1, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `4ba458a2d6f9c3862b95d9fbf1d02d819d14b9da` |
| 3.1.1 | Released to pair with the vllm-ascend v0.23.0.post1 images | vllm-ascend 0.23.0.post1, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `af4b7f755b995396064ab038ef4ae3c4407b7cdb` |
| 3.2.0b3 | Released to pair with the vllm-ascend v0.26.0rc2 images, in which vllm-ascend fixes several critical issues | vllm-ascend 0.26.0rc2, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `master`, commit `af4b7f755b995396064ab038ef4ae3c4407b7cdb` |
| deepseek_v4.1_flash | Released to pair with the vllm-ascend `deepseek-v4.1-flash` images | vllm-ascend `deepseek-v4.1-flash` series (`3.2.0+deepseek.v4.1.flash`), Atlas 800I A2 / Atlas 800I A3. Source branch `master`, commit `65125d851660163bd5591ebfc8b1ee92b234fb29` |
| 3.2.0b1 | Released to pair with the vllm-ascend v0.26.0rc images | vllm-ascend 0.26.0rc1, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `v3.2.0.beta.1`, commit `d6554728c45f06208b1992ba1f1411e1371c3f82` |
| 3.1.0 | MindIE-Motor 3.1.0 | 2026/08/18: vllm-ascend 0.23.0, Atlas 800I A2 / Atlas 800I A3 / Ascend 950PR&950DT products. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `v3.1.0`, commit `34e8335241c7f054e0c4607dbd7c3096d401e37b` |
| kimi_k3 | Kimi K3 dedicated image | 2026/08/03: vllm-ascend `kimi-k3` series (`3.1.0+kimi.k3`). Source branch `v3.1.0`, commit `636f9623fcf771a4902f5814f3536947df3b0485` |
| 3.1.0b1 | MindIE-Motor 3.1.0 beta.1 | 2026/07/23: vllm-ascend 0.23.0rc1. Source `https://gitcode.com/Ascend/MindIE-Motor.git` branch `v3.1.0`, commit `85aec828752b6d1832747b35fa0e41eb52ae70de` |
| 3.0.0b2 | MindIE-Motor 3.0.0 Beta2 | 2026/06/08: vllm-ascend v0.20.2rc1 |
| 3.0.0 | MindIE-Motor 3.0.0 Release | 2026/05/18: vllm-ascend v0.18.0 |
| 3.0.0b1 | MindIE-Motor 3.0.0 Beta1 | 2026/05/15: vllm-ascend deepseekv4 |
