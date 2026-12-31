# Motor 镜像（两阶段流水线的「镜像制作」阶段，ubuntu）
# wheel 包由 stage_0「编译构建」产出，build-and-push.sh 通过 EXTRA_CONTEXT_URLS 把它
# 下载到构建上下文的 MindIE-Motor_all.tar.gz，这里直接 COPY 进来安装，不再重新编译 Motor。
#
# 注意：不要先解包到 /tmp 再跑 apt —— tar 解压归档里的 "." 条目会改掉 /tmp 的权限，
# apt-key 随后无法在 /tmp 建临时文件（Couldn't create temporary file /tmp/apt.conf.XXX）。
# 因此 apt 放在解包之前，解包改到 /opt，并把 TMPDIR 指到 /var/tmp。
FROM quay.nju.edu.cn/ascend/vllm-ascend:v0.30.0.post2-a3

ARG MOTOR_VERSION=3.2.0
ARG SCRIPT_FILE="/usr/local/bin/docker-entrypoint.sh"

# 1) 系统依赖（此时 /tmp 还没被解包影响）
RUN export TMPDIR=/var/tmp && \
    sed -i 's|http://archive.ubuntu.com/ubuntu|https://repo.huaweicloud.com/ubuntu|g; s|http://security.ubuntu.com/ubuntu|https://repo.huaweicloud.com/ubuntu|g; s|http://ports.ubuntu.com/ubuntu-ports|https://repo.huaweicloud.com/ubuntu-ports|g' /etc/apt/sources.list && \
    apt-get -o Acquire::Retries=3 update && \
    apt-get -o Acquire::Retries=3 install -y --fix-missing pciutils git libzmq3-dev pkg-config && \
    rm -rf /var/lib/apt/lists/*

# 2) 拉取源码并编译安装 motor 与 ccae_reporter，最后只把 examples 放回 /tmp/motor
RUN set -eux; \
    git clone --branch v3.2.0 https://gitcode.com/Ascend/MindIE-Motor.git /opt/MindIE-Motor; \
    cd /opt/MindIE-Motor; \
    git checkout a39a7c6abd8f01548ec925fea33d69c5307451d1; \
    rm -rf .git; \
    export GNUTLS_CPUID_OVERRIDE=0x1; \
    pip install -r requirements.txt -i https://repo.huaweicloud.com/repository/pypi/simple; \
    bash build.sh; \
    pip install --force-reinstall dist/motor*.whl; \
    rm -rf build/ motor.egg-info/ dist/; \
    cd examples/features/observability; \
    pip install -r requirements.txt -i https://repo.huaweicloud.com/repository/pypi/simple; \
    bash build.sh; \
    pip install --force-reinstall dist/ccae_reporter-*.whl; \
    rm -rf build/ dist/ ccae_reporter.egg-info/; \
    mkdir -p /tmp/motor; \
    mv /opt/MindIE-Motor/examples /tmp/motor/; \
    ls -l /tmp/motor/examples; \
    rm -rf /tmp/motor/examples/features/fault_tolerance/ras_monitor; \
    ls -l /tmp/motor/examples/features/fault_tolerance

# 3) msprobe：按 MSPROBE_VERSION 指定的 commit 从源码编译安装（对齐官方 prepare_msprobe）
#    官方是宿主机 clone+checkout 后打 msprobe.tar.gz 给镜像；这里直接在镜像内 clone/checkout/编译。
ARG MSPROBE_VERSION=cba47dbbbcfc611aecd67943321100c67485b170
RUN set -eux; \
    # 优先使用 stage_0 打进产物的 msprobe 源码包（自带 .git，仍是官方 commit）；
    # 仅当老产物里没有 msprobe.tar.gz 时，才回退到 gitcode clone（带重试）。
    if [ ! -d /tmp/msprobe ]; then \
        ok=0; \
        for i in 1 2 3 4 5; do \
            rm -rf /tmp/msprobe; \
            if git clone -q https://gitcode.com/Ascend/msprobe.git /tmp/msprobe; then ok=1; break; fi; \
            echo "msprobe clone 失败（第 $i 次），10 秒后重试"; \
            sleep 10; \
        done; \
        [ "$ok" = "1" ] || { echo "ERROR: 产物缺少 msprobe.tar.gz 且 gitcode clone 失败"; exit 1; }; \
        cd /tmp/msprobe; \
        git -c advice.detachedHead=false checkout -q "${MSPROBE_VERSION}"; \
    fi; \
    cd /tmp/msprobe; \
    echo "msprobe_commitid:$(git rev-parse HEAD 2>/dev/null || echo unknown)"; \
    pip install --no-cache-dir setuptools wheel \
        -i https://repo.huaweicloud.com/repository/pypi/simple; \
    python3 setup.py bdist_wheel; \
    pip install --no-cache-dir --no-deps dist/mindstudio_probe*.whl; \
    cd /; \
    rm -rf /tmp/msprobe*; \
    pip cache purge; \
    find /tmp -mindepth 1 -maxdepth 1 ! -name "motor" -exec rm -rf {} + ; \
    ls -l /tmp

#************rustup & cargo tools************
ENV RUSTUP_DIST_SERVER=https://rsproxy.cn \
    RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup
RUN if command -v rustc &> /dev/null; then \
        echo "Rust is already installed, skipping installation."; \
    else \
        curl --proto 'https' --tlsv1.2 -sSf https://rsproxy.cn/rustup-init.sh | sh -s -- -y; \
        echo "Successfully installed Rust."; \
    fi && \
    . "$HOME/.cargo/env" && \
    rustup --version && \
    rustc --version && \
    cargo --version && \
    command -v rustup rustc cargo

#**********镜像信息说明**********
WORKDIR /workspace
RUN printf '%s\n' \
    "Version: ${MOTOR_VERSION}" \
    "Container image Copyright (c) 2026, Huawei Technologies Co., Ltd. All rights reserved." \
    "This container image and its contents are governed by the Huawei Container License Agreement (\"License\"). By pulling and using the container, you accept the terms and conditions of this License." \
    "A copy of this License is made available in this container at: https://www.hiascend.com/en/legal/ascendhub-download" \
    "Note: You agree and undertake that when using Huawei or third-party software in this image, you will comply with the license agreement of the corresponding Huawei or third-party software." \
    > /workspace/agreement.txt

RUN SCRIPT="${SCRIPT_FILE}" && \
    echo '#!/bin/bash' > ${SCRIPT} && \
    echo 'set -e' >> ${SCRIPT} && \
    echo '' >> ${SCRIPT} && \
    echo 'load_env_script() {' >> ${SCRIPT} && \
    echo '    local script="$1"' >> ${SCRIPT} && \
    echo '    if [ -f "$script" ]; then' >> ${SCRIPT} && \
    echo '        . "$script"' >> ${SCRIPT} && \
    echo '    fi' >> ${SCRIPT} && \
    echo '}' >> ${SCRIPT} && \
    echo '' >> ${SCRIPT} && \
    echo 'cat /workspace/agreement.txt' >> ${SCRIPT} && \
    echo 'load_env_script /usr/local/Ascend/ascend-toolkit/set_env.sh' >> ${SCRIPT} && \
    echo 'shopt -s nullglob' >> ${SCRIPT} && \
    echo 'for set_env in /usr/local/Ascend/cann-*/share/info/ascendnpu-ir/bin/set_env.sh; do' >> ${SCRIPT} && \
    echo '    load_env_script "$set_env"' >> ${SCRIPT} && \
    echo '    break' >> ${SCRIPT} && \
    echo 'done' >> ${SCRIPT} && \
    echo 'load_env_script /usr/local/Ascend/nnal/atb/set_env.sh' >> ${SCRIPT} && \
    echo 'exec "$@"' >> ${SCRIPT} && \
    chmod +x ${SCRIPT}

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["/bin/bash"]
