# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""解析基础镜像引用（tag / nightly 两种模式）。

输入（环境变量）：
  BASE_IMAGE_TYPE             tag（默认）| nightly
  DEVICE                      a2 / a3 / a5（910b → a2）
  OS_NAME                     ubuntu / openeuler
  VLLM_ASCEND_VERSION         tag 模式版本，如 v0.30.0
  VLLM_ASCEND_NIGHTLY_SPEC    nightly 模式：完整 tag，或 branch@YYYYMMDD[-rN]
  DOCKER_CONFIG               swr-login 写好的临时凭据目录（nightly 查询用）

输出（stdout，供 eval 使用）：
  BASE_REPO=images_sync/vllm-ascend | inference/vllm-ascend
  BASE_TAG=v0.30.0-openeuler | nightly-ci-...
stderr 打印 BASE_IMAGE=<完整引用>，便于日志核对。

说明：SWR 的 /v2/ 接口对私有仓库要求 Bearer token——先用 Basic 拿 401 的
WWW-Authenticate challenge，再去 token 服务换 token，然后带 Bearer 重试。
"""

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

REG = "swr.cn-north-4.myhuaweicloud.com"
KIND = (os.environ.get("BASE_IMAGE_TYPE") or "tag").strip().lower()
DEV = (os.environ.get("DEVICE") or "a2").strip()
OS_NAME = (os.environ.get("OS_NAME") or "ubuntu").strip()
VER = (os.environ.get("VLLM_ASCEND_VERSION") or "v0.30.0").strip()
SPEC = (os.environ.get("VLLM_ASCEND_NIGHTLY_SPEC") or "").strip()
# 兜底：直接给完整 tag 时跳过 SWR 查询（临时凭据没有 inference 仓读权限时用）
TAG_OVERRIDE = (os.environ.get("VLLM_ASCEND_NIGHTLY_TAG") or "").strip()


def fail(msg):
    print("ERROR: " + msg, file=sys.stderr)
    sys.exit(1)


def _basic_auth():
    cfg_path = os.path.join(os.environ.get("DOCKER_CONFIG", "/home/user/.docker"), "config.json")
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        user, pwd = base64.b64decode(cfg["auths"][REG]["auth"]).decode().split(":", 1)
    except Exception as exc:  # noqa: BLE001
        fail("读取 DOCKER_CONFIG 凭据失败（swr-login 是否成功？）: %s" % exc)
    return user, pwd


def _http(url, headers=None, method="GET"):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()
    except Exception as exc:  # noqa: BLE001
        return 0, {}, str(exc).encode()


def _token_for(repo, scope_action="pull"):
    """用 Basic 凭据去 token 服务换 Bearer token（私有仓库必需）。"""
    user, pwd = _basic_auth()
    basic = "Basic " + base64.b64encode(("%s:%s" % (user, pwd)).encode()).decode()

    status, headers, _ = _http("https://%s/v2/" % REG, headers={"Authorization": basic})
    challenge = headers.get("WWW-Authenticate") or headers.get("Www-Authenticate") or ""
    realm = service = None
    for part in challenge.replace("Bearer ", "").split(","):
        key, _, val = part.strip().partition("=")
        val = val.strip('"')
        if key == "realm":
            realm = val
        elif key == "service":
            service = val
    if not realm:
        # 不需要 token（公开仓库或 Basic 直接可用）
        return None, basic
    query = {"scope": "repository:%s:%s" % (repo, scope_action)}
    if service:
        query["service"] = service
    url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
    status, _, body = _http(url, headers={"Authorization": basic})
    if status != 200:
        fail("获取 SWR token 失败（status=%s）：token 服务=%s" % (status, realm))
    token = json.loads(body.decode()).get("token") or json.loads(body.decode()).get("access_token")
    if not token:
        fail("SWR token 响应里没有 token 字段")
    return token, basic


def list_tags(repo):
    """列出仓库全部 tag（自动带 Bearer + 处理分页）。"""
    token, basic = _token_for(repo)
    headers = {"Authorization": "Bearer " + token} if token else {"Authorization": basic}
    url = "https://%s/v2/%s/tags/list?n=1000" % (REG, repo)
    tags = []
    while url:
        status, hdrs, body = _http(url, headers=headers)
        if status == 401:
            fail(
                "查询 SWR tag 列表 401（repo=%s）：临时凭据无该仓库读权限。\n"
                "  办法1：把 VLLM_ASCEND_NIGHTLY_SPEC 直接写成完整 tag（nightly-ci-...-rN），跳过查询；\n"
                "  办法2：给 job 加环境变量 VLLM_ASCEND_NIGHTLY_TAG=<完整 tag>；\n"
                "  办法3：把 BASE_IMAGE_TYPE 改回 tag。" % repo
            )
        if status == 404:
            fail("仓库不存在：%s/%s" % (REG, repo))
        if status != 200:
            fail("查询 SWR tag 列表失败（%s）：status=%s %s" % (repo, status, body[:200].decode("utf-8", "replace")))
        data = json.loads(body.decode())
        tags.extend(data.get("tags") or [])
        link = hdrs.get("Link") or hdrs.get("link") or ""
        nxt = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = nxt.group(1) if nxt else ""
    return tags


def resolve_nightly(spec):
    if TAG_OVERRIDE.startswith("nightly-ci-"):
        return TAG_OVERRIDE  # 显式指定完整 tag，不查询
    if spec.startswith("nightly-ci-"):
        return spec  # 已是完整 tag，直接使用（不查询）

    if "@" not in spec:
        fail(
            "BASE_IMAGE_TYPE=nightly 需要 VLLM_ASCEND_NIGHTLY_SPEC"
            "（完整 tag 或 branch@YYYYMMDD[-rN]），当前为空/非法: %r" % spec
        )

    branch, rest = spec.split("@", 1)
    m = re.match(r"^(\d{8})(?:-r(\d+))?$", rest)
    if not m:
        fail("无法解析 VLLM_ASCEND_NIGHTLY_SPEC: %s（期望 branch@YYYYMMDD[-rN]）" % spec)
    date, rev = m.group(1), m.group(2)

    tags = list_tags("inference/vllm-ascend")
    pref = "nightly-ci-%s-%s" % (branch, DEV)

    def _os_match(tag):
        rest = tag[len(pref) :]
        if OS_NAME == "openeuler":
            return rest.startswith("-openeuler-")
        # ubuntu 的 tag 没有 -ubuntu- 段：只要不是 openeuler 变体即可
        return not rest.startswith("-openeuler-")

    cand = [t for t in tags if t.startswith(pref) and _os_match(t) and ("-%s-" % date in t)]
    if rev:
        cand = [t for t in cand if t.endswith("-r%s" % rev)]
    if not cand:
        same_day = sorted(t for t in tags if t.startswith(pref) and ("-%s-" % date in t))
        hint = ("\n  该 dev 在 %s 当天可用 tag（最多 10 个）: %s" % (date, same_day[:10])) if same_day else ""
        fail(
            "SWR 中没有匹配的 nightly tag: spec=%s dev=%s os=%s date=%s rev=%s%s"
            % (spec, DEV, OS_NAME, date, rev or "*", hint)
        )

    def rev_of(tag):
        mm = re.search(r"-r(\d+)$", tag)
        return int(mm.group(1)) if mm else 0

    return sorted(cand, key=rev_of)[-1]


if KIND == "nightly":
    repo = "inference/vllm-ascend"
    tag = resolve_nightly(SPEC)
else:
    repo = "images_sync/vllm-ascend"
    suffix = ""
    if DEV in ("a3", "a5"):
        suffix += "-" + DEV
    if OS_NAME == "openeuler":
        suffix += "-openeuler"
    tag = VER + suffix

print("BASE_REPO=%s" % repo)
print("BASE_TAG=%s" % tag)
print("BASE_IMAGE=%s/%s:%s" % (REG, repo, tag), file=sys.stderr)
