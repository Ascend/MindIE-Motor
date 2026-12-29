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

# Generate the image version manifest from this run's build metadata and base images.
# Invoked by the Image_artifacts_summary job in .test_nightly-mindie-motor-buildkit.yml.
# Required environment: ATOMGIT_WORKSPACE, ATOMGIT_OUTPUT, OBS_AK, OBS_SK,
# BASE_IMAGE_TYPE, VLLM_ASCEND_VERSION, VLLM_ASCEND_NIGHTLY_SPEC, MSPROBE_VERSION.
# Optional environment: MOTOR_BRANCH, ATOMGIT_REF_NAME, BUILD_ID, ATOMGIT_RUN_NUMBER.
set -euo pipefail

cd "${ATOMGIT_WORKSPACE}"

branch="${MOTOR_BRANCH:-${ATOMGIT_REF_NAME:-master}}"
if [[ "${branch}" == *"}" ]]; then
  branch="${branch%?}"
  echo "::warning::Removed trailing '}' from MOTOR_BRANCH before OBS lookup"
fi
run_date="$(TZ=Asia/Shanghai date +%Y%m%d)"
if [ -n "${BUILD_ID:-}" ]; then
  archive_dir="${BUILD_ID}"
elif [ -n "${ATOMGIT_RUN_NUMBER:-}" ]; then
  archive_dir="${run_date}.${ATOMGIT_RUN_NUMBER}"
else
  echo "::error::Cannot archive version manifest with image tar: missing BUILD_ID/ATOMGIT_RUN_NUMBER"
  exit 1
fi
printf 'branch=%s\narchive_dir=%s\n' "${branch}" "${archive_dir}" >> "${ATOMGIT_OUTPUT}"

build_run_id="${run_date}"
if [ -n "${ATOMGIT_RUN_NUMBER:-}" ]; then
  build_run_id="${run_date}.${ATOMGIT_RUN_NUMBER}"
fi
build_prefix="artifact/gitcode/test-motor/${branch}/daily/${build_run_id}"

tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT
case "$(uname -m)" in
  aarch64|arm64) obsutil_pkg=obsutil_linux_arm64 ;;
  *) obsutil_pkg=obsutil_linux_amd64 ;;
esac
curl --retry 5 --retry-delay 2 -fsSL \
  "https://obs-community.obs.cn-north-1.myhuaweicloud.com/obsutil/current/${obsutil_pkg}.tar.gz" \
  -o "${tmp_dir}/obsutil.tar.gz"
tar -xzf "${tmp_dir}/obsutil.tar.gz" -C "${tmp_dir}"
mkdir -p "${tmp_dir}/bin"
install -m 755 "$(find "${tmp_dir}" -maxdepth 2 -type f -name obsutil | head -n 1)" "${tmp_dir}/bin/obsutil"
export PATH="${tmp_dir}/bin:${PATH}"
export HOME="${tmp_dir}"
obsutil config -i="${OBS_AK}" -k="${OBS_SK}" -e="obs.cn-north-4.myhuaweicloud.com"

build_keys="$(obsutil ls -s "obs://mindie/${build_prefix}/" \
  | awk '$1 ~ /^obs:\/\/mindie\// { print $1 }' \
  | grep -E '^obs://mindie/.*/(ccae_reporter-[^/]+\.whl(\.json)?|motor-[^/]+\.whl(\.json)?|MindIE-Motor\.json|test_MindIE-Motor_all_(aarch64|x86_64)\.tar\.gz)$' \
  | sort || true)"
if [ -z "${build_keys}" ]; then
  echo "::error::No compile artifacts found under obs://mindie/${build_prefix}/"
  exit 1
fi

metadata_key="obs://mindie/${build_prefix}/MindIE-Motor.json"
obsutil cp "${metadata_key}" "${tmp_dir}/MindIE-Motor.json"
repo_url="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["repoUrl"])' "${tmp_dir}/MindIE-Motor.json")"
repo_branch="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["repoBranch"])' "${tmp_dir}/MindIE-Motor.json")"
commit_id="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["commitId"])' "${tmp_dir}/MindIE-Motor.json")"

: > "${tmp_dir}/base-images.txt"
: > "${tmp_dir}/base-sync-images.txt"
for os_name in ubuntu openeuler; do
  for device in a2 a3 a5; do
    resolved="$(DEVICE="${device}" OS_NAME="${os_name}" \
      BASE_IMAGE_TYPE="${BASE_IMAGE_TYPE}" \
      VLLM_ASCEND_VERSION="${VLLM_ASCEND_VERSION}" \
      VLLM_ASCEND_NIGHTLY_SPEC="${VLLM_ASCEND_NIGHTLY_SPEC}" \
      python3 .gitcode/workflows/scripts/nightly_resolve_base_image.py)"
    base_repo="$(printf '%s\n' "${resolved}" | sed -n 's/^BASE_REPO=//p')"
    base_tag="$(printf '%s\n' "${resolved}" | sed -n 's/^BASE_TAG=//p')"
    if [ -z "${base_repo}" ] || [ -z "${base_tag}" ]; then
      echo "::error::Could not resolve base image for ${device}/${os_name}"
      exit 1
    fi
    printf '%s\n' \
      "swr.cn-north-12.myhuaweicloud.com/atlas_inference/vllm-ascend:${base_tag}" \
      >> "${tmp_dir}/base-images.txt"
    printf '%s/%s:%s\n' \
      "swr.cn-north-4.myhuaweicloud.com" "${base_repo}" "${base_tag}" \
      >> "${tmp_dir}/base-sync-images.txt"
  done
done

manifest_dir="$(mktemp -d "${ATOMGIT_WORKSPACE}/.image-version.XXXXXX")"
manifest="${manifest_dir}/MindIE_Motor_vLLM_version.txt"
{
  printf '%s\n' '****************************************VLLM_ASCEND BASE IMAGE*************************************************'
  cat "${tmp_dir}/base-images.txt"
  printf '%s\n' '****************************************VLLM_ASCEND BASE SYNC IMAGE*************************************************'
  cat "${tmp_dir}/base-sync-images.txt"
  printf '%s\n' '**************************************MindIE-Motor***************************************************'
  while IFS= read -r key; do
    [ -n "${key}" ] || continue
    object="${key#obs://mindie/}"
    printf 'https://mindie.obs.cn-north-4.myhuaweicloud.com/%s\n' "${object}"
  done <<< "${build_keys}"
  printf 'repoUrl: %s\n' "${repo_url}"
  printf 'repoBranch: %s\n' "${repo_branch}"
  printf 'commitId: %s\n' "${commit_id}"
  printf 'msprobe_commitid:%s\n' "${MSPROBE_VERSION}"
} > "${manifest}"

{
  printf 'manifest_dir=%s\n' "${manifest_dir}"
  printf 'manifest_path=%s\n' "${manifest}"
} >> "${ATOMGIT_OUTPUT}"
echo "Generated ${manifest}"
