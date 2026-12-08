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

# 把 smoke 源 tag 原样发布为 latest / legacy（保持单 manifest）。
# 由 .gitcode/workflows/.test_nightly-mindie-motor-buildkit.yml 的 Publish_smoke_latest 调用；
# SOURCE_IMAGE / LATEST_IMAGE / LEGACY_IMAGE 来自 job env。
set -eu
export SOURCE_IMAGE="swr.cn-north-4.myhuaweicloud.com/atlas-ci/test-mindie-motor-nightly:gitcode-action-test-ubuntu-aarch64-910b-latest"
export LATEST_IMAGE="swr.cn-north-4.myhuaweicloud.com/atlas-ci/test-mindie-motor-nightly:latest"
export LEGACY_IMAGE="swr.cn-north-4.myhuaweicloud.com/atlas-ci/test-mindie-motor-nightly:gitcode-action-test-latest"
echo "SOURCE=${SOURCE_IMAGE}"
echo "LATEST=${LATEST_IMAGE}"

python3 - <<'PY'
import hashlib
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

REG = "swr.cn-north-4.myhuaweicloud.com"
REPO = "atlas-ci/test-mindie-motor-nightly"
MANIFEST_V2 = "application/vnd.docker.distribution.manifest.v2+json"

src_tag = os.environ["SOURCE_IMAGE"].rsplit(":", 1)[1]
dst_tags = [
    os.environ["LATEST_IMAGE"].rsplit(":", 1)[1],
    os.environ["LEGACY_IMAGE"].rsplit(":", 1)[1],
]


def http(url, method="GET", headers=None, data=None):
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()
    except Exception as exc:  # noqa: BLE001
        return 0, {}, str(exc).encode()


cfg = json.load(open(os.path.join(os.environ["DOCKER_CONFIG"], "config.json"), encoding="utf-8"))
user, pwd = base64.b64decode(cfg["auths"][REG]["auth"]).decode().split(":", 1)
basic = "Basic " + base64.b64encode(("%s:%s" % (user, pwd)).encode()).decode()

status, headers, _ = http("https://%s/v2/" % REG, headers={"Authorization": basic})
bearer = None
if status == 401:
    challenge = headers.get("WWW-Authenticate") or headers.get("Www-Authenticate") or ""
    realm = service = None
    for part in challenge.replace("Bearer ", "").split(","):
        k, _, v = part.strip().partition("=")
        v = v.strip('"')
        if k == "realm":
            realm = v
        elif k == "service":
            service = v
    if realm:
        q = {"scope": "repository:%s:pull,push" % REPO}
        if service:
            q["service"] = service
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(q)
        st2, _, body2 = http(url, headers={"Authorization": basic})
        if st2 == 200:
            bearer = json.loads(body2.decode()).get("token")
auth = {"Authorization": "Bearer " + bearer} if bearer else {"Authorization": basic}

url = "https://%s/v2/%s/manifests/%s" % (REG, REPO, src_tag)
status, _, body = http(url, headers=dict(auth, Accept=MANIFEST_V2))
if status != 200:
    print("GET source manifest failed:", status, body[:300].decode("utf-8", "replace"))
    sys.exit(1)
manifest = body
manifest_digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
try:
    config_digest = (json.loads(manifest.decode('utf-8')).get('config') or {}).get('digest')
except Exception:  # noqa: BLE001
    config_digest = None
print("IMAGE_MANIFEST=%s" % manifest_digest)
print("IMAGE_ID=%s" % config_digest)
if b'"manifests"' in manifest:
    print("ERROR: source is a manifest list, expected single manifest")
    sys.exit(1)

for tag in dst_tags:
    status, _, body = http(
        "https://%s/v2/%s/manifests/%s" % (REG, REPO, tag),
        method="PUT",
        headers=dict(auth, **{"Content-Type": MANIFEST_V2}),
        data=manifest,
    )
    if status not in (200, 201, 202):
        print("PUT %s failed: %s %s" % (tag, status, body[:300].decode("utf-8", "replace")))
        sys.exit(1)
    print("PUT %s -> %s" % (tag, status))
print("IMAGE_ID_FOR_RECONCILE=%s" % config_digest)
print("OK: latest/legacy updated")
PY
