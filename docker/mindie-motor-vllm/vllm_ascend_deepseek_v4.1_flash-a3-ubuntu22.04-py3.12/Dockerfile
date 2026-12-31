# syntax=docker/dockerfile:1.4
#
# Self-contained Dockerfile for mindie-motor:vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12
#
# Base image: quay.nju.edu.cn/ascend/vllm-ascend:deepseek-v4.1-flash-a3
# Target platform: linux/arm64, linux/amd64
# Source repo: https://gitcode.com/Ascend/MindIE-Motor.git
# Source branch: master
# Source commit: 65125d851660163bd5591ebfc8b1ee92b234fb29
#
# Build (no local source required):
#   docker build --network=host \
#       --platform=linux/arm64 \
#       -t mindie-motor:vllm_ascend_deepseek_v4.1_flash-a3-ubuntu22.04-py3.12 \
#       -f Dockerfile \
#       .

FROM quay.nju.edu.cn/ascend/vllm-ascend:deepseek-v4.1-flash-a3

ARG IMAGE_VERSION=3.2.0+deepseek.v4.1.flash
ARG PIP_INDEX_URL=https://repo.huaweicloud.com/repository/pypi/simple
ARG PIP_TRUSTED_HOST=repo.huaweicloud.com

ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST} \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

# Huawei Cloud apt mirror; arm64 packages live in ubuntu-ports. jammy matches the
# ubuntu22.04 base image of this tag.
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    if [ "${arch}" = "arm64" ]; then \
        repo="https://repo.huaweicloud.com/ubuntu-ports"; \
    else \
        repo="https://repo.huaweicloud.com/ubuntu"; \
    fi; \
    rm -f /etc/apt/sources.list.d/*; \
    printf '%s\n' \
        "deb ${repo} jammy main restricted universe multiverse" \
        "deb ${repo} jammy-updates main restricted universe multiverse" \
        "deb ${repo} jammy-backports main restricted universe multiverse" \
        "deb ${repo} jammy-security main restricted universe multiverse" \
        > /etc/apt/sources.list

# pciutils: NPU discovery. git: fetch the pinned source. gcc/curl: build
# workload-shm. libzmq + pkg-config: build kv-conductor.
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        pciutils git build-essential g++ ca-certificates curl libzmq3-dev pkg-config; \
    rm -rf /var/lib/apt/lists/*

# Rust is installed by build.sh inside the build layer and removed in that same
# layer, so the toolchain bytes never reach the final image. Keep these ENV vars
# so build.sh's own rustup install uses the same mirror.
ENV RUSTUP_DIST_SERVER=https://rsproxy.cn \
    RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup \
    PATH=/root/.cargo/bin:${PATH}

RUN set -eux; \
    git clone --branch master https://gitcode.com/Ascend/MindIE-Motor.git /opt/MindIE-Motor; \
    cd /opt/MindIE-Motor; \
    git checkout 65125d851660163bd5591ebfc8b1ee92b234fb29; \
    rm -rf .git

WORKDIR /opt/MindIE-Motor

RUN set -eux; \
    pip install --no-cache-dir -r requirements.txt; \
    bash build.sh; \
    pip install --no-cache-dir --force-reinstall dist/motor*.whl; \
    # -P: do not prepend WORKDIR to sys.path, so this asserts the site-packages
    # install rather than motor/ from the cloned source tree.
    python -P -c "from pathlib import Path; import motor.coordinator.workload_shm_rs as p; lib=Path(p.__file__).resolve().parent/'lib'/'libmindie_workload_shm.so'; assert lib.is_file() and lib.stat().st_size>0, lib"; \
    python -P -c "from pathlib import Path; import motor; bin=Path(motor.__file__).resolve().parent/'kv_conductor'/'bin'/'kv-conductor'; assert bin.is_file() and bin.stat().st_size>0, bin"; \
    rm -rf build/ motor.egg-info/ dist/ \
        /root/.cargo /root/.rustup "${HOME}/.cargo" "${HOME}/.rustup" \
        motor/coordinator/workload_shm_rs/target motor/kv_conductor/target

RUN set -eux; \
    cd examples/features/observability; \
    pip install --no-cache-dir -r requirements.txt; \
    bash build.sh; \
    pip install --no-cache-dir --force-reinstall dist/ccae_reporter-*.whl; \
    rm -rf build/ dist/ ccae_reporter.egg-info/

# msprobe (MindStudio precision debugging toolkit) from PyPI. Pinned so rebuilds
# stay reproducible; bump deliberately when a newer release is needed.
RUN set -eux; \
    pip install --no-cache-dir mindstudio-probe==26.1.0.post1; \
    python -P -c "from importlib.metadata import version; print(version('mindstudio-probe'))"; \
    command -v msprobe

RUN set -eux; \
    mkdir -p /tmp/motor; \
    mv /opt/MindIE-Motor/examples /tmp/motor/; \
    ls -l /tmp/motor/examples; \
    rm -rf /tmp/motor/examples/features/fault_tolerance/ras_monitor; \
    ls -l /tmp/motor/examples/features/fault_tolerance; \
    find /tmp -mindepth 1 -maxdepth 1 ! -name "motor" -exec rm -rf {} +

WORKDIR /workspace

RUN printf '%s\n' \
    "Version: ${IMAGE_VERSION}" \
    "Container image Copyright (c) 2026, Huawei Technologies Co., Ltd. All rights reserved." \
    "This container image and its contents are governed by the Huawei Container License Agreement (\"License\"). By pulling and using the container, you accept the terms and conditions of this License." \
    "A copy of this License is made available in this container at: https://www.hiascend.com/en/legal/ascendhub-download" \
    "Note: You agree and undertake that when using Huawei or third-party software in this image, you will comply with the license agreement of the corresponding Huawei or third-party software." \
    > /workspace/agreement.txt

RUN <<'EOF' install -m 755 /dev/stdin /usr/local/bin/docker-entrypoint.sh
#!/bin/bash
set -e

# Ascend env scripts exist only inside the runtime image; use source=/dev/null
# so ShellCheck does not require those paths at lint time.
load_env_script() {
    local script="$1"
    if [ -f "$script" ]; then
        # shellcheck source=/dev/null
        . "$script"
    fi
}

cat /workspace/agreement.txt

load_env_script /usr/local/Ascend/ascend-toolkit/set_env.sh

shopt -s nullglob
for set_env in /usr/local/Ascend/cann-*/share/info/ascendnpu-ir/bin/set_env.sh; do
    load_env_script "$set_env"
    break
done

load_env_script /usr/local/Ascend/nnal/atb/set_env.sh

exec "$@"
EOF

# Create an unprivileged runtime identity after image setup and build steps.
RUN set -eux; useradd --system --create-home --shell /bin/bash motor; chown motor:motor /workspace

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["/bin/bash"]

USER motor
