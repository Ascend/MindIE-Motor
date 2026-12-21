# MindIE Motor Image Build Guide Based on Kylin

> This document describes the complete process of building an inference image containing MindIE Motor on a Kylin V11 (Kylin Linux Advanced Server V11, codename Swan25) aarch64 server, based on vLLM 0.30.0 and vllm-ascend 0.30.0, including version compatibility, build steps, image verification, image distribution, and common issue handling. For the reference Dockerfile accompanying this document, see [Appendix A](#appendix-a-reference-dockerfile).

## 1 Overview

### 1.1 Scope

This document applies to the following scenarios:

- The server OS is Kylin V11 aarch64, which is outside the OS coverage of the officially released images, so the MindIE Motor image needs to be built manually.
- The hardware is an Atlas 800I A3 super-node server (`SOC_VERSION=ascend910_9391`).
- The image needs to integrate vLLM, vllm-ascend, and MindIE Motor together for PD disaggregated or PD aggregated deployment.

Build machine requirements: aarch64 architecture, with access to the network addresses listed in [3.3 Network and Software Sources](#33-network-and-software-sources). The build machine does not need an NPU driver installed (the Dockerfile skips the CANN environment validation with `--force`), but the server that runs the image must have the matching NPU driver installed and mount the driver directory when running the container.

>[!NOTE]NOTE
> This document uses vLLM 0.30.0 + vllm-ascend 0.30.0 + CANN 9.2.1 as an example. The official version compatibility of vllm-ascend is subject to [Release Notes](../../release_note_motor_en.md) and the `requirements.txt` in the vllm-ascend release branch. When upgrading the engine version, adjust the version parameters in this document accordingly.

### 1.2 Image Version Compatibility

| Item | Version or description |
| --- | --- |
| Base image | `cr.kylinos.cn/kylin/kylin-server-platform:v11-2503` |
| OS inside the container | Kylin Linux Advanced Server V11 (Swan25), aarch64 |
| CANN | 9.2.1 (toolkit, A3-ops, nnal) |
| Python | 3.12.16 (compiled from source) |
| vLLM | 0.30.0 |
| vllm-ascend | `releases/v0.30.0` |
| torch (vLLM build dependency) | 2.13.0+cpu |
| torch (final runtime) | 2.10.0+cpu |
| torch_npu | 2.10.0.post7 |
| triton-ascend | 3.6.0.post2 |
| MindIE Motor | master branch source (3.1.0 inside the image at build time) |
| Output image | `mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor`, about 25 GB |

### 1.3 Differences from the Officially Released Images

- The officially released images cover Ubuntu, openEuler, and other operating systems; the Kylin image must be built manually following this document.
- This image does not include `moxing_framework`. If ModelArts moxing capabilities are needed, prepare the wheel separately and install it.
- This image does not include CCAE Reporter. If observability is needed, append the build and installation of `examples/features/observability` after building MindIE Motor.
- The reference Dockerfile uninstalls Ray during the image slim-down stage. If multi-machine Ray parallelism is needed, retain or reinstall Ray.
- This document only completes the in-image import and process startup verification. For the full inference link verification method, see [5.5 Full Link Verification Recommendations](#55-full-link-verification-recommendations).

## 2 Build Approach

### 2.1 Overall Flow

Image building is divided into the following stages, all completed in the same Dockerfile:

1. Use the Kylin base image as the base, install the build tools, and compile Python 3.12 from source.
2. Download and install the toolkit, A3-ops, and nnal subpackages of CANN 9.2.1 from Huawei OBS.
3. Create an in-image user and configure the pip and git mirror sources.
4. Install vLLM 0.30.0 (`VLLM_TARGET_DEVICE=empty`, without depending on NPU devices).
5. Install and compile vllm-ascend `releases/v0.30.0` from source.
6. Install fixed dependencies such as Mooncake, the mfcli kernel, and flash-linear-attention.
7. Compile the vLLM Rust frontend.
8. Slim down the image and organize the runtime dependencies.
9. Pull the MindIE Motor source, build the `motor` wheel (including kv-conductor), and install it.

### 2.2 Version Relationship

The `pyproject.toml` of vLLM 0.30.0 declares `torch==2.13.0` as a PEP517 build dependency, while the `requirements.txt` of vllm-ascend `releases/v0.30.0` requires the following runtime versions:

```text
torch==2.10.0
torch-npu==2.10.0.post7
torchvision==0.25.0
torchaudio==2.10.0
triton-ascend==3.6.0.post2
```

Therefore the build process is split into two phases:

1. Use torch 2.13.0 as the build dependency when building vLLM.
2. Replace with torch 2.10.0, TorchNPU 2.10.0.post7, and other runtime versions when installing the vllm-ascend dependencies.

In the final image, torch is 2.10.0+cpu, and vLLM can be imported normally. If an ABI issue arises with the vLLM runtime later, pin vLLM to a commit that exactly matches vllm-ascend 0.30.0 instead of the GitHub `v0.30.0` tag.

### 2.3 Kylin Adaptation Points

The differences between Kylin V11 and Ubuntu/openEuler need to be handled explicitly in the Dockerfile. The main adaptation points are as follows:

| Adaptation point | Handling |
| --- | --- |
| Basic commands such as `hostname` and `flock` are missing | Install `util-linux` and `hostname`; the CANN `.run` installer calls `flock`, `wget`, and `gcc` |
| The system Python is 3.11 | Compile Python 3.12.16 from source and install it to `/usr/local`; the pyACL of the CANN `.run` will be installed into the current `python3` |
| bisheng and cce-ld cannot find crt files | Link the `crt*.o` and `libgcc*` of GCC 12 to `/usr/lib64`, and set `LIBRARY_PATH` |
| The HCC g++ is GCC 7.3 | The HCC compiler is only used for AI CPU compilation; add a wrapper script for it that runs `unset CPLUS_INCLUDE_PATH` before execution, so that bisheng uses the GCC 12 header files |
| The system has no `clang-15` | Install the system `clang`; triton-ascend uses a cp312 wheel and is not compiled from source in the image |
| No `delgroup` command | Use `groupdel` instead, and run `userdel`, `groupdel`, and `groupadd` in sequence |
| No NPU driver on the build machine | Add `--force` to the `.run` in vllm-ascend's `build_aclnn.sh` to skip the environment validation |
| kv-conductor depends on libzmq and pkg-config | Install `zeromq-devel` and `pkgconfig`; otherwise the Rust `zmq` crate cannot be compiled |
| TLS MITM certificate in proxy environments | Inject the proxy CA and set the CA bundle environment variables, see [3.4 Proxy and Certificates (Optional)](#34-proxy-and-certificates-optional) |

### 2.4 Local wheelhouse

The torch 2.13.0 build dependency of vLLM, the runtime torch 2.10.0, triton 3.6.0, numpy 1.26.4, and the flash-linear-attention wheels are large (some wheels exceed 140 MB, of which the flash-linear-attention wheel is about 60 MB). When the build network accesses the PyTorch CDN or GitHub Releases through a proxy and is unstable, download the wheels in advance in an environment with internet access, and then install them by copying them into the image with the `COPY` instruction to avoid repeated build interruptions. The Dockerfile in Appendix A installs from the build-context `wheels/` directory by default; for the download commands, see [4.3 Prepare Local Wheels](#43-prepare-local-wheels).

## 3 Prerequisites

### 3.1 Hardware and Operating System

- Architecture: aarch64.
- Build machine OS: Linux; this document is verified on openEuler and Kylin hosts; the OS inside the container is Kylin V11.
- Runtime nodes: Atlas 800I A3 super-node servers with the NPU driver matching CANN 9.2.1 installed.

### 3.2 Software and Resources

- Docker Engine 24 or later, supporting BuildKit and `--platform linux/arm64`.
- Disk: the image is about 25 GB; together with the build cache and local wheels, reserve more than 50 GB of available space.
- Build context: the [reference Dockerfile](#appendix-a-reference-dockerfile), `wheels/` (the 7 wheels from [4.3 Prepare Local Wheels](#43-prepare-local-wheels); the Appendix Dockerfile installs from local by default), and the optional proxy CA `proxy-ca.pem`. The MindIE Motor source is automatically cloned from GitCode by the Dockerfile during the build stage and does not need to be downloaded in advance (if GitCode is unreachable, see [3.5 How to Obtain the MindIE Motor Source Code](#35-how-to-obtain-the-mindie-motor-source-code)).
- Recommend 32 GB or more of memory; compiling the vllm-ascend custom operators and the Rust frontend has high memory requirements.

### 3.3 Network and Software Sources

The build process needs to access the following network addresses:

| Purpose | Address |
| --- | --- |
| Kylin base image | `cr.kylinos.cn` |
| CANN installer | `ascend-repo.obs.cn-east-2.myhuaweicloud.com` |
| Python source | `repo.huaweicloud.com` |
| PyPI source | `pypi.tuna.tsinghua.edu.cn` |
| vLLM and vllm-ascend source | `github.com`, or configure the `GH_PROXY` parameter to use a mirror proxy |
| MindIE Motor source | `gitcode.com` |
| PyTorch CPU wheel | `download.pytorch.org` |
| Ascend PyPI source | `mirrors.huaweicloud.com/ascend/repos/pypi` |
| Mooncake wheel | `mindie.obs.cn-north-4.myhuaweicloud.com` |
| flash-linear-attention wheel | `github.com/flashserve/flash-linear-attention-npu/releases` |
| Rust toolchain | `mirrors.ustc.edu.cn/rust-static` |

>[!NOTE]NOTE
> The addresses above can be overridden through the `ARG` parameters in the Dockerfile. In an intranet environment, replace the corresponding addresses with internal mirror sources and ensure the build machine can resolve and access them.

### 3.4 Proxy and Certificates (Optional)

When the build network accesses the internet through a TLS proxy, the proxy re-signs certificates in a man-in-the-middle manner, and the Kylin base image does not contain that CA, so `yum` and `pip` report `self-signed certificate in certificate chain`. The Dockerfile in Appendix A has a built-in, removable CA injection section (`COPY proxy-ca.pem`, `update-ca-trust extract`, and the `PIP_CERT`, `REQUESTS_CA_BUNDLE`, `SSL_CERT_FILE`, `CURL_CA_BUNDLE`, and `GIT_SSL_CAINFO` environment variables). You only need to prepare the certificate file:

```bash
openssl s_client -connect <proxy address>:443 -showcerts </dev/null > chain.txt 2>&1
```

Extract the self-signed root certificate from the output, save it as `proxy-ca.pem`, and place it in the build directory. Before building, you can use `docker run --rm --network host ... bash -lc 'update-ca-trust extract; yum -y makecache'` to verify whether the CA takes effect.

>[!NOTE]NOTE
> It is not recommended to use `yum --setopt=sslverify=0` or `pip --trusted-host` to disable verification in a production image; these parameters should only be used for temporary troubleshooting. If the target network has no TLS man-in-the-middle, you can delete the entire CA injection section in Appendix A.

### 3.5 How to Obtain the MindIE Motor Source Code

The reference Dockerfile clones the MindIE Motor source from GitCode during the build stage. The repository and branch are specified with `MOTOR_REPO` and `MOTOR_REF`, and the commit can be pinned precisely with `MOTOR_COMMIT` to avoid the `master` branch drifting and making the image unreproducible.

>[!NOTE]NOTE
> If the build environment cannot access GitCode, download the source to the build directory in advance, and modify the Motor build stage in the Dockerfile to `COPY` the local source first and then run `bash build.sh`.

## 4 Build Steps

### 4.1 Pre-check

Run the following commands on the build machine to confirm the architecture, Docker version, and disk space:

```bash
uname -m
docker version
docker info | grep -E "Server Version|Storage Driver|Docker Root Dir"
df -h
```

Confirm whether the base image already exists:

```bash
docker images | grep kylin
```

### 4.2 Prepare the Build Directory and Dockerfile

```bash
mkdir -p /opt/motor-build && cd /opt/motor-build
```

Save the reference Dockerfile in [Appendix A](#appendix-a-reference-dockerfile) as `Dockerfile_motor_kylin`. The build directory structure is as follows:

```text
/opt/motor-build/
├── Dockerfile_motor_kylin
├── proxy-ca.pem           # Optional, proxy CA (3.4)
└── wheels/                # The 7 wheels from 4.3, directly COPY-ed by the Appendix Dockerfile
```

### 4.3 Prepare Local Wheels

Download the following wheels in an environment with internet access and place them in the `wheels` subdirectory of the build directory:

```bash
mkdir -p wheels && cd wheels

# 1) torch 2.13.0, the build dependency of vLLM
curl -k -L --retry 30 --retry-delay 2 --retry-all-errors -C - \
  -o 'torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl' \
  'https://download.pytorch.org/whl/cpu/torch-2.13.0%2Bcpu-cp312-cp312-manylinux_2_28_aarch64.whl'

# 2) torch 2.10.0, the vllm-ascend runtime
curl -k -L --retry 30 --retry-delay 2 --retry-all-errors -C - \
  -o 'torch-2.10.0+cpu-cp312-cp312-linux_aarch64.whl' \
  'https://download.pytorch.org/whl/cpu/torch-2.10.0%2Bcpu-cp312-cp312-linux_aarch64.whl'

# 3) torchvision and torchaudio
curl -k -L --retry 30 --retry-delay 2 --retry-all-errors -C - \
  -o 'torchvision-0.25.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl' \
  'https://download.pytorch.org/whl/cpu/torchvision-0.25.0%2Bcpu-cp312-cp312-manylinux_2_28_aarch64.whl'

curl -k -L --retry 30 --retry-delay 2 --retry-all-errors -C - \
  -o 'torchaudio-2.10.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl' \
  'https://download.pytorch.org/whl/cpu/torchaudio-2.10.0%2Bcpu-cp312-cp312-manylinux_2_28_aarch64.whl'

# 4) triton 3.6.0 (dependency of triton-ascend)
python3 -m pip download triton==3.6.0 \
  --no-deps --only-binary=:all: \
  --python-version 3.12 --implementation cp --abi cp312 \
  --platform manylinux_2_28_aarch64 \
  -d . -i https://pypi.tuna.tsinghua.edu.cn/simple

# 5) numpy 1.26.4 (version constraint of memfabric and memcache)
python3 -m pip download numpy==1.26.4 \
  --no-deps --only-binary=:all: \
  --python-version 3.12 --implementation cp --abi cp312 \
  --platform manylinux2014_aarch64 \
  -d . -i https://pypi.tuna.tsinghua.edu.cn/simple

# 6) flash-linear-attention wheel
curl -k -L --retry 20 --retry-delay 2 --retry-all-errors -C - \
  -o 'flash_linear_attention_npu_a3-26.9.1-py3-none-manylinux_2_34_aarch64.whl' \
  'https://github.com/flashserve/flash-linear-attention-npu/releases/download/v26.9.1-release/flash_linear_attention_npu_a3-26.9.1-py3-none-manylinux_2_34_aarch64.whl'
```

After the download completes, record the checksums with `sha256sum *.whl` for artifact management. The Dockerfile in Appendix A already directly `COPY`s these wheels (a total of 7: torch 2.13.0, torch 2.10.0, torchvision, torchaudio, triton, numpy, and FLA), so there is no need to modify the Dockerfile. If you do not use local wheels, delete the corresponding `COPY` and the local `pip install` in that layer, and change back to online installation.

### 4.4 Build the Image

Run the build command in the build directory to output the image `mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor`:

```bash
cd /opt/motor-build

export DOCKER_BUILDKIT=1

docker build --progress=plain --network=host --platform linux/arm64 \
  --build-arg PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple" \
  --build-arg MOTOR_REF="master" \
  --build-arg MOTOR_COMMIT="" \
  -f Dockerfile_motor_kylin \
  -t mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor \
  . 2>&1 | tee build.log
```

If the build network requires a proxy, export `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY` before `docker build`, and pass the same set of variables through `--build-arg` so that the `RUN` stages can also use the proxy.

Common build parameters are as follows; all can be overridden in the `ARG` of the Dockerfile:

| Parameter | Description | Value in this document |
| --- | --- | --- |
| `CANN_TOOLKIT_URL` / `CANN_OPS_URL` / `CANN_NNAL_URL` | Download addresses of the toolkit, A3-ops, and nnal of CANN 9.2.1 | Huawei OBS |
| `PYTHON_VERSION` | Python version | `3.12.16` |
| `VLLM_TAG` | vLLM version | `v0.30.0` |
| `VLLM_ASCEND_BRANCH` | vllm-ascend branch | `releases/v0.30.0` |
| `SOC_VERSION` | Chip model | `ascend910_9391` |
| `MOTOR_REPO` | MindIE Motor repository address | `https://gitcode.com/Ascend/MindIE-Motor.git` |
| `MOTOR_REF` | Branch or tag used for building | `master` |
| `MOTOR_COMMIT` | Pinned commit; used first when non-empty | Empty |
| `PIP_INDEX_URL` | pip software source | `https://pypi.tuna.tsinghua.edu.cn/simple` |

>[!NOTE]NOTE
> The CANN version has no independent variable; `9.2.1` is hard-coded in the three `.run` download addresses and the `/usr/local/Ascend/cann-9.2.1` path inside the image, so a full-text replacement is needed to change the version.
> The table above only lists the common parameters. For all `ARG`s (including the commit of each repository, the Mooncake/FLA wheels, the Rust mirror source, the user and UID/GID, etc.) and their defaults, see the declaration section at the beginning of Appendix A.
> The image user is determined by four parameters: `USER`/`GROUP`/`U_ID`/`GID` (default `aiuser`/1001). The user directory and `HOME` in the Dockerfile both reference these parameters; when customizing, pass all four together, for example `--build-arg USER=motor --build-arg GROUP=motor --build-arg U_ID=1002 --build-arg GID=1002`.
> The FLA wheel is determined by `FLA_VERSION`/`FLA_WHL`; when overriding, place the corresponding file in `wheels/` at the same time (Appendix A copies it with `COPY wheels/${FLA_WHL}`).
> `MOTOR_REF=master` is only suitable for development verification. In a production environment, pin the MindIE Motor version through `MOTOR_COMMIT`, and pin the vLLM and vllm-ascend commits at the same time.

### 4.5 Monitor the Build Process

```bash
ps -ef | grep -E "docker build|pip|wget"              # build process
docker ps --format '{{.ID}} {{.Image}} {{.Command}}'  # build container
tail -c 3000 build.log                                # log tail
df -h                                                 # disk usage
```

BuildKit log keywords: `#N [x/y] RUN ...` (the x/y-th step of layer N), `CACHED` (cache hit, not re-run), `DONE` (the layer succeeded), `ERROR: process ... did not complete successfully` (the layer failed), and `[output clipped, log limit 2MiB reached]` (a single layer's log exceeds 2 MiB and was truncated, which does not mean failure; use `tail -c` to view the tail).

## 5 Image Verification

### 5.1 Version and Dependency Import

```bash
docker run --rm --network host \
  mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor \
  bash -lc '
    cat /etc/os-release | head -4
    python3 --version
    source /usr/local/Ascend/cann-9.2.1/set_env.sh
    source /usr/local/Ascend/nnal/atb/set_env.sh
    python3 -c "import torch, torch_npu, vllm, vllm_ascend, motor; print(torch.__version__, torch_npu.__version__, vllm.__version__, motor.__version__)"
  '
```

The expected output is consistent with the version compatibility in Section 1.2: `Kylin Linux Advanced Server V11`, `Python 3.12.16`, and `2.10.0+cpu 2.10.0.post7 0.30.0 3.1.0`.

### 5.2 kv-conductor Verification

kv-conductor is packaged as a binary inside the `motor` wheel:

```bash
docker run --rm --network host \
  mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor \
  bash -lc '
    python3 -c "from motor.kv_conductor import get_binary_path; import os; p=get_binary_path(); print(p, os.path.isfile(str(p)))"
    python3 -m motor.kv_conductor --help | head -8
  '
```

The expected output is that the binary path exists and `--help` prints normally, for example `/usr/local/lib/python3.12/site-packages/motor/kv_conductor/bin/kv-conductor True`. If it is `False`, see [7.8 kv-conductor Not Packaged into the Wheel](#78-kv-conductor-not-packaged-into-the-wheel).

### 5.3 Motor Component Import and examples Check

```bash
docker run --rm --network host \
  mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor \
  bash -lc '
    python3 -c "import importlib; [importlib.import_module(m) for m in [\"motor.coordinator.main\",\"motor.controller.main\",\"motor.node_manager.main\",\"motor.kv_conductor\",\"kubernetes\"]]; print(\"MOTOR_IMPORT_OK\")"
    ls -ld /tmp/motor /tmp/motor/examples
  '
```

Expected: `MOTOR_IMPORT_OK` is printed, and `/tmp/motor` and `/tmp/motor/examples` exist (owned by `aiuser`).

### 5.4 Process Startup Verification

This section does not mount the NPU; it only verifies whether the MindIE Motor and kv-conductor processes in the image can start normally.

```bash
mkdir -p /opt/motor-smoke/logs && chmod 777 /opt/motor-smoke/logs
docker rm -f motor-smoke-test kv-conductor-smoke-test >/dev/null 2>&1 || true

docker run -d --name motor-smoke-test --network host \
  -v /opt/motor-smoke/logs:/opt/motor-logs -e MOTOR_LOG_PATH=/opt/motor-logs \
  mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor \
  bash -lc 'source /usr/local/Ascend/cann-9.2.1/set_env.sh; source /usr/local/Ascend/nnal/atb/set_env.sh; exec python3 -m motor.coordinator.main'
sleep 20
curl -sS --max-time 5 http://127.0.0.1:1026/liveness
curl -sS --max-time 5 http://127.0.0.1:1026/readiness

docker run -d --name kv-conductor-smoke-test --network host \
  mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor \
  bash -lc 'exec python3 -m motor.kv_conductor --host 127.0.0.1 --port 13333'
sleep 8
curl -sS --max-time 5 http://127.0.0.1:13333/health
curl -sS --max-time 5 http://127.0.0.1:13333/workers
docker rm -f motor-smoke-test kv-conductor-smoke-test
```

Expected: the Coordinator container is `Up`, and the log shows `MgmtProcess`, `ObsProcess`, `InferenceWorkers` started successfully, `Scheduler started`, and `Uvicorn running on http://127.0.0.1:1026`; `/liveness` returns `{"status":"ok","message":"Coordinator is alive"}`, and `/readiness` returns `{"status":"ok","message":"Coordinator is ok","ready":false}` (starting with an empty topology and no registered P/D instances is normal). kv-conductor's `/health` returns `OK`, and `/workers` returns `{"indexer":[],"workers":[]}` (no registered workers, which is normal).

### 5.5 Full Link Verification Recommendations

The full link must be verified on a server with the NPU driver installed: confirm that `npu-smi info` works, start the P/D vLLM instances, register the instances with `python3 -m motor.coordinator.register`, request `/v1/completions` or `/v1/chat/completions`, and after enabling KV Cache affinity, check the `matched` and `hit` metrics and the `/workers` return of kv-conductor. For the deployment method, see [PD Disaggregated Service Deployment](../deployment/k8s/pd_disaggregation_deployment.md) or [PD Aggregated Service Deployment](../deployment/k8s/pd_aggregation_deployment.md).

## 6 Image Export and Distribution

```bash
# Export
docker save mindie-motor:0.30.0-cann9.2.1-a3-kylin-v11-motor -o mindie-motor-0.30.0-cann9.2.1-a3-kylin-v11-motor.tar
# Import on other servers
docker load -i mindie-motor-0.30.0-cann9.2.1-a3-kylin-v11-motor.tar
# When the K8s cluster uses containerd, import directly into the k8s namespace
ctr -n k8s.io images import mindie-motor-0.30.0-cann9.2.1-a3-kylin-v11-motor.tar
```

>[!NOTE]NOTE
> When deploying a K8s cluster, load the image to all nodes in the cluster. For details, see [Image Installation](./build_motor_image_from_vllm_ascend.md).

## 7 Common Issue Handling

### 7.1 docker pull Reports Proxy Authentication Required

Cause: the proxy password of the Docker daemon contains special characters such as `@` that are not percent-encoded. Handling: without modifying the shared daemon, use `skopeo` to export the archive with a correctly encoded proxy and then import it:

```bash
env HTTPS_PROXY="http://<proxy user>:<encoded password>@<proxy address>:<port>" \
    HTTP_PROXY="http://<proxy user>:<encoded password>@<proxy address>:<port>" \
  skopeo copy --src-tls-verify=false \
  docker://cr.kylinos.cn/kylin/kylin-server-platform:v11-2503 \
  docker-archive:./kylin-v11-2503.tar:cr.kylinos.cn/kylin/kylin-server-platform:v11-2503

docker load -i ./kylin-v11-2503.tar
```

If the daemon proxy must be fixed, adjust `/etc/systemd/system/docker.service.d/` during a maintenance window and then run `systemctl daemon-reload && systemctl restart docker`.

### 7.2 yum Reports self-signed certificate in certificate chain

The build network has a TLS man-in-the-middle proxy, and the Kylin base image does not contain the proxy CA. Handling: prepare `proxy-ca.pem` following [3.4 Proxy and Certificates](#34-proxy-and-certificates-optional) (the Dockerfile in Appendix A already has the injection section built in), and then verify with `yum makecache`.

### 7.3 Download Interrupted for Wheels Such as torch, triton, numpy, and FLA

The symptom is `error: incomplete-download` or `Connection interrupted while downloading`; the FLA GitHub Release wheel (about 60 MB) also shows no progress for a long time when downloaded through a proxy. Cause: the PyTorch CDN and GitHub Releases are unstable through a proxy, and the PEP517 build isolation of vLLM repeatedly downloads the build dependencies. Handling: pre-download the wheels following [4.3 Prepare Local Wheels](#43-prepare-local-wheels) and have the Appendix A Dockerfile install them directly via `COPY`; install vLLM with `--no-build-isolation`; install the local torch, torchvision, torchaudio, triton, and numpy before installing the vllm-ascend dependencies.

### 7.4 rm Reports Operation not permitted

The files `COPY`-ed to `/tmp` are owned by root, while `RUN` executes as a normal user and `/tmp` has the sticky bit. Handling: use `sudo rm -f`, or place the wheels in a directory writable by the normal user and `chown` them.

### 7.5 Kylin Has No delgroup, or the GID Is Occupied

During the user-creation stage, `delgroup` does not exist, or the GID is already occupied, causing `groupadd` to fail. The Dockerfile in Appendix A has been changed to check with `getent` first and then run `userdel`, `groupdel`, and `groupadd` in sequence, so no manual patch is needed.

### 7.6 docker run Reports docker0 or veth Errors

The host Docker bridge network is abnormal. Bypass it by consistently using `--network host` for building and verification.

### 7.7 Build Log Is Truncated

`[output clipped, log limit 2MiB reached]` is the 2 MiB per-layer log limit of BuildKit and does not mean the build failed. Use `--progress=plain` to redirect to `build.log`, view the tail with `tail -c 3000 build.log`, or check the final `DONE`/`ERROR` status of that layer.

### 7.8 kv-conductor Not Packaged into the Wheel

Symptom: `motor` can be imported, but `motor/kv_conductor/bin/kv-conductor` does not exist, or `python3 -m motor.kv_conductor` reports an error. Cause: `build.sh` skips kv-conductor when cargo, libzmq, or pkg-config is missing. Handling: confirm that `zeromq-devel`, `pkgconfig`, `g++`, and the Rust toolchain are installed in the image, check the build log, and use `unzip -l dist/motor-*.whl | grep -E 'kv-conductor|libmindie_workload_shm.so'` to confirm the wheel contents.

### 7.9 pip check Dependency Conflicts

| Message | Description |
| --- | --- |
| `flash-linear-attention-npu-a3` is missing `expecttest` | An FLA test dependency; it does not affect the main inference flow |
| `vllm` is missing `anthropic` | It was uninstalled during the image slim-down stage; reinstall it if you use the Anthropic Messages API |
| `vllm-ascend` requires `fastapi<0.124.0` | The upstream constraints of vLLM 0.30 and vllm-ascend 0.30.0 conflict; verify together with the API paths and, if necessary, pin to mutually matching commits |
| `opencv-python-headless` requires `numpy>=2` | memfabric and memcache constrain numpy to 1.26.4; this only affects the OpenCV image and video paths |

### 7.10 Ray Being Uninstalled Affects Multi-machine Deployment

The reference Dockerfile runs `pip uninstall -y ray` during the image slim-down stage. If PD disaggregation or multi-machine vLLM parallelism depends on Ray, retain or reinstall Ray in the image; otherwise the multi-machine distributed capability is unavailable.

## 8 Known Limitations

1. `moxing_framework` is not installed; install it separately if ModelArts moxing capabilities are needed.
2. CCAE Reporter is not installed; append the build of `examples/features/observability` if observability is needed.
3. Ray is uninstalled by default; restore it for multi-machine Ray scenarios.
4. There is an upstream conflict in the FastAPI version constraints between vLLM 0.30 and vllm-ascend 0.30.0; interfaces involving FastAPI routing need separate verification.
5. This document only completes the in-image import and process startup verification; the full inference link verification on NPUs is not completed.
6. `MOTOR_REF=master` is not suitable for reproducible delivery; in a production environment, pin `MOTOR_COMMIT`, `VLLM_COMMIT`, and `VLLM_ASCEND_COMMIT`.
7. The OS differences between Kylin V11 and the official images need continuous attention; kernel, glibc, and GCC version changes may introduce new adaptation points.

## Appendix A: Reference Dockerfile

The following is the complete Dockerfile for building the MindIE Motor image on Kylin V11 aarch64; all the adaptation points in each section of the main text are already solidified in it. Save it as `Dockerfile_motor_kylin` in the build directory and build it following [4.4 Build the Image](#44-build-the-image). The build context needs to include the `wheels/` directory from [4.3 Prepare Local Wheels](#43-prepare-local-wheels); if the build network has a TLS man-in-the-middle proxy, also place `proxy-ca.pem` in it (if there is no proxy, delete the CA injection section).

```dockerfile
FROM cr.kylinos.cn/kylin/kylin-server-platform:v11-2503

SHELL ["/bin/bash", "-c"]

ARG PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"
ARG PIP_TRUSTED_HOST="pypi.tuna.tsinghua.edu.cn"
ARG GH_PROXY=""

# CANN 9.2.1 A3, using the same set of .run as Ascend/cann-container-image 9.2.1-a3
# Note: the CANN version has no variable. 9.2.1 is hard-coded in the three .run download URLs and in the other 31 places in this file
# under the /usr/local/Ascend/cann-9.2.1 path and ASCEND_HOME_PATH; to change the CANN version, replace "9.2.1" globally.
ARG CANN_TOOLKIT_URL="https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.2.1/Ascend-cann-toolkit_9.2.1_linux-aarch64.run"
ARG CANN_OPS_URL="https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.2.1/Ascend-cann-A3-ops_9.2.1_linux-aarch64.run"
ARG CANN_NNAL_URL="https://ascend-repo.obs.cn-east-2.myhuaweicloud.com/CANN/CANN%209.2.1/Ascend-cann-nnal_9.2.1_linux-aarch64.run"

ARG PYTHON_VERSION="3.12.16"
ARG PYTHON_SRC_URL="https://repo.huaweicloud.com/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tgz"

ARG VLLM_REPO="https://github.com/vllm-project/vllm.git"
ARG VLLM_TAG="v0.30.0"
ARG VLLM_COMMIT=""
ARG VLLM_ASCEND_REPO="https://github.com/vllm-project/vllm-ascend.git"
ARG VLLM_ASCEND_BRANCH="releases/v0.30.0"
ARG VLLM_ASCEND_COMMIT=""
ARG MOTOR_REPO="https://gitcode.com/Ascend/MindIE-Motor.git"
ARG MOTOR_REF="master"
ARG MOTOR_COMMIT=""
ARG SOC_VERSION="ascend910_9391"
ARG COMPILE_CUSTOM_KERNELS=1
ARG PYTORCH_INDEX_URL="https://download.pytorch.org/whl/cpu/"
ARG ASCEND_INDEX_URL="https://mirrors.huaweicloud.com/ascend/repos/pypi"

# Note: the OBS directory name is v0.3.14.rc1, but the wheel file actually stored in that directory is named 0.3.13 (inconsistent naming on the release side,
# not a typo). When upgrading Mooncake, change the directory name and the file name together.
ARG MOONCAKE_OBS_PREFIX="https://mindie.obs.cn-north-4.myhuaweicloud.com/buildtools/docker_images_tools/Mooncake/v0.3.14.rc1"
ARG MOONCAKE_WHL="mooncake_transfer_engine-0.3.13-cp312-cp312-manylinux_2_35_aarch64.whl"
ARG FLA_VERSION="26.9.1"
ARG FLA_WHL="flash_linear_attention_npu_a3-${FLA_VERSION}-py3-none-manylinux_2_34_aarch64.whl"


ARG RUSTUP_DIST_SERVER="https://mirrors.ustc.edu.cn/rust-static"
ARG RUSTUP_UPDATE_ROOT="https://mirrors.ustc.edu.cn/rust-static/rustup"
ARG CRATES_IO_INDEX="https://mirrors.ustc.edu.cn/crates.io-index/"

ARG USER=aiuser
ARG U_ID=1001
ARG GID=1001
ARG GROUP=aiuser

ENV SOC_VERSION=${SOC_VERSION} \
    COMPILE_CUSTOM_KERNELS=${COMPILE_CUSTOM_KERNELS} \
    TASK_QUEUE_ENABLE=1 \
    OMP_NUM_THREADS=1 \
    ASCEND_HOME_PATH=/usr/local/Ascend/cann-9.2.1

WORKDIR /workspace

# Enterprise proxy HTTPS interception CA; used together with proxy-ca.pem in the build context.
# If the target environment is not that proxy, delete this section.
COPY proxy-ca.pem /etc/pki/ca-trust/source/anchors/proxy-ca.pem
RUN update-ca-trust extract

ENV PIP_CERT=/etc/pki/tls/certs/ca-bundle.crt \
    REQUESTS_CA_BUNDLE=/etc/pki/tls/certs/ca-bundle.crt \
    SSL_CERT_FILE=/etc/pki/tls/certs/ca-bundle.crt \
    CURL_CA_BUNDLE=/etc/pki/tls/certs/ca-bundle.crt \
    GIT_SSL_CAINFO=/etc/pki/tls/certs/ca-bundle.crt

#================ 1. System tools + hostname (must be before the CANN .run, root) ================
# The .run subpackages call flock (util-linux), wget, and gcc.
# The Kylin base image often has no hostname command, which the CANN/business scripts call directly.
# Kylin yum has no clang-15: install the system clang. triton-ascend uses a cp312 wheel and is not compiled from source in the image.
# protobuf-devel provides protoc for the vLLM Rust frontend.
RUN set -e && \
    yum install -y \
        util-linux hostname \
        git vim wget curl net-tools pciutils which findutils file sudo \
        gcc gcc-c++ gcc-gfortran make cmake patch clang \
        automake autoconf libtool binutils \
        tar gzip bzip2 xz unzip zip \
        zlib-devel libffi-devel openssl openssl-devel sqlite-devel \
        readline-devel ncurses-devel bzip2-devel xz-devel gdbm-devel libuuid-devel \
        lapack-devel blas-devel \
        numactl numactl-devel libibverbs-devel \
        jemalloc jemalloc-devel hiredis-devel zeromq-devel \
        protobuf-devel \
        python3-devel python3-pip && \
    yum clean all && \
    rm -rf /var/cache/yum/* && \
    command -v hostname

# pkg-config lets kv-conductor's zmq-sys build script find libzmq.
RUN yum install -y pkgconfig || yum install -y pkgconf-pkg-config || yum install -y pkgconf

#================ 2. Compile Python 3.12 from source (root) ================
# The CANN .run installs pyACL into the current python3. Put 3.12 first in PATH.
# /usr/bin/python3 is still the system-provided 3.11.
# 3.12.16 matches the Python minor version used by the official CANN 9.2.1 image.
RUN set -e && \
    uname -m | grep -qx aarch64 && \
    unset LIBRARY_PATH && \
    cd /tmp && \
    wget -nv --tries=3 --timeout=120 "${PYTHON_SRC_URL}" -O Python.tgz && \
    tar -xzf Python.tgz && \
    cd Python-${PYTHON_VERSION} && \
    ./configure --prefix=/usr/local --enable-shared --with-ensurepip=install || { \
        echo '----- config.log (compiler test) -----'; \
        grep -n -A 40 'cannot create executables\|crt1.o\|libgcc_s' config.log | head -n 80 || true; \
        exit 1; \
    } && \
    make -j"$(nproc)" && \
    make altinstall && \
    echo /usr/local/lib >/etc/ld.so.conf.d/python3.12.conf && \
    ldconfig && \
    ln -sf /usr/local/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/local/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/local/bin/pip3.12 /usr/local/bin/pip3 && \
    ln -sf /usr/local/bin/pip3.12 /usr/local/bin/pip && \
    cd / && rm -rf /tmp/Python-${PYTHON_VERSION} /tmp/Python.tgz && \
    export PATH="/usr/local/bin:${PATH}" && \
    export LD_LIBRARY_PATH="/usr/local/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}" && \
    python3 --version && \
    python3 -c 'import sys; assert sys.version_info[:2] == (3, 12), sys.version' && \
    pip config set global.index-url "${PIP_INDEX_URL}" && \
    pip config set global.trusted-host "${PIP_TRUSTED_HOST}" && \
    python3 -m pip install --upgrade pip setuptools wheel && \
    python3 -m pip install \
        attrs 'numpy<2.0.0' decorator sympy cffi pyyaml pathlib2 psutil \
        protobuf scipy requests absl-py wheel typing_extensions && \
    pip cache purge

ENV PATH="/usr/local/bin:${PATH}" \
    LD_LIBRARY_PATH="/usr/local/lib"

# LIBRARY_PATH is only for bisheng to find libgcc_s later; it is placed after the Python compilation.
# "12" is the GCC major version measured on kylin-server-platform:v11-2503.
ENV LIBRARY_PATH="/usr/lib/gcc/aarch64-kylin-linux/12"

#================ 2b. crt fallback for bisheng/cce-ld (must be after the Python compilation, root) ================
RUN set -e && \
    link_if_distinct() { \
        src="$1"; dest="$2"; \
        [ -f "${src}" ] || return 0; \
        [ "$(readlink -f "${src}")" = "$(readlink -f "${dest}" 2>/dev/null || true)" ] && return 0; \
        [ "${src}" = "${dest}" ] && return 0; \
        ln -sfn "${src}" "${dest}"; \
    }; \
    GCC_CRT_DIR="$(dirname "$(gcc -print-file-name=crtbeginS.o)")" && \
    echo "GCC_CRT_DIR=${GCC_CRT_DIR}" && \
    for f in crt1.o crti.o crtn.o crtbegin.o crtbeginS.o crtbeginT.o crtend.o crtendS.o; do \
        link_if_distinct "${GCC_CRT_DIR}/${f}" "/usr/lib64/${f}"; \
    done && \
    link_if_distinct "$(gcc -print-libgcc-file-name)" /usr/lib64/libgcc.a && \
    LIBGCC_S="$(gcc -print-file-name=libgcc_s.so)" && \
    link_if_distinct "${LIBGCC_S}" /usr/lib64/libgcc_s.so && \
    if [ -f "${LIBGCC_S}" ]; then \
        REAL_SO1="$(find "$(dirname "${LIBGCC_S}")" -maxdepth 1 -name 'libgcc_s.so.1' 2>/dev/null | head -1)"; \
        link_if_distinct "${REAL_SO1}" /usr/lib64/libgcc_s.so.1; \
    fi && \
    echo 'int main(void){return 0;}' | gcc -x c - -o /tmp/cc-test && rm -f /tmp/cc-test

#================ 3. CANN 9.2.1 A3: toolkit -> A3-ops -> nnal (root) ================
# The installer generates /usr/local/Ascend/cann-9.2.1, and ascend-toolkit/latest points to it.
# The nnal install script requires sourcing the toolkit's set_env.sh first.
RUN set -e && \
    uname -m | grep -qx aarch64 && \
    cd /tmp && \
    wget -nv --tries=3 --timeout=120 --header="Referer: https://www.hiascend.com/" \
        "${CANN_TOOLKIT_URL}" -O Ascend-cann-toolkit.run && \
    wget -nv --tries=3 --timeout=120 --header="Referer: https://www.hiascend.com/" \
        "${CANN_OPS_URL}" -O Ascend-cann-ops.run && \
    wget -nv --tries=3 --timeout=120 --header="Referer: https://www.hiascend.com/" \
        "${CANN_NNAL_URL}" -O Ascend-cann-nnal.run && \
    chmod +x Ascend-cann-toolkit.run Ascend-cann-ops.run Ascend-cann-nnal.run && \
    ./Ascend-cann-toolkit.run --quiet --install --install-for-all && \
    ./Ascend-cann-ops.run --quiet --install --install-for-all && \
    if [ ! -f /usr/local/Ascend/cann-9.2.1/set_env.sh ] && [ -f /usr/local/Ascend/ascend-toolkit/set_env.sh ]; then \
        ln -sfn /usr/local/Ascend/ascend-toolkit/set_env.sh /usr/local/Ascend/cann-9.2.1/set_env.sh; \
    fi && \
    test -f /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    ./Ascend-cann-nnal.run --quiet --install --install-for-all && \
    test -f /usr/local/Ascend/nnal/atb/set_env.sh && \
    rm -f /tmp/Ascend-cann-*.run

#================ 4. Create aiuser (UID/GID 1001) and hand over Python and the working directories (root) ================
RUN set -e && \
    if getent passwd ${U_ID} >/dev/null; then \
        userdel -r "$(getent passwd ${U_ID} | cut -d: -f1)" || true; \
    fi && \
    if getent group ${GID} >/dev/null; then \
        groupdel "$(getent group ${GID} | cut -d: -f1)" || true; \
    fi && \
    groupadd -g ${GID} ${GROUP} && \
    useradd -m -u ${U_ID} -g ${GID} -s /bin/bash -c "AI User" ${USER} && \
    mkdir -p /etc/sudoers.d && \
    echo "${USER} ALL=(ALL) NOPASSWD:ALL" >/etc/sudoers.d/${USER} && \
    chmod 440 /etc/sudoers.d/${USER} && \
    sed -i '/# If not running interactively/,/^esac$/d' /home/${USER}/.bashrc

RUN set -e && \
    mkdir -p /workspace /vllm-workspace && \
    chown -R ${U_ID}:${GID} \
        /workspace /vllm-workspace /home/${USER} \
        /usr/local/lib/python3.12 /usr/local/bin

#================ 5. Switch to aiuser and configure git/pip mirrors ================
USER ${USER}
ENV HOME=/home/${USER}
WORKDIR /home/${USER}

RUN set -e && \
    git config --global url."${GH_PROXY}https://github.com/".insteadOf "https://github.com/" && \
    pip config --user set global.index-url "${PIP_INDEX_URL}" && \
    pip config --user set global.trusted-host "${PIP_TRUSTED_HOST}"

#================ 6. modelscope + ray + protobuf (the same constraints as the official Dockerfile.a3) ================
# ray is installed here at the official version. It will be uninstalled in the security remediation section.
RUN set -e && \
    python3 -m pip install 'modelscope<1.38' 'ray>=2.47.1,<=2.48.0' 'protobuf>3.20.0' && \
    pip cache purge

#================ 7. vLLM @ v0.30.0 (or VLLM_COMMIT) ================
RUN set -e && \
    if [ -n "${VLLM_COMMIT}" ]; then \
        git init /vllm-workspace/vllm && \
        git -C /vllm-workspace/vllm fetch --depth 1 "${VLLM_REPO}" "${VLLM_COMMIT}" && \
        git -C /vllm-workspace/vllm checkout FETCH_HEAD; \
    else \
        git clone --depth 1 -b "${VLLM_TAG}" "${VLLM_REPO}" /vllm-workspace/vllm; \
    fi && \
    git -C /vllm-workspace/vllm rev-parse HEAD

# Pre-place the torch wheel to avoid download failure caused by unstable access to download.pytorch.org from the build machine.
# The local wheel file names match the download list in Section 4.3; both places must be updated together when upgrading the version.
COPY wheels/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl /tmp/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl

# On Python 3.12, vLLM needs setuptools>=77,<81 to avoid losing distutils after upgrading to 81.
# Install the PEP517 build dependencies of vLLM first and disable build isolation to avoid the isolated build environment downloading torch again.
# Uninstall the GPU version of triton on Ascend. triton-ascend is installed later by the vllm-ascend dependencies.
RUN set -e && \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    source /usr/local/Ascend/nnal/atb/set_env.sh && \
    python3 -m pip install 'setuptools>=77.0.3,<81' cmake ninja packaging setuptools-scm setuptools-rust wheel jinja2 && \
    python3 -m pip install /tmp/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl && \
    VLLM_TARGET_DEVICE="empty" python3 -m pip install -e "/vllm-workspace/vllm" \
        --no-build-isolation --extra-index-url ${PYTORCH_INDEX_URL} && \
    python3 -m pip uninstall -y triton && \
    pip cache purge

#================ 8. vllm-ascend @ releases/v0.30.0 (the official is COPY; here it is changed to git clone) ================
RUN set -e && \
    if [ -n "${VLLM_ASCEND_COMMIT}" ]; then \
        git init /vllm-workspace/vllm-ascend && \
        git -C /vllm-workspace/vllm-ascend fetch --depth 1 "${VLLM_ASCEND_REPO}" "${VLLM_ASCEND_COMMIT}" && \
        git -C /vllm-workspace/vllm-ascend checkout FETCH_HEAD; \
    else \
        git clone --depth 1 -b "${VLLM_ASCEND_BRANCH}" "${VLLM_ASCEND_REPO}" /vllm-workspace/vllm-ascend; \
    fi && \
    git -C /vllm-workspace/vllm-ascend rev-parse HEAD

# requirements.txt contains arctic-inference. Its setup.py imports torch,
# and torch 2.10 imports torch_npu as a side effect. Remove it first and install it separately in the next step.
# Also pre-place the torch/torchvision/torchaudio 2.10 CPU wheels to avoid unstable downloads.
# triton must be handled in three steps, none of which can be omitted:
#   ① First install the local 3.6.0 wheel so that requirements resolution does not download from the PyTorch index;
#   ② The requirements install may replace triton with the GPU version; uninstall it uniformly afterward;
#   ③ Before compiling vllm-ascend, reinstall the local wheel (triton-ascend depends on triton==3.6.0).
COPY wheels/torch-2.10.0+cpu-cp312-cp312-linux_aarch64.whl \
     wheels/torchvision-0.25.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl \
     wheels/torchaudio-2.10.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl \
     wheels/triton-3.6.0-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl \
     wheels/numpy-1.26.4-cp312-cp312-manylinux_2_17_aarch64.manylinux2014_aarch64.whl \
     /tmp/wheels/
RUN set -e && \
    export PIP_EXTRA_INDEX_URL="${ASCEND_INDEX_URL}" && \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    source /usr/local/Ascend/nnal/atb/set_env.sh && \
    python3 -m pip install \
        /tmp/wheels/torch-2.10.0+cpu-cp312-cp312-linux_aarch64.whl \
        /tmp/wheels/torchvision-0.25.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl \
        /tmp/wheels/torchaudio-2.10.0+cpu-cp312-cp312-manylinux_2_28_aarch64.whl \
        /tmp/wheels/triton-3.6.0-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl \
        /tmp/wheels/numpy-1.26.4-cp312-cp312-manylinux_2_17_aarch64.manylinux2014_aarch64.whl && \
    grep -v '^arctic-inference' /vllm-workspace/vllm-ascend/requirements.txt \
        > /tmp/requirements-no-arctic.txt && \
    python3 -m pip install -r /tmp/requirements-no-arctic.txt \
        --extra-index-url ${PYTORCH_INDEX_URL} && \
    (python3 -m pip uninstall -y triton || true) && \
    python3 -m pip install attrs googleapis-common-protos ninja 'setuptools>=77.0.3,<81' && \
    rm -f /tmp/requirements-no-arctic.txt && \
    pip cache purge

RUN set -e && \
    export PIP_EXTRA_INDEX_URL="${ASCEND_INDEX_URL}" && \
    export TORCH_DEVICE_BACKEND_AUTOLOAD=0 && \
    CANN_LIB="" && \
    for d in \
        /usr/local/Ascend/cann-9.2.1/lib64 \
        /usr/local/Ascend/cann-9.2.1/devlib \
        /usr/local/Ascend/cann-9.2.1/aarch64-linux/lib64 \
        /usr/local/Ascend/cann-9.2.1/aarch64-linux/devlib \
        /usr/local/lib; do \
        [ -d "${d}" ] && CANN_LIB="${CANN_LIB:+${CANN_LIB}:}${d}"; \
    done && \
    export LD_LIBRARY_PATH="${CANN_LIB}${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}" && \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    source /usr/local/Ascend/nnal/atb/set_env.sh && \
    python3 -m pip install nanobind && \
    python3 -m pip install --no-build-isolation arctic-inference==0.1.1 \
        --extra-index-url ${PYTORCH_INDEX_URL} && \
    pip cache purge

# Step ③ of the three-step triton handling (see the previous layer's comments for ① and ②):
# triton-ascend depends on triton==3.6.0; reinstall it here from the local wheel to avoid accessing the PyTorch index again.
RUN python3 -m pip install /tmp/wheels/triton-3.6.0-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl

#================ 9. Compile and install vllm-ascend on Kylin ================
# The HCC g++/c++ is GCC 7.3, and only compiles AICPU. The wrapper unsets CPLUS_INCLUDE_PATH.
# bisheng uses the CPLUS_INCLUDE_PATH exported by this layer (GCC 12 headers).
# Add --force to the .run in build_aclnn.sh to skip the environment validation on a driverless build machine.
# hcc/bin is owned by root; use sudo to rewrite. The source is in /vllm-workspace/vllm-ascend and is owned by aiuser.
RUN set -e && \
    if [ -d /usr/local/Ascend/ascend-toolkit/latest/toolkit/toolchain/hcc/bin ]; then \
        HCC_BIN=/usr/local/Ascend/ascend-toolkit/latest/toolkit/toolchain/hcc/bin; \
    elif [ -d /usr/local/Ascend/cann-9.2.1/toolkit/toolchain/hcc/bin ]; then \
        HCC_BIN=/usr/local/Ascend/cann-9.2.1/toolkit/toolchain/hcc/bin; \
    else \
        echo "hcc bin not found under cann-9.2.1" >&2; \
        find /usr/local/Ascend -type d -name hcc -print >&2 || true; \
        exit 1; \
    fi && \
    echo "HCC_BIN=${HCC_BIN}" && \
    REAL_GPP="$(readlink -f "${HCC_BIN}/aarch64-target-linux-gnu-g++")" && \
    sudo mv "${REAL_GPP}" "${HCC_BIN}/aarch64-target-linux-gnu-g++.real" && \
    sudo rm -f "${HCC_BIN}/aarch64-target-linux-gnu-g++" "${HCC_BIN}/aarch64-target-linux-gnu-c++" && \
    printf '%s\n' \
        '#!/bin/bash' \
        'unset CPLUS_INCLUDE_PATH' \
        "exec ${HCC_BIN}/aarch64-target-linux-gnu-g++.real \"\$@\"" \
        | sudo tee "${HCC_BIN}/aarch64-target-linux-gnu-g++" > /dev/null && \
    sudo cp "${HCC_BIN}/aarch64-target-linux-gnu-g++" "${HCC_BIN}/aarch64-target-linux-gnu-c++" && \
    sudo chmod 755 "${HCC_BIN}/aarch64-target-linux-gnu-g++" "${HCC_BIN}/aarch64-target-linux-gnu-c++" && \
    sed -i 's/--install-path=/--force --install-path=/' \
        /vllm-workspace/vllm-ascend/csrc/build_aclnn.sh && \
    export PIP_EXTRA_INDEX_URL="${ASCEND_INDEX_URL}" && \
    export VLLM_BATCH_INVARIANT=1 && \
    CANN_LIB="" && \
    for d in \
        /usr/local/Ascend/cann-9.2.1/lib64 \
        /usr/local/Ascend/cann-9.2.1/devlib \
        /usr/local/Ascend/cann-9.2.1/aarch64-linux/lib64 \
        /usr/local/Ascend/cann-9.2.1/aarch64-linux/devlib; do \
        [ -d "${d}" ] && CANN_LIB="${CANN_LIB:+${CANN_LIB}:}${d}"; \
    done && \
    export LD_LIBRARY_PATH="${CANN_LIB}${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}" && \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    source /usr/local/Ascend/nnal/atb/set_env.sh && \
    GCC_VER="$(gcc -dumpversion | cut -d. -f1)" && \
    ARCH_INCL="$(ls -d /usr/include/c++/${GCC_VER}/aarch64-*linux* 2>/dev/null | head -1 || true)" && \
    export CPLUS_INCLUDE_PATH="/usr/include/c++/${GCC_VER}${ARCH_INCL:+:${ARCH_INCL}}${CPLUS_INCLUDE_PATH:+:${CPLUS_INCLUDE_PATH}}" && \
    python3 -m pip install -v -e /vllm-workspace/vllm-ascend/ \
        --no-build-isolation \
        --extra-index-url ${PYTORCH_INDEX_URL} && \
    python3 -m pip install concurrent-log-handler && \
    pip cache purge

#================ 10. Fixed dependencies still in effect officially: mooncake, mfcli kernel, flash-linear-attention ================
# mfcli comes from the installed memfabric-hybrid. The official RUN calls mfcli kernel install here.
# acc_offload is compiled by BiSheng; on Kylin, it must include the GCC 12 libstdc++ headers, otherwise cstdint cannot be found.
COPY wheels/${FLA_WHL} /tmp/${FLA_WHL}
RUN set -e && \
    uname -m | grep -qx aarch64 && \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh && \
    source /usr/local/Ascend/nnal/atb/set_env.sh && \
    wget -q --tries=3 --timeout=120 \
        "${MOONCAKE_OBS_PREFIX}/${MOONCAKE_WHL}" -P /tmp && \
    python3 -m pip install "/tmp/${MOONCAKE_WHL}" --force-reinstall --no-deps && \
    GCC_VER="$(gcc -dumpversion | cut -d. -f1)" && \
    ARCH_INCL="$(ls -d /usr/include/c++/${GCC_VER}/aarch64-*linux* 2>/dev/null | head -1 || true)" && \
    export CPLUS_INCLUDE_PATH="/usr/include/c++/${GCC_VER}${ARCH_INCL:+:${ARCH_INCL}}${CPLUS_INCLUDE_PATH:+:${CPLUS_INCLUDE_PATH}}" && \
    case "${SOC_VERSION:-}" in \
        Ascend950DT_9582) TORCH_DEVICE_BACKEND_AUTOLOAD=0 mfcli kernel install --soc-version A5 ;; \
        ascend910_9391) TORCH_DEVICE_BACKEND_AUTOLOAD=0 mfcli kernel install --soc-version A3 ;; \
        ascend910b1) TORCH_DEVICE_BACKEND_AUTOLOAD=0 mfcli kernel install --soc-version A2 ;; \
    esac && \
    python3 -m pip install --force-reinstall --no-deps "/tmp/${FLA_WHL}" && \
    sudo rm -f "/tmp/${MOONCAKE_WHL}" "/tmp/${FLA_WHL}" && \
    pip cache purge

#================ 11. vLLM Rust frontend (cargo is installed in /home/${USER}/.cargo) ================
ENV RUSTUP_DIST_SERVER=${RUSTUP_DIST_SERVER} \
    RUSTUP_UPDATE_ROOT=${RUSTUP_UPDATE_ROOT}
RUN set -e && \
    TOOLCHAIN=$(sed -n 's/^channel *= *"\([^"]*\)".*/\1/p' /vllm-workspace/vllm/rust-toolchain.toml) && \
    curl -fsSL "${RUSTUP_UPDATE_ROOT}/rustup-init.sh" -o /tmp/rustup-init.sh && \
    sed -i "s/--proto '=https'//g; s/--https-only//g" /tmp/rustup-init.sh && \
    sh /tmp/rustup-init.sh -y --default-toolchain "${TOOLCHAIN:-1.95}" && \
    rm -f /tmp/rustup-init.sh
ENV PATH="/home/${USER}/.cargo/bin:${PATH}"
RUN set -e && \
    mkdir -p /home/${USER}/.cargo && \
    printf '[net]\ngit-fetch-with-cli = true\n' > /home/${USER}/.cargo/config.toml && \
    printf '[source.crates-io]\nreplace-with = "mirror"\n\n[source.mirror]\nregistry = "sparse+%s"\n' "${CRATES_IO_INDEX}" >> /home/${USER}/.cargo/config.toml
# The nofile soft limit of the build container is often 1024; cargo compiling in parallel by core count reports "Too many open files".
RUN set -e && \
    cd /vllm-workspace/vllm && \
    ulimit -n "$(ulimit -Hn)" && \
    export PROTOC_INCLUDE=/usr/include && \
    export CARGO_BUILD_JOBS=8 && \
    python3 -m pip install setuptools-rust && \
    ./build_rust.sh && \
    pip cache purge

#================ 12. aiuser runtime environment ================
# The non-interactive check was already removed from .bashrc when creating the user; these source lines run when sourcing ~/.bashrc.
RUN { \
      echo 'export PATH=/usr/local/bin:/home/${USER}/.cargo/bin:$PATH'; \
      echo 'export LD_LIBRARY_PATH=/usr/local/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}'; \
      echo 'source /usr/local/Ascend/cann-9.2.1/set_env.sh'; \
      echo 'source /usr/local/Ascend/nnal/atb/set_env.sh'; \
      echo 'export LD_PRELOAD=/usr/lib64/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}'; \
      echo 'export LD_LIBRARY_PATH=/usr/local/lib:/usr/local/Ascend/driver/lib64/driver:${LD_LIBRARY_PATH}:/usr/local/lib'; \
      echo "alias ll='ls -alF'"; \
    } >> /home/${USER}/.bashrc

#================ 13. Security remediation (run as aiuser; sudo is only for rpm/root directories) ================
# Compared with the 9.2.0 Kylin aiuser image: ray is no longer upgraded; it is uninstalled instead.
# The aiohttp directory bundled with ray disappears after uninstallation; no more patching of ray/_private.
# aiohttp / starlette / fastapi are still raised to the original remediation versions.
RUN set -ex; \
    set +u; \
    source /usr/local/Ascend/cann-9.2.1/set_env.sh; \
    source /usr/local/Ascend/nnal/atb/set_env.sh; \
    pip uninstall -y ray || true; \
    pip install --no-cache-dir --upgrade "aiohttp>=3.13.2"; \
    pip install --no-cache-dir "starlette>=1.0.1,<2.0" "fastapi[standard]>=0.133.0,<0.137.0"; \
    rm -rf /vllm-workspace/vllm/rust /home/${USER}/.cargo/registry /home/${USER}/.cargo/git; \
    sudo rm -rf /root/.cargo/registry /root/.cargo/git; \
    rm -f /vllm-workspace/vllm-ascend/csrc/third_party/ascend_protobuf/Cargo.lock; \
    sudo rpm -e --nodeps python3-libcomps libcomps || true; \
    pip uninstall -y anthropic || true; \
    python -c "import importlib.util,sys; spec=importlib.util.find_spec('ray'); assert spec is None, spec; print('ray uninstalled')"; \
    python -c "import aiohttp, starlette; print('aiohttp', aiohttp.__version__, 'starlette', starlette.__version__)"; \
    python -c "import vllm._rust_tool_parser, vllm, vllm_ascend; print('vllm ok', vllm.__version__)"; \
    test -z "$(sudo find / -name Cargo.lock -not -path '/proc/*' 2>/dev/null)"; \
    ! rpm -q python3-libcomps libcomps; \
    pip check | grep -iE "ray|aiohttp|starlette|fastapi|anthropic" || true; \
    sudo rm -rf /root/.cache/pip; \
    rm -rf /home/${USER}/.cache/pip; \
    sudo rm -rf /tmp/*

#================ 14. MindIE-Motor (latest version, GitCode) ================
# MOTOR_REF=master by default; in production, pin the commit with MOTOR_COMMIT.
# This stage is placed after the security remediation to avoid Motor's dependencies overwriting the remediated fastapi/aiohttp versions;
# if ccae_reporter/moxing is needed, append it at the end of this stage.
RUN set -e && \
    if [ -n "${MOTOR_COMMIT}" ]; then \
        git init /home/${USER}/MindIE-Motor && \
        git -C /home/${USER}/MindIE-Motor fetch --depth 1 "${MOTOR_REPO}" "${MOTOR_COMMIT}" && \
        git -C /home/${USER}/MindIE-Motor checkout FETCH_HEAD; \
    else \
        git clone --depth 1 --branch "${MOTOR_REF}" "${MOTOR_REPO}" /home/${USER}/MindIE-Motor; \
    fi && \
    git -C /home/${USER}/MindIE-Motor rev-parse HEAD && \
    cd /home/${USER}/MindIE-Motor && \
    sed -i '/^transformers/d' requirements.txt && \
    sed -i "s#-i https://pypi.tuna.tsinghua.edu.cn/simple#-i ${PIP_INDEX_URL}#" build.sh && \
    python3 -m pip install -r requirements.txt && \
    bash build.sh && \
    python3 -m pip install --force-reinstall ./dist/motor-*.whl && \
    mkdir -p /tmp/motor && \
    cp -a ./examples /tmp/motor/ && \
    python3 -m pip cache purge

# Basic verification: Motor can be imported, and kv-conductor is packaged into the wheel.
RUN set -e && \
    python3 -c "import motor, os; print('motor', motor.__version__); p=os.path.join(os.path.dirname(motor.__file__), 'kv_conductor', 'bin', 'kv-conductor'); print('kv-conductor', p, os.path.isfile(p)); assert os.path.isfile(p), 'kv-conductor missing from motor wheel'" && \
    python3 -m motor.kv_conductor --help >/dev/null && \
    (python3 -m pip check || true)

# Optional: CCAE observability component (uncomment when needed)
# RUN set -eux; \
#     cd /home/${USER}/MindIE-Motor/examples/features/observability; \
#     python3 -m pip install -r requirements.txt; \
#     bash build.sh; \
#     python3 -m pip install --force-reinstall dist/ccae_reporter-*.whl

# Clean up build residue: the .git of the Motor source and the dist build artifacts do not go into the final image;
# /tmp/wheels was already cleaned in the security remediation layer; keep /tmp/motor/examples (the examples check in Section 5.3 depends on it).
RUN set -e && \
    rm -rf /home/${USER}/MindIE-Motor/.git /home/${USER}/MindIE-Motor/dist /home/${USER}/.cache/pip && \
    du -sh /home/${USER}/MindIE-Motor /tmp/motor

USER ${USER}
ENV HOME=/home/${USER}
WORKDIR /workspace
CMD ["/bin/bash"]
```
