# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""ReadOnlyInstance copy paths must carry the fields the controller pushes to the coordinator.

Regression guard: to_instance() / __deepcopy__ previously dropped dispatch_capabilities,
engine_type and enable_multi_endpoints, leaving the coordinator with empty capabilities so
readiness stayed instances_status=unknown forever.
"""

import copy
from unittest.mock import patch

from motor.common.resources.endpoint import Endpoint

from motor.common.resources.instance import Instance, PDRole, ReadOnlyInstance


def _instance() -> Instance:
    return Instance(
        job_name="p0",
        model_name="m",
        id=1,
        role=PDRole.ROLE_P.value,
        engine_type="vllm",
        dispatch_capabilities=["concurrent_engine_sync"],
        enable_multi_endpoints=False,
    )


def test_to_instance_preserves_dispatch_fields():
    read_only = ReadOnlyInstance(_instance())

    copied = read_only.to_instance()

    assert copied.dispatch_capabilities == ["concurrent_engine_sync"]
    assert copied.engine_type == "vllm"
    assert copied.enable_multi_endpoints is False


def test_to_instance_dispatch_capabilities_is_independent_copy():
    read_only = ReadOnlyInstance(_instance())

    copied = read_only.to_instance()
    copied.dispatch_capabilities.append("prefill_handoff_decode")

    # Mutating the copy must not bleed back into the wrapped instance.
    assert read_only.to_instance().dispatch_capabilities == ["concurrent_engine_sync"]


def test_to_instance_preserves_independent_ft_capability_copy():
    instance = _instance()
    instance.ft_capability.enabled = True

    copied = ReadOnlyInstance(instance).to_instance()

    assert copied.ft_capability == instance.ft_capability
    assert copied.ft_capability is not instance.ft_capability


def test_deepcopy_preserves_independent_ft_capability_copy():
    instance = _instance()
    instance.ft_capability.enabled = True
    instance.ft_capability.scale_down_supported = True
    instance.ft_capability.external_lb = True

    copied = copy.deepcopy(ReadOnlyInstance(instance))

    assert copied.ft_capability == instance.ft_capability
    assert copied.ft_capability is not instance.ft_capability


def test_deepcopy_preserves_dispatch_fields():
    read_only = ReadOnlyInstance(_instance())

    duplicated = copy.deepcopy(read_only)

    assert duplicated.dispatch_capabilities == ["concurrent_engine_sync"]
    assert duplicated.engine_type == "vllm"
    assert duplicated.enable_multi_endpoints is False


def test_heartbeat_before_relaunch_ack_cannot_satisfy_full_restart_readiness():
    instance = Instance(job_name="decode", model_name="model", id=7, role="decode")
    endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="8000")
    endpoint.hb_timestamp = 100.0
    instance.add_endpoints(endpoint.ip, {0: endpoint})
    with patch("motor.common.resources.instance.time.time", return_value=101.0):
        assert instance.is_all_endpoints_heartbeat_fresh()
        assert not instance.is_all_endpoints_heartbeat_fresh(not_before=100.5)
        endpoint.hb_timestamp = 100.6
        assert instance.is_all_endpoints_heartbeat_fresh(not_before=100.5)
