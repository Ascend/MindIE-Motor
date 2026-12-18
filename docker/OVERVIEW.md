# MindIE-Motor

> English | [中文](./OVERVIEW.zh.md)

## Quick Reference

- MindIE-Motor is maintained by the [MindIE community](https://www.hiascend.com/eng/developer/software/mindie)

- Where to get help

    - [AscendHub Image Registry](https://www.hiascend.com/en/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4)
    - [MindIE-Motor Documentation](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docs/zh/index.md)
    - [Atlas Developer Community](https://www.hiascend.com/en)
    - [Report an Issue](https://gitcode.com/Ascend/MindIE-Motor/issues)

## MindIE-Motor

Provides one-click PD-separated deployment, flexibly adapts to multiple inference engines (vLLM, SGLang) through a cloud-native plug-in architecture, and combines high-performance scheduling with load balancing capabilities to build highly available, scalable large-scale inference services.

## Supported Tags and Dockerfile Links

Official published images are named `mindie-motor` and hosted on [AscendHub mindie-motor](https://www.hiascend.com/en/developer/ascendhub/detail/f1690465f39847a8b0a1f9e5b36a03c4). Each tag is a multi-arch image (`arm64` / `x86_64`).

### Tag Specification

Current published image tags follow this format:

```text
<MotorVersion>-<EngineVersion>-<ChipSeries>-<OperatingSystem>-<PythonVersion>
```

| Field | Example Value | Description |
|---|---|---|
| `MotorVersion` | `3.1.1`, `3.2.0b3` | MindIE-Motor version number |
| `EngineVersion` | `0.23.0.post1`, `0.26.0rc2` | Matching vllm-ascend version |
| `ChipSeries` | `a2`, `a3`, `a5` | Target Atlas chip series |
| `OperatingSystem` | `ubuntu22.04`, `openeuler24.03` | Base OS |
| `PythonVersion` | `py3.12` | Python version |

3.0.x historical tags use a different naming scheme; see [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md).

### Latest Dedicated Image vllm_ascend_deepseek_v4.1_flash

The following table lists the latest DeepSeek V4.1 Flash dedicated images on AscendHub. These images are released to pair with the vllm-ascend `deepseek-v4.1-flash` images. Their tags do not follow the general format above. For historical tags, see [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md).

| Tag | Dockerfile | Architecture | Image Contents |
|---|---|---|---|
| `vllm_ascend_deepseek_v4.1_flash-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |
| `vllm_ascend_deepseek_v4.1_flash-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |
| `vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |
| `vllm_ascend_deepseek_v4.1_flash-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/vllm_ascend_deepseek_v4.1_flash-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0+deepseek.v4.1.flash / vllm-ascend deepseek-v4.1-flash |

### Latest Version MindIE-Motor 3.1.1

The following table lists all images for the latest MindIE-Motor 3.1.1 release on AscendHub. These images are released to pair with the vllm-ascend v0.23.0.post1 images. For historical tags, see [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md).

| Tag | Dockerfile | Architecture | Image Contents |
|---|---|---|---|
| `3.1.1-vllm_ascend0.23.0.post1-a2-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a2-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a3-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |
| `3.1.1-vllm_ascend0.23.0.post1-a5-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.1.1 / vllm-ascend 0.23.0.post1 |

### Latest Beta Version MindIE-Motor 3.2.0b3

The following table lists all images for the MindIE-Motor 3.2.0b3 release on AscendHub. These images are released to pair with the vllm-ascend v0.26.0rc2 images, in which vllm-ascend fixes several critical issues. For historical tags, see [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md).

| Tag | Dockerfile | Architecture | Image Contents |
|---|---|---|---|
| `3.2.0b3-vllm_ascend0.26.0rc2-a2-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a2-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a3-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |
| `3.2.0b3-vllm_ascend0.26.0rc2-a5-openeuler24.03-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0b3 / vllm-ascend 0.26.0rc2 |

### MindIE-Motor 3.2.0

The following tables list vLLM-Ascend and SGLang images for the MindIE-Motor 3.2.0 release on AscendHub (2026/10/30). For historical tags, see [Supported Tags](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/supported_tags.md).

#### vLLM-Ascend Images

These images are released to pair with vLLM-Ascend v0.30.0.

| Tag | Dockerfile | Architecture | Image Contents |
|---|---|---|---|
| `3.2.0-vllm_ascend0.30.0-a2-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a2-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a2-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a2-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a3-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a3-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a3-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a3-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a5-ubuntu22.04-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a5-ubuntu22.04-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |
| `3.2.0-vllm_ascend0.30.0-a5-openeuler24.03-py3.12` | [Dockerfile](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docker/mindie-motor-vllm/3.2.0-vllm_ascend0.30.0-a5-openeuler24.03-py3.12/Dockerfile) | arm64 / x86_64 | motor 3.2.0 / vllm-ascend 0.30.0 |

#### SGLang Images

These images are released to pair with SGLang v0.5.21.

| Tag | Dockerfile | Architecture | Image Contents |
|---|---|---|---|
| `3.2.0-sglang0.5.21-a3-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0 / SGLang 0.5.21 |
| `3.2.0-sglang0.5.21-a5-ubuntu22.04-py3.12` | Dockerfile 待上传 | arm64 / x86_64 | motor 3.2.0 / SGLang 0.5.21 |

## Quick Start

### Prerequisites (Optional)

- Firmware and drivers have been installed on the host. Refer to [Environment Setup](https://www.hiascend.com/document/detail/en/mindie/310/servicedeploy/servicedev/docs/en/user_guide/environment_preparation.md) for details.
- Docker and Kubernetes have been installed on the host.

### Using Motor

See the [quick start guide](https://gitcode.com/Ascend/MindIE-Motor/blob/master/docs/zh/user_guide/quick_start.md).

### Build Locally

Each Dockerfile clones the pinned branch and commit during the build, then runs `build.sh` to install `motor` and `ccae_reporter`. **No local source tree or build context is required.** Replace `<tag>` with the desired combination and run from the repository root:

```bash
TAG="3.1.1-vllm_ascend0.23.0.post1-a2-ubuntu22.04-py3.12"

docker build --network=host \
    --platform=linux/arm64 \
    -t "mindie-motor:${TAG}" \
    -f "docker/mindie-motor-vllm/${TAG}/Dockerfile" \
    .
```

Each Dockerfile header comment contains the exact `--platform` value, source repository info, and full `docker build` command.

The `master` Dockerfile installs gcc / curl / libzmq so `build.sh` can locate or rustup-install cargo and pack both `libmindie_workload_shm.so` (required; missing library refuses the wheel) and `kv-conductor` (when libzmq is present). Default `SKIP_WORKLOAD_SHM_BUILD=0` and `SKIP_KV_CONDUCTOR_BUILD=0` force an in-image cargo rebuild even if the build context already contains a host-built `.so` or binary (glibc/ABI). Local `bash build.sh` reuses those files when they already exist. `build.sh` auto-skips kv-conductor if libzmq/pkg-config is missing; it does not apt-install libzmq. Override with `--build-arg SKIP_KV_CONDUCTOR_BUILD=1` to skip even when headers exist. Build the `.so` on the same OS/glibc as the runtime image.

---

## License

See the [Motor license](https://gitcode.com/Ascend/MindIE-Motor/blob/master/LICENSE) for license information included in these images.

As with all container images, pre-installed software packages (Python, system libraries, etc.) may be subject to their own licenses.
