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
    AdoptEndpointSpec,
    AdoptInstanceMsg,
    EventType,
    HeartbeatMsg,
    InsEventMsg,
    RegisterMsg,
    StartCmdMsg,
)
from motor.common.resources.instance import AgentCapability, Instance, PDRole, ParallelConfig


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


def _adopt_payload(**overrides) -> dict:
    payload = {
        "job_name": "pd-decode-0",
        "model_name": "test-model",
        "role": "decode",
        "parallel_config": {"dp_size": 2, "tp_size": 1},
        "pod_ip": "10.0.0.21",
        "agent_port": "1027",
        "endpoints": [
            {"business_port": "8000"},
            {"business_port": "8001"},
        ],
    }
    payload.update(overrides)
    return payload


def test_instance_event_rejects_duplicate_ids() -> None:
    """Duplicate request IDs must fail before downstream ID-keyed mappings are built."""
    first = Instance(job_name="prefill", model_name="test-model", id=1, role=PDRole.ROLE_P)
    second = Instance(job_name="decode", model_name="test-model", id=1, role=PDRole.ROLE_D)

    with pytest.raises(ValidationError, match="duplicate instance IDs"):
        InsEventMsg(event=EventType.SET, instances=[first, second])


def test_adopt_instance_accepts_minimal_endpoint_payload() -> None:
    """The third-party contract only requires ip + business_port per endpoint."""
    message = AdoptInstanceMsg(**_adopt_payload())

    assert message.agent_type == "external"
    assert message.instance_id is None
    assert [endpoint.id for endpoint in message.endpoints] == [None, None]


def test_adopt_instance_accepts_nm_port_alias() -> None:
    """Legacy NodeManager re-registration keeps working through the nm_port alias."""
    payload = _adopt_payload()
    payload.pop("agent_port")

    message = AdoptInstanceMsg(nm_port="8088", **payload)

    assert message.agent_port == "8088"


def test_adopt_instance_ignores_runtime_endpoint_fields() -> None:
    """A full NodeManager Endpoint payload is accepted; runtime fields are dropped."""
    payload = _adopt_payload(
        endpoints=[
            {
                "id": 0,
                "business_port": "8000",
                "status": "normal",
                "hb_timestamp": 123.0,
                "workload": {"active_tokens": 99},
            }
        ],
        parallel_config={"dp_size": 1, "tp_size": 1},
    )

    message = AdoptInstanceMsg(**payload)

    assert message.endpoints[0].id == 0
    assert "status" not in message.endpoints[0].model_dump()
    assert "hb_timestamp" not in message.endpoints[0].model_dump()


def test_adopt_instance_rejects_duplicate_endpoint_ids() -> None:
    payload = _adopt_payload(
        endpoints=[
            {"id": 0, "business_port": "8000"},
            {"id": 0, "business_port": "8001"},
        ]
    )

    with pytest.raises(ValidationError, match="must be unique"):
        AdoptInstanceMsg(**payload)


def test_adopt_instance_requires_explicit_ids_for_engine_ft() -> None:
    payload = _adopt_payload(
        agent_capabilities=[AgentCapability.ENGINE_FT],
        ft_capability={"enabled": True},
    )

    with pytest.raises(ValidationError, match="endpoints\\[\\].id is required"):
        AdoptInstanceMsg(**payload)


def test_adopt_instance_engine_ft_requires_enabled_capability() -> None:
    payload = _adopt_payload(
        agent_capabilities=[AgentCapability.ENGINE_FT],
        ft_capability={"enabled": False},
        endpoints=[
            {"id": 0, "business_port": "8000"},
            {"id": 1, "business_port": "8001"},
        ],
    )

    with pytest.raises(ValidationError, match="engine_ft capability requires"):
        AdoptInstanceMsg(**payload)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"parallel_config": {"dp_size": 0, "tp_size": 1}}, "dp_size must be >= 1"),
        ({"parallel_config": {"dp_size": 1, "tp_size": 1}}, "exceeds parallel_config.dp_size"),
        (
            {
                "nnodes": 2,
                "node_rank": 2,
                "endpoints": [{"business_port": "8000"}],
                "parallel_config": {"dp_size": 2, "tp_size": 1},
            },
            "node_rank must be less than nnodes",
        ),
        ({"agent_type": "node_manager"}, "agent_type=external only"),
    ],
)
def test_adopt_instance_rejects_invalid_topology(overrides: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        AdoptInstanceMsg(**_adopt_payload(**overrides))


def test_adopt_instance_normalizes_agent_type() -> None:
    """agent_type follows the same strip/lower normalization as engine_type."""
    message = AdoptInstanceMsg(**_adopt_payload(agent_type=" External "))

    assert message.agent_type == "external"


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"enable_multi_endpoints": False}, "exactly one endpoint with id=0"),
        (
            {"enable_multi_endpoints": False, "endpoints": [{"id": 0, "business_port": "8000"}]},
            "device_num is required",
        ),
    ],
)
def test_adopt_instance_single_endpoint_mode_validation(overrides: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        AdoptInstanceMsg(**_adopt_payload(**overrides))


def test_adopt_instance_external_rejects_sglang() -> None:
    with pytest.raises(ValidationError, match="engine_type=vllm only"):
        AdoptInstanceMsg(**_adopt_payload(agent_type="external", engine_type="sglang"))


def test_adopt_endpoint_ip_is_optional_override() -> None:
    """Endpoint ip defaults to pod_ip in the assembler; the model keeps an optional override."""
    default_message = AdoptInstanceMsg(**_adopt_payload())
    assert default_message.endpoints[0].ip is None
    overridden = AdoptInstanceMsg(
        **_adopt_payload(
            parallel_config={"dp_size": 1, "tp_size": 1},
            endpoints=[{"ip": "127.0.0.9", "business_port": "8000"}],
        )
    )
    assert overridden.endpoints[0].ip == "127.0.0.9"


def test_adopt_device_info_accepts_numeric_id_without_rank() -> None:
    """device_id may be an integer and rank_id is recomputed, so both stay optional."""
    message = AdoptInstanceMsg(
        **_adopt_payload(
            parallel_config={"dp_size": 1, "tp_size": 1},
            endpoints=[
                AdoptEndpointSpec(
                    business_port="8000",
                    device_infos=[{"device_id": 12}, {"device_id": "13", "rank_id": 99}],
                )
            ],
        )
    )
    assert [info.device_id for info in message.endpoints[0].device_infos] == [12, "13"]
    assert message.endpoints[0].device_infos[1].rank_id == 99


def test_adopt_instance_single_endpoint_mode_accepts_id_zero() -> None:
    message = AdoptInstanceMsg(
        **_adopt_payload(
            enable_multi_endpoints=False,
            device_num=8,
            endpoints=[{"id": 0, "business_port": "8000"}],
        )
    )
    assert message.endpoints[0].id == 0
    assert message.device_num == 8
