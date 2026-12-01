# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import time
from unittest.mock import MagicMock, patch

import pytest

from motor.common.resources.endpoint import Endpoint, EndpointStatus
from motor.common.alarm.server_exception_event import ServerExceptionReason
from motor.common.resources.instance import (
    InsStatus,
    Instance,
    PDRole,
    ParallelConfig,
    ReadOnlyInstance,
)


def _endpoint(endpoint_id: int = 0, ip: str = "10.0.0.1", headless: bool = False) -> Endpoint:
    return Endpoint(
        id=endpoint_id,
        ip=ip,
        business_port="8000",
        headless=headless,
    )


def _instance(**overrides) -> Instance:
    defaults = {
        "job_name": "job-a",
        "model_name": "model-a",
        "id": 1,
        "role": PDRole.ROLE_P.value,
        "parallel_config": ParallelConfig(dp_size=2, pcp_size=1, tp_size=1, pp_size=1),
    }
    defaults.update(overrides)
    return Instance(**defaults)


class TestParallelConfig:
    def test_auto_derives_world_and_local_size(self):
        config = ParallelConfig(dp_size=2, pcp_size=2, tp_size=3, pp_size=4)

        assert config.world_size == 48
        assert config.local_world_size == 24

    def test_enable_ep_sets_ep_size_to_world_size(self):
        config = ParallelConfig(dp_size=2, pcp_size=2, tp_size=2, pp_size=2, enable_ep=True)

        assert config.world_size == 16
        assert config.ep_size == 16


class TestPDRole:
    def test_missing_hybrid_literal_maps_to_union(self):
        assert PDRole("both") is PDRole.ROLE_U


class TestInstanceNodeManagers:
    def test_add_del_and_has_node_mgr(self):
        instance = _instance()

        instance.add_node_mgr("10.0.0.1", "9100")
        assert instance.has_node_mgr("10.0.0.1") is True
        assert instance.get_node_managers_num() == 1

        instance.del_node_mgr("10.0.0.1", "9100")
        assert instance.has_node_mgr("10.0.0.1") is False

    def test_add_node_mgr_ignores_invalid_input(self):
        instance = _instance()
        instance.add_node_mgr(None, "9100")
        assert instance.get_node_managers_num() == 0


class TestInstanceEndpoints:
    def test_add_and_del_endpoints(self):
        instance = _instance()
        endpoints = {0: _endpoint(0), 1: _endpoint(1)}

        instance.add_endpoints("10.0.0.1", endpoints)
        assert instance.get_endpoints_num() == 2
        assert instance.is_ip_in_endpoints("10.0.0.1") is True

        instance.del_endpoints("10.0.0.1")
        assert instance.get_endpoints_num() == 0

    def test_is_endpoints_enough_in_multi_endpoint_mode(self):
        instance = _instance(enable_multi_endpoints=True)
        instance.add_endpoints("10.0.0.1", {0: _endpoint(0)})
        assert instance.is_endpoints_enough() is False

        instance.add_endpoints("10.0.0.2", {1: _endpoint(1, ip="10.0.0.2")})
        assert instance.is_endpoints_enough() is True

    def test_is_endpoints_enough_in_single_endpoint_mode(self):
        instance = _instance(
            enable_multi_endpoints=False,
            parallel_config=ParallelConfig(dp_size=1, pcp_size=2, tp_size=2, pp_size=2),
        )
        instance.add_node_mgr("10.0.0.1", "9100", device_num=4)
        assert instance.is_endpoints_enough() is False

        instance.add_node_mgr("10.0.0.2", "9100", device_num=4)
        assert instance.is_endpoints_enough() is True

    def test_get_all_endpoints_excludes_headless_and_uses_cache(self):
        instance = _instance(enable_multi_endpoints=True)
        instance.add_endpoints(
            "10.0.0.1",
            {
                0: _endpoint(0),
                1: _endpoint(1, headless=True),
            },
        )

        first = instance.get_all_endpoints()
        second = instance.get_all_endpoints()

        assert len(first) == 1
        assert first[0].id == 0
        assert second == first

        # Mutating the source without invalidating the cache must not change
        # the cached snapshot.
        instance.endpoints["10.0.0.1"][2] = _endpoint(2)
        assert len(instance.get_all_endpoints()) == 1

        instance.invalidate_endpoints_cache()
        third = instance.get_all_endpoints()
        assert {endpoint.id for endpoint in third} == {0, 2}

    def test_update_heartbeat_success_and_failure(self):
        instance = _instance()
        instance.add_endpoints("10.0.0.1", {0: _endpoint(0), 1: _endpoint(1)})

        timestamp = time.time()
        ok = instance.update_heartbeat(
            "10.0.0.1",
            timestamp,
            {0: EndpointStatus.NORMAL, 1: EndpointStatus.NORMAL},
        )
        assert ok is True
        for endpoint in instance.get_endpoints("10.0.0.1").values():
            assert endpoint.hb_timestamp == timestamp
            assert endpoint.status == EndpointStatus.NORMAL

        bad = instance.update_heartbeat("10.0.0.1", timestamp, {0: EndpointStatus.NORMAL})
        assert bad is False

    def test_is_all_endpoints_ready_and_paused(self):
        instance = _instance()
        instance.add_endpoints("10.0.0.1", {0: _endpoint(0), 1: _endpoint(1)})

        assert instance.is_all_endpoints_ready() is False

        for endpoint in instance.get_all_endpoints():
            endpoint.status = EndpointStatus.NORMAL
        assert instance.is_all_endpoints_ready() is True

        for endpoint in instance.get_all_endpoints():
            endpoint.status = EndpointStatus.PAUSED
        assert instance.is_all_endpoints_paused() is True

    @patch("motor.controller.observability.observability.Observability")
    def test_is_all_endpoints_alive_reports_dead_endpoints(self, mock_obs_cls):
        mock_obs_cls.return_value = MagicMock()
        instance = _instance(status=InsStatus.ACTIVE)
        dead = _endpoint(0)
        dead.hb_timestamp = time.time() - 1000
        instance.add_endpoints("10.0.0.1", {0: dead})

        assert instance.is_all_endpoints_alive() is False
        mock_obs_cls.return_value.add_alarm.assert_called_once()
        alarm = mock_obs_cls.return_value.add_alarm.call_args.args[0]
        assert alarm.reason_id == ServerExceptionReason.HEARTBEAT_TIMEOUT.value
        assert alarm.location == "service name=Controller, endpoint ip=10.0.0.1, endpoint ids=[0]"


class TestReadOnlyInstance:
    def test_blocks_modification_methods(self):
        read_only = ReadOnlyInstance(_instance())

        with pytest.raises(AttributeError, match="does not allow modification"):
            read_only.add_node_mgr("10.0.0.1", "9100")

    def test_allows_read_methods(self):
        read_only = ReadOnlyInstance(_instance())
        assert read_only.job_name == "job-a"
