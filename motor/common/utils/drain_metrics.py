# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import re

DRAIN_METRICS = {
    "vllm": ("vllm:num_requests_waiting", "vllm:num_requests_running"),
    "sglang": ("sglang:num_waiting_reqs", "sglang:num_running_reqs"),
}


def parse_drain_metrics(metrics_text: str, engine_type: str) -> dict[str, int]:
    """Parse the native engine counters required for fail-closed draining."""
    metric_names = DRAIN_METRICS.get(engine_type.strip().lower())
    if metric_names is None:
        raise RuntimeError(f"unsupported engine type for drain metrics: {engine_type}")
    values = {name: 0 for name in metric_names}
    found: set[str] = set()
    for raw_line in metrics_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        metric_name = line.split("{", 1)[0].split(None, 1)[0]
        if metric_name not in values:
            continue
        match = re.fullmatch(r"[^\s{]+(?:\{.*\})?\s+(\d+(?:\.0+)?)", line)
        if match is None:
            raise RuntimeError(f"invalid drain metric sample: {metric_name}")
        values[metric_name] += int(match.group(1).split(".")[0])
        found.add(metric_name)
    missing = set(metric_names) - found
    if missing:
        raise RuntimeError(f"missing drain metrics: {sorted(missing)}")
    waiting_name, running_name = metric_names
    return {"waiting": values[waiting_name], "running": values[running_name]}
