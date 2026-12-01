# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import pytest
from pydantic import ValidationError

from motor.common.resources.endpoint import DeviceInfo, Endpoint, EndpointStatus
from motor.common.resources.http_msg_spec import (
    EventType,
    HeartbeatMsg,
    InsEventMsg,
    RegisterMsg,
    StartCmdMsg,
)
from motor.common.resources.instance import Instance, PDRole, ParallelConfig


def test_register_msg_round_trip_preserves_nested_models() -> None:
    message = RegisterMsg(
        job_name="job-a",
        model_name="model-a",
        role=PDRole.ROLE_P.value,
        pod_ip="10.0.0.1",
        business_port=["8000"],
        nm_port="9100",
        parallel_config=ParallelConfig(dp_size=2, tp_size=2),
        device_num=4,
        ft_capability={"enabled": True, "scale_down_supported": True},
    )

    restored = RegisterMsg.model_validate(message.model_dump())

    assert restored == message
    assert restored.parallel_config.world_size == 4
    assert restored.ft_capability.enabled is True
    assert restored.ft_capability.scale_down_supported is True


def test_start_cmd_msg_round_trip_preserves_endpoint_fields() -> None:
    endpoint = Endpoint(
        id=0,
        ip="10.0.0.1",
        business_port="8000",
        bootstrap_port=15557,
        status=EndpointStatus.NORMAL,
        device_infos=[DeviceInfo(device_id="0", rank_id="0")],
    )
    message = StartCmdMsg(
        job_name="job-a",
        role=PDRole.ROLE_P.value,
        instance_id=1,
        endpoints=[endpoint],
        master_dp_ip="10.0.0.1",
        d2d_peer_ips=["10.0.0.2"],
        node_rank=0,
        extra_env={"ENGINE_MODE": "native"},
    )

    restored = StartCmdMsg.model_validate(message.model_dump())

    assert restored == message
    assert restored.endpoints[0].status is EndpointStatus.NORMAL
    assert restored.endpoints[0].device_infos[0].rank_id == "0"


def test_heartbeat_msg_round_trip_preserves_endpoint_statuses() -> None:
    message = HeartbeatMsg(
        job_name="job-a",
        ins_id=1,
        ip="10.0.0.1",
        status={0: EndpointStatus.NORMAL, 1: EndpointStatus.PAUSED},
    )

    restored = HeartbeatMsg.model_validate(message.model_dump())

    assert restored == message
    assert restored.status == {0: EndpointStatus.NORMAL, 1: EndpointStatus.PAUSED}


def test_register_msg_rejects_invalid_bootstrap_port() -> None:
    with pytest.raises(ValidationError, match="bootstrap_port") as error:
        RegisterMsg(
            job_name="job-a",
            model_name="model-a",
            role=PDRole.ROLE_P.value,
            pod_ip="10.0.0.1",
            business_port=["8000"],
            bootstrap_port=0,
            nm_port="9100",
            parallel_config=ParallelConfig(dp_size=1),
            device_num=1,
        )
    assert [item["loc"] for item in error.value.errors()] == [("bootstrap_port",)]


def test_instance_event_rejects_duplicate_ids() -> None:
    """Duplicate request IDs must fail before downstream ID-keyed mappings are built."""
    first = Instance(job_name="prefill", model_name="test-model", id=1, role=PDRole.ROLE_P)
    second = Instance(job_name="decode", model_name="test-model", id=1, role=PDRole.ROLE_D)

    with pytest.raises(ValidationError, match="duplicate instance IDs"):
        InsEventMsg(event=EventType.SET, instances=[first, second])
