# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from motor.common.resources.endpoint import Endpoint, Workload
from motor.common.resources.instance import Instance
from motor.config.coordinator import CoordinatorConfig


def _config(dual, standby, stagger=True):
    config = CoordinatorConfig()
    config.dual_active_config.enable_dual_active = dual
    config.dual_active_config.enable_staggered_scheduling = stagger
    config.standby_config.enable_master_standby = standby
    return config


def _prefill(instance_id=1, ip="192.0.2.10"):
    endpoint = Endpoint(id=0, ip=ip, business_port="8000", workload=Workload())
    return Instance(
        id=instance_id,
        job_name=f"p-{instance_id}",
        model_name="model",
        role="prefill",
        endpoints={"pod": {0: endpoint}},
    )


def _entry(iid, tokens, identity="192.0.2.10|8000||0"):
    return dict(instance_id=iid, endpoint_id=0, endpoint_identity=identity, active_tokens=tokens)


def _peer_snapshot(sequence: int, *, incarnation: str = "run-a", tokens: float = 12.0) -> dict:
    return {
        "protocol_version": 1,
        "cluster_id": "service-a",
        "sender_id": "pod-b",
        "sender_incarnation": incarnation,
        "sender_ip": "10.0.0.2",
        "sequence": sequence,
        "sent_at_ns": 1,
        "entries": [_entry(1, tokens)],
    }


def _peer_view(tokens):
    return dict(view_id="mgmt-a", revision=1, reverse_preference=False, entries=[_entry(1, tokens)])


def _worker_frames():
    """Full Mgmt views and expected Worker messages for expiry, loss and periodic repair."""

    def view(revision, entries):
        return {"view_id": "a", "revision": revision, "entries": entries, "reverse_preference": False}

    def delta(revision, entries):
        return {**view(revision, entries), "kind": "delta"}

    initial = view(1, [_entry(1, 10), _entry(2, 20)])
    repaired = view(4, [_entry(1, 5), _entry(2, 30)])
    empty = view(5, [])
    return [
        (initial, initial),
        (view(2, [_entry(2, 20)]), delta(2, [_entry(1, 0)])),
        (view(3, [_entry(2, 30)]), delta(3, [_entry(2, 30)])),
        (repaired, delta(4, [_entry(1, 5)])),
        (repaired, repaired),
        (empty, delta(5, [_entry(1, 0), _entry(2, 0)])),
        (empty, empty),
    ]
