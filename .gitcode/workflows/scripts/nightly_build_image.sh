#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

# 构建单个 cell 的 Motor 镜像（Nightly 流水线 stage_1 使用）。
#
# 用法：由 .gitcode/workflows/.test_nightly-mindie-motor-buildkit.yml 的 job 调用：
#   cd "${ATOMGIT_WORKSPACE}" && bash .gitcode/workflows/scripts/build_image.sh
#
# 必需环境变量（job env 提供）：
#   MOTOR_BRANCH               OBS 路径分层 / Dockerfile 分支（缺省用触发分支）
#   MOTOR_VERSION              镜像内 Motor 版本
#   BASE_IMAGE_TYPE            tag | nightly
#   VLLM_ASCEND_VERSION        tag 模式下基础镜像版本（如 v0.30.0）
#   VLLM_ASCEND_NIGHTLY_SPEC   nightly 模式：完整 tag 或 branch@YYYYMMDD[-rN]
#   DOCKERFILE_REPO            Dockerfile 所在仓库（owner/repo）
#   DEVICE / OS_NAME / WHEEL_ARCH / TARGET_PLATFORMS   本 cell 的设备/系统/架构
#   HARBOR_REGISTRY / HARBOR_IMAGE / HARBOR_TAG         目标镜像（obs 模式仅用于命名）
#   BUILDKIT_REPO              buildkit dispatcher 的缓存亲和键
#   DOCKER_CONFIG              swr-login 写好的临时凭据目录
#
# 可选环境变量：
#   BUILDKIT_DEV_REF           buildkit-dev 分支/tag（默认 v2.1.1）
#   OUTPUT_MODE                registry | obs | both（默认 registry）
#   OBS_ENDPOINT/OBS_BUCKET     obs/both 模式的 OBS 参数
#   OBS_AK / OBS_SK            OBS 上传凭据（obs/both 模式必填）
#   OBS_COMPRESS               1=tar.gz（默认），0=原始 tar
#   OBS_HTTP_BASE              编译产物 OBS 域名（默认 mindie）
#   DOCKERFILE_PATH            Dockerfile 在仓库内的路径（默认 ci/dockerfile/motor_Dockerfile_vllm_whl.<os>）
#   BUILD_CONTEXT_RAW          构建上下文目录（默认 ci/dockerfile）
set -Eeuo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------- 0. 入参兜底（平台不保证渲染 inputs，缺省值保证可跑）----------
MOTOR_BRANCH="${MOTOR_BRANCH:-${ATOMGIT_REF_NAME:-master}}"
if [[ "${MOTOR_BRANCH}" == *"}" ]]; then
  MOTOR_BRANCH="${MOTOR_BRANCH%?}"
  echo "::warning::Removed trailing '}' from MOTOR_BRANCH before OBS path construction"
fi
MOTOR_VERSION="${MOTOR_VERSION:-3.3.0}"
BASE_IMAGE_TYPE="${BASE_IMAGE_TYPE:-tag}"
VLLM_ASCEND_VERSION="${VLLM_ASCEND_VERSION:-v0.30.0}"
VLLM_ASCEND_NIGHTLY_SPEC="${VLLM_ASCEND_NIGHTLY_SPEC:-}"

# 产物输出模式（buildkit-dev v2.1.1）：registry=只推 SWR；obs=只打 tar 传 OBS；both=两者都做
OUTPUT_MODE="${OUTPUT_MODE:-registry}"
OBS_ENDPOINT="${OBS_ENDPOINT:-obs.cn-north-4.myhuaweicloud.com}"
OBS_BUCKET="${OBS_BUCKET:-mindie}"
OBS_COMPRESS="${OBS_COMPRESS:-1}"

: "${HARBOR_REGISTRY:?HARBOR_REGISTRY 未设置}"
: "${HARBOR_IMAGE:?HARBOR_IMAGE 未设置}"
: "${HARBOR_TAG:?HARBOR_TAG 未设置}"
: "${OS_NAME:?OS_NAME 未设置}"
: "${WHEEL_ARCH:?WHEEL_ARCH 未设置}"

BUILDKIT_DEV_REF="${BUILDKIT_DEV_REF:-v2.3.0}"
OBS_HTTP_BASE="${OBS_HTTP_BASE:-http://mindie.obs.cn-north-4.myhuaweicloud.com}"
# 平台 token 兜底：优先用调用方传的 GITCODE_TOKEN，其次 ATOMGIT_TOKEN（私有仓 clone 用）
: "${GITCODE_TOKEN:=${ATOMGIT_TOKEN:-}}"
export GITCODE_TOKEN

log() { printf '[build_image] %s\n' "$*"; }

# ---------- 0.1 入参校验 ----------
case "${BASE_IMAGE_TYPE}" in
  tag|nightly) ;;
  *)
    log "::error::BASE_IMAGE_TYPE 仅支持 tag | nightly，当前 '${BASE_IMAGE_TYPE}'"
    exit 1
    ;;
esac
if [ "${BASE_IMAGE_TYPE}" = "nightly" ]; then
  if [ -z "${VLLM_ASCEND_NIGHTLY_SPEC}" ]; then
    log "::error::BASE_IMAGE_TYPE=nightly 需要 VLLM_ASCEND_NIGHTLY_SPEC（完整 tag 或 branch@YYYYMMDD[-rN]）"
    exit 1
  fi
elif [ -z "${VLLM_ASCEND_VERSION}" ]; then
  log "::error::BASE_IMAGE_TYPE=tag 需要 VLLM_ASCEND_VERSION（如 v0.30.0）"
  exit 1
fi
if ! printf '%s' "${MOTOR_VERSION}" | grep -Eq '^[0-9A-Za-z][0-9A-Za-z._+-]*$'; then
  log "::error::MOTOR_VERSION 非法: '${MOTOR_VERSION}'（仅允许字母数字和 . _ + -）"
  exit 1
fi

# ---------- 1. 解析基础镜像（tag / nightly）----------
log "解析基础镜像: BASE_IMAGE_TYPE=${BASE_IMAGE_TYPE} DEVICE=${DEVICE:-a2} OS=${OS_NAME}"
BASE_ENV="$(python3 "${HERE}/nightly_resolve_base_image.py")"
eval "${BASE_ENV}"
log "基础镜像: ${HARBOR_REGISTRY}/${BASE_REPO}:${BASE_TAG}"

# ---------- 2. 准备 buildkit-dev 构建脚本（与平台 reusable workflow 同源）----------
rm -rf /tmp/buildkit-dev
log "clone buildkit-dev@${BUILDKIT_DEV_REF}"
clone_ok=0
for i in 1 2 3; do
  if git clone -q --depth 1 --branch "${BUILDKIT_DEV_REF}" \
      https://gitcode.com/pipelineascode/buildkit-dev.git /tmp/buildkit-dev; then
    clone_ok=1
    break
  fi
  log "::warning::clone buildkit-dev 第 ${i} 次失败，15 秒后重试"
  rm -rf /tmp/buildkit-dev
  sleep 15
done
if [ "${clone_ok}" != "1" ]; then
  log "::error::clone buildkit-dev 连续 3 次失败（gitcode 503/网络问题）"
  exit 1
fi

# ---------- 3. 传给 build-and-push.sh 的参数 ----------
# Dockerfile 仓库/路径可配（默认：MindIE-Motor 仓的 ci/dockerfile/）
DOCKERFILE_PATH="${DOCKERFILE_PATH:-ci/dockerfile/motor_Dockerfile_vllm_whl.${OS_NAME}}"
BUILD_CONTEXT_RAW="${BUILD_CONTEXT_RAW:-ci/dockerfile}"
# Dockerfile 固定从 master 取（源码分支随便填，v3.3.0 等分支无需放 ci/dockerfile）
DOCKERFILE_REF="master"
export DOCKERFILE_URL="https://gitcode.com/${DOCKERFILE_REPO}/blob/${DOCKERFILE_REF}/${DOCKERFILE_PATH}"
export BUILD_CONTEXT="${BUILD_CONTEXT_RAW}"
# EXTRA_CONTEXT_URLS 在 3.2 计算（优先本次运行目录，兜底稳定路径）

# ---------- 3.1 OBS 归档路径（按分支分层）----------
build_ts="$(TZ=Asia/Shanghai date +%Y%m%d%H%M)"
run_date="$(TZ=Asia/Shanghai date +%Y%m%d)"
if [ -n "${BUILD_ID:-}" ]; then
  archive_dir="${BUILD_ID}"
elif [ -n "${ATOMGIT_RUN_NUMBER:-}" ]; then
  archive_dir="${run_date}.${ATOMGIT_RUN_NUMBER}"
else
  archive_dir="${build_ts}"
fi
vllm_ver="${VLLM_ASCEND_VERSION#v}"
export OBS_PATH="artifact/gitcode/test-motor/${MOTOR_BRANCH}/images/${archive_dir}"
export OBS_ARTIFACT_NAME="test_mindie-motor-dev-nightly-${build_ts}-motor${MOTOR_VERSION}-vllm_ascend${vllm_ver}-${DEVICE:-a2}-${OS_NAME}-py3.12"
export OUTPUT_MODE OBS_ENDPOINT OBS_BUCKET OBS_COMPRESS OBS_PATH OBS_ARTIFACT_NAME

# ---------- 3.2 编译产物来源：本次运行目录优先，稳定路径兜底 ----------
PKG_NAME="test_MindIE-Motor_all_${WHEEL_ARCH}.tar.gz"
STABLE_URL="${OBS_HTTP_BASE}/artifact/gitcode/test-motor/${MOTOR_BRANCH}/daily/${PKG_NAME}"

# OBS 公开读：HEAD 探测，失败再用 Range 取 1 字节
probe_url() {
  curl -fsI --max-time 15 "$1" >/dev/null 2>&1 && return 0
  curl -fs -r 0-0 --max-time 15 -o /dev/null "$1" >/dev/null 2>&1
}

if [ -n "${ATOMGIT_RUN_NUMBER:-}" ]; then
  DATED_URL="${OBS_HTTP_BASE}/artifact/gitcode/test-motor/${MOTOR_BRANCH}/daily/${run_date}.${ATOMGIT_RUN_NUMBER}/${PKG_NAME}"
  if probe_url "${DATED_URL}"; then
    export EXTRA_CONTEXT_URLS="${DATED_URL}:MindIE-Motor_all.tar.gz"
    log "使用本次运行编译产物: ${DATED_URL}"
  else
    export EXTRA_CONTEXT_URLS="${STABLE_URL}:MindIE-Motor_all.tar.gz"
    log "::warning::本次运行产物不可用（${DATED_URL}），回退稳定路径: ${STABLE_URL}"
  fi
else
  export EXTRA_CONTEXT_URLS="${STABLE_URL}:MindIE-Motor_all.tar.gz"
  log "::warning::ATOMGIT_RUN_NUMBER 未设置，使用稳定路径: ${STABLE_URL}"
fi

export BUILD_ARGS="SWR_REGISTRY_BASE=${HARBOR_REGISTRY}
BASE_REPO=${BASE_REPO}
BASE_TAG=${BASE_TAG}
MOTOR_VERSION=${MOTOR_VERSION}"

log "目标镜像: ${HARBOR_REGISTRY}/${HARBOR_IMAGE}:${HARBOR_TAG}"
log "OUTPUT_MODE=${OUTPUT_MODE} OBS_PATH=${OBS_PATH}"
log "OBS_ARTIFACT_NAME=${OBS_ARTIFACT_NAME}"
log "DOCKERFILE_URL=${DOCKERFILE_URL}"
log "DOCKERFILE_REF=${DOCKERFILE_REF}（源码分支 MOTOR_BRANCH=${MOTOR_BRANCH}）"
log "EXTRA_CONTEXT_URLS=${EXTRA_CONTEXT_URLS}"
log "BUILD_ARGS: ${BUILD_ARGS//$'\n'/ }"

# ---------- 4. 构建 + 推送/导出（脚本内部负责申请远端 builder、buildx、push、OBS 上传）----------
# 12 个 cell 同时 clone 同一个仓库容易触发 gitcode 限流/503：先随机错峰 0~20 秒
jitter=$(( RANDOM % 21 ))
log "错峰等待 ${jitter}s 后再 clone 构建上下文"
sleep "${jitter}"

# build-and-push.sh 内部还要 clone 构建上下文，503 时整体重试 3 次
attempt=0
while [ "${attempt}" -lt 3 ]; do
  attempt=$((attempt + 1))
  log "build-and-push 第 ${attempt}/3 次尝试"
  if bash /tmp/buildkit-dev/oidc/build-and-push.sh; then
    log "build-and-push 成功（第 ${attempt} 次）"
    exit 0
  fi
  log "::warning::build-and-push 第 ${attempt} 次失败，30 秒后重试"
  sleep 30
done
log "::error::build-and-push 连续 3 次失败"
exit 1
