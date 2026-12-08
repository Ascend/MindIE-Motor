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

set -euo pipefail

NAMESPACE=${1:-}

if [[ -z "$NAMESPACE" ]]; then
  echo "Usage: $0 <namespace>" >&2
  exit 1
fi

if [[ "${MOTOR_DEPLOY_MODE:-}" == "rbg" ]]; then
  SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
  WORKDIR=${WORKDIR:-"$SCRIPT_DIR/../deployer"}
  (
    cd "$WORKDIR"
    python3 - "$NAMESPACE" <<'PY'
import sys
from lib.rbg.lifecycle import cleanup_rbg

cleanup_rbg(sys.argv[1])
PY
  )
  echo "RBG cleanup completed for namespace: $NAMESPACE"
  exit 0
fi

echo "Cleaning resources in namespace: $NAMESPACE"

kubectl delete configmap motor-config -n "$NAMESPACE" --ignore-not-found=true

kubectl delete inferservicesets.mindcluster.huawei.com --all -n "$NAMESPACE" --ignore-not-found=true || true

kubectl delete deployment --all -n "$NAMESPACE" --ignore-not-found=true
kubectl delete service --all -n "$NAMESPACE" --ignore-not-found=true
kubectl delete serviceaccount mindie-motor-controller -n "$NAMESPACE" --ignore-not-found=true

kubectl delete clusterrolebinding "mindie-controller-binding-${NAMESPACE}" --ignore-not-found=true
kubectl delete clusterrole "mindie-controller-role-${NAMESPACE}" --ignore-not-found=true

echo "Cleanup completed for namespace: $NAMESPACE"
