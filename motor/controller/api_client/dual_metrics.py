# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Merge per-Pod Motor samples without counting the same engines twice."""

_LOCAL_PREFIXES = ("motor:coordinator_", "motor:scheduler_", "motor:kv_cache_", "motor:kv_conductor_")
_LOCAL_STATS = ("request_count", "active_tokens", "remote_active_tokens", "total_cnt", "fresh_load")


def _local_sample(line: str) -> bool:
    return line.startswith(_LOCAL_PREFIXES) or (
        line.startswith("motor:endpoint_state{") and any(f'stat="{s}"' in line for s in _LOCAL_STATS)
    )


def _tag(line: str, ip: str) -> str:
    label = f'coordinator_replica="{ip}"'
    key, sep, tail = line.partition(" ")
    if "{" in key:
        return line.replace("{", "{" + label + ("" if key.endswith("{}") else ","), 1)
    return f"{key}{{{label}}}{sep}{tail}"


def merge_pod_metrics(samples: dict[str, str | None]) -> str | None:
    """Retain the first successful Pod's shared data and every Pod's local observations."""
    if not any(samples.values()):
        return None
    result = []
    metadata = set()
    primary = True
    for ip, text in samples.items():
        if not text:
            continue
        for line in text.splitlines():
            if line.startswith(("# HELP ", "# TYPE ")):
                _, kind, name, *_ = line.split()
                wanted = primary or name.startswith(_LOCAL_PREFIXES) or name == "motor:endpoint_state"
                if wanted and (kind, name) not in metadata:
                    result.append(line)
                    metadata.add((kind, name))
            elif _local_sample(line):
                result.append(_tag(line, ip))
            elif primary and line != "# EOF":
                result.append(line)
        primary = False
    result.append("# TYPE motor:coordinator_scrape_up gauge")
    for ip, text in samples.items():
        result.append(_tag(f"motor:coordinator_scrape_up {int(bool(text))}", ip))
    return "\n".join(result) + "\n"
