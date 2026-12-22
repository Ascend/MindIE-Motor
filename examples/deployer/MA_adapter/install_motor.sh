#!/usr/bin/env bash
# ==============================================================================
# MindIE Motor 公共安装脚本
# ==============================================================================
# 适用场景：
#   客户镜像本身不含 motor，通过 OBS 中的 motor whl 离线安装。
#   本脚本只负责“安装 + 自检”，不启动 coordinator/controller/prefill/decode
#   等任何服务，可被各 role 脚本复用。
#
# 用法一：被 role 脚本 source (推荐)
#   source /path/to/install_motor.sh
#   install_motor || exit 1
#
# 用法二：直接执行
#   MOTOR_PKG_DIR=/mnt/obs/scripts/motor bash install_motor.sh
#
# 可覆盖变量：
#   MOTOR_PKG_DIR           wheel/requirements/examples 所在目录
#                           默认 /mnt/obs/scripts/motor
#   MOTOR_EXAMPLES_DIR      examples 目录
#                           默认 $MOTOR_PKG_DIR/MindIE-Motor-examples
#   MOTOR_EXAMPLES_ROOT     examples 安装目标
#                           默认 /tmp/motor/examples (与 common.sh 的
#                           MOTOR_PATCH_ROOT 保持一致，一般不要改)
#   MOTOR_CONF_ROOT         Motor conf 根目录
#                           默认 /usr/local/Ascend/Motor/conf
#   MOTOR_WHEEL             指定 wheel；不指定则自动选择版本最高的
#   MOTOR_REQUIREMENTS      指定 requirements.txt
#   MOTOR_PACKAGES_OFFLINE  指定离线 Python 包目录
#
# 跳过/检查开关（值为 1 时生效）：
#   MOTOR_INSTALL_SKIP_PIP       跳过 requirements 安装
#   MOTOR_INSTALL_SKIP_DEB       跳过 pciutils/libzma deb 安装
#   MOTOR_INSTALL_SKIP_WHEEL     跳过 motor wheel 安装
#   MOTOR_INSTALL_SKIP_EXAMPLES  跳过 examples 拷贝
#   MOTOR_INSTALL_SKIP_CONF      跳过 conf/证书目录创建
#   MOTOR_INSTALL_CHECK_ONLY     只检查输入和已安装结果，不执行安装
#   MOTOR_INSTALL_CONTINUE_ON_ERROR
#                               某一步失败后继续执行剩余步骤；默认 1 (开启)。
#                               设为 0 可恢复“任何一步失败立即退出”。
#                               最终仍校验 import motor / docker_deploy.py /
#                               probe.py，校验不通过仍返回 1。
#                               适合“某步报错但实际可用”的场景
# ==============================================================================

MOTOR_PKG_DIR="${MOTOR_PKG_DIR:-/mnt/obs/scripts/motor}"
MOTOR_EXAMPLES_DIR="${MOTOR_EXAMPLES_DIR:-$MOTOR_PKG_DIR/MindIE-Motor-examples}"
MOTOR_EXAMPLES_ROOT="${MOTOR_EXAMPLES_ROOT:-/tmp/motor/examples}"
MOTOR_CONF_ROOT="${MOTOR_CONF_ROOT:-/usr/local/Ascend/Motor/conf}"
MOTOR_REQUIREMENTS="${MOTOR_REQUIREMENTS:-$MOTOR_PKG_DIR/MindIE-Motor/requirements.txt}"
MOTOR_PACKAGES_OFFLINE="${MOTOR_PACKAGES_OFFLINE:-$MOTOR_PKG_DIR/packages-offline}"

motor_log() {
    printf '[motor-install] %s\n' "$*"
}

motor_err() {
    printf '[motor-install][ERROR] %s\n' "$*" >&2
}

motor_die() {
    motor_err "$*"
    return 1
}

motor_truthy() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|on|ON) return 0 ;;
        *) return 1 ;;
    esac
}

motor_resolve_wheel() {
    if [ -n "${MOTOR_WHEEL:-}" ]; then
        [ -f "$MOTOR_WHEEL" ] || {
            motor_die "MOTOR_WHEEL not found: $MOTOR_WHEEL"
            return 1
        }
        return 0
    fi

    local wheels=()
    local f
    for f in "$MOTOR_PKG_DIR"/motor-*-linux_aarch64.whl; do
        [ -e "$f" ] || continue
        wheels+=("$f")
    done

    if [ ${#wheels[@]} -eq 0 ]; then
        motor_die "motor whl not found under $MOTOR_PKG_DIR"
        return 1
    fi

    MOTOR_WHEEL=$(printf '%s\n' "${wheels[@]}" | sort -V | tail -n1)
    if [ -z "$MOTOR_WHEEL" ]; then
        motor_die "failed to select motor whl under $MOTOR_PKG_DIR"
        return 1
    fi
}

motor_check_examples() {
    if [ ! -f "$MOTOR_EXAMPLES_DIR/deployer/docker_deploy.py" ]; then
        # 兼容旧 OBS 布局；当前发布包优先使用 MindIE-Motor-examples。
        local alt_examples="$MOTOR_PKG_DIR/MindIE-Motor/examples"
        if [ -f "$alt_examples/deployer/docker_deploy.py" ]; then
            MOTOR_EXAMPLES_DIR="$alt_examples"
        fi
    fi

    [ -f "$MOTOR_EXAMPLES_DIR/deployer/docker_deploy.py" ] || {
        motor_die "docker_deploy.py not found under $MOTOR_EXAMPLES_DIR"
        return 1
    }
    [ -f "$MOTOR_EXAMPLES_DIR/deployer/probe/probe.py" ] || {
        motor_die "probe.py not found under $MOTOR_EXAMPLES_DIR"
        return 1
    }
}

motor_install_examples() {
    motor_check_examples || return 1

    if motor_truthy "${MOTOR_INSTALL_SKIP_EXAMPLES:-0}"; then
        [ -f "$MOTOR_EXAMPLES_ROOT/deployer/docker_deploy.py" ] || {
            motor_die "MOTOR_INSTALL_SKIP_EXAMPLES=1 but $MOTOR_EXAMPLES_ROOT/deployer/docker_deploy.py is missing"
            return 1
        }
        return 0
    fi

    motor_log "Installing examples to $MOTOR_EXAMPLES_ROOT"
    case "$MOTOR_EXAMPLES_ROOT" in
        "/"|"")
            motor_die "refusing unsafe MOTOR_EXAMPLES_ROOT: $MOTOR_EXAMPLES_ROOT"
            return 1
            ;;
    esac
    rm -rf "$MOTOR_EXAMPLES_ROOT" || {
        motor_die "failed to remove $MOTOR_EXAMPLES_ROOT"
        return 1
    }
    mkdir -p "$MOTOR_EXAMPLES_ROOT" || {
        motor_die "failed to create $MOTOR_EXAMPLES_ROOT"
        return 1
    }
    cp -r "${MOTOR_EXAMPLES_DIR%/}/." "$MOTOR_EXAMPLES_ROOT/" || {
        motor_die "failed to copy examples from $MOTOR_EXAMPLES_DIR"
        return 1
    }
    find "$MOTOR_EXAMPLES_ROOT" -type f -name '*.sh' -exec chmod +x {} + || {
        motor_die "failed to chmod examples under $MOTOR_EXAMPLES_ROOT"
        return 1
    }
}

motor_install_debs() {
    if motor_truthy "${MOTOR_INSTALL_SKIP_DEB:-0}"; then
        motor_log "MOTOR_INSTALL_SKIP_DEB=1, skipping deb installation"
        return 0
    fi

    local deb_files=()
    local f
    for f in \
        "$MOTOR_PKG_DIR"/pciutils-offline/*.deb \
        "$MOTOR_PKG_DIR"/libzma-offline/*.deb; do
        [ -e "$f" ] || continue
        deb_files+=("$f")
    done

    if [ ${#deb_files[@]} -eq 0 ]; then
        motor_log "No offline deb packages found; skipping dpkg"
        return 0
    fi

    motor_log "Installing ${#deb_files[@]} offline deb package(s)"
    dpkg -i "${deb_files[@]}" || {
        motor_die "dpkg -i failed"
        return 1
    }
}

motor_install_python_deps() {
    if motor_truthy "${MOTOR_INSTALL_SKIP_PIP:-0}"; then
        motor_log "MOTOR_INSTALL_SKIP_PIP=1, skipping requirements"
        return 0
    fi

    [ -d "$MOTOR_PACKAGES_OFFLINE" ] || {
        motor_die "offline Python packages not found: $MOTOR_PACKAGES_OFFLINE"
        return 1
    }
    [ -f "$MOTOR_REQUIREMENTS" ] || {
        motor_die "requirements.txt not found: $MOTOR_REQUIREMENTS"
        return 1
    }

    motor_log "Installing Python requirements from $MOTOR_PACKAGES_OFFLINE"
    python3 -m pip install \
        --disable-pip-version-check \
        --no-index \
        --find-links="$MOTOR_PACKAGES_OFFLINE" \
        -r "$MOTOR_REQUIREMENTS" || {
        motor_die "failed to install Python requirements"
        return 1
    }
}

motor_install_wheel() {
    if motor_truthy "${MOTOR_INSTALL_SKIP_WHEEL:-0}"; then
        motor_log "MOTOR_INSTALL_SKIP_WHEEL=1, skipping motor wheel"
        return 0
    fi

    motor_log "Installing motor wheel: $MOTOR_WHEEL"
    python3 -m pip install --disable-pip-version-check --force-reinstall --no-deps "$MOTOR_WHEEL" || {
        motor_die "failed to install motor wheel: $MOTOR_WHEEL"
        return 1
    }
}

motor_prepare_conf() {
    if motor_truthy "${MOTOR_INSTALL_SKIP_CONF:-0}"; then
        motor_log "MOTOR_INSTALL_SKIP_CONF=1, skipping conf directory creation"
        return 0
    fi

    mkdir -p "$MOTOR_CONF_ROOT" || {
        motor_die "failed to create MOTOR_CONF_ROOT: $MOTOR_CONF_ROOT"
        return 1
    }

    export BASE_CERT_PATH="${BASE_CERT_PATH:-$MOTOR_CONF_ROOT/security}"
    mkdir -p "$BASE_CERT_PATH" || {
        motor_die "failed to create BASE_CERT_PATH: $BASE_CERT_PATH"
        return 1
    }
}

# 执行一个安装步骤；严格模式失败即返回 1，继续模式只记录并继续。
motor_run_install_step() {
    local name="$1"
    shift
    if "$@"; then
        return 0
    fi

    motor_err "$name failed"
    if motor_truthy "${MOTOR_INSTALL_CONTINUE_ON_ERROR:-1}"; then
        MOTOR_INSTALL_HAD_ERROR=1
        motor_err "continuing because MOTOR_INSTALL_CONTINUE_ON_ERROR=1 (default)"
        return 0
    fi

    motor_err "strict mode: MOTOR_INSTALL_CONTINUE_ON_ERROR=0, stopping at this step"
    return 1
}

install_motor() {
    MOTOR_INSTALL_HAD_ERROR=0

    [ -d "$MOTOR_PKG_DIR" ] || {
        motor_die "MOTOR_PKG_DIR not found: $MOTOR_PKG_DIR"
        return 1
    }

    motor_resolve_wheel || return 1
    motor_check_examples || return 1

    if motor_truthy "${MOTOR_INSTALL_CHECK_ONLY:-0}"; then
        motor_log "CHECK_ONLY: wheel=$MOTOR_WHEEL"
        motor_log "CHECK_ONLY: examples=$MOTOR_EXAMPLES_DIR"
        if python3 -c "import motor" 2>/dev/null; then
            motor_log "CHECK_ONLY: import motor OK"
        else
            motor_log "CHECK_ONLY: import motor MISSING (expected if not installed yet)"
        fi
        return 0
    fi

    motor_run_install_step "Python requirements install" motor_install_python_deps || return 1
    motor_run_install_step "offline deb install" motor_install_debs || return 1
    motor_run_install_step "motor wheel install" motor_install_wheel || return 1
    motor_run_install_step "examples install" motor_install_examples || return 1
    motor_run_install_step "conf prepare" motor_prepare_conf || return 1

    python3 -c "import motor" || {
        motor_die "python3 -c 'import motor' failed after installation"
        return 1
    }

    [ -f "$MOTOR_EXAMPLES_ROOT/deployer/docker_deploy.py" ] || {
        motor_die "self-check failed: $MOTOR_EXAMPLES_ROOT/deployer/docker_deploy.py missing"
        return 1
    }

    [ -f "$MOTOR_EXAMPLES_ROOT/deployer/probe/probe.py" ] || {
        motor_die "self-check failed: $MOTOR_EXAMPLES_ROOT/deployer/probe/probe.py missing"
        return 1
    }

    if [ "$MOTOR_INSTALL_HAD_ERROR" -eq 1 ]; then
        motor_log "WARN: one or more install steps failed, but final self-check passed; continuing"
    fi

    export MOTOR_INSTALLED=1
    motor_log "Motor install OK: $(python3 -c "import motor; print(getattr(motor, '__version__', 'unknown'))")"
    motor_log " wheel=$MOTOR_WHEEL"
    motor_log " examples=$MOTOR_EXAMPLES_ROOT"
    return 0
}

# 直接执行时运行安装；被 source 时只定义函数，由调用方执行 install_motor。
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    set -euo pipefail
    install_motor
fi
