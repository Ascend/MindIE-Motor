# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest

from motor.common.resources import Endpoint, Instance, InsStatus, ReadOnlyInstance
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.config.controller import ControllerConfig
from motor.controller.core.instance_manager import InstanceManager
from motor.controller.fault_tolerance.instance_circuit_breaker import InstanceCircuitBreaker


@pytest.fixture
def config() -> Iterator[ControllerConfig]:
    controller_config = ControllerConfig()
    controller_config.fault_tolerance_config.instance_circuit_breaker_window = 5
    with patch.dict(ThreadSafeSingleton._instances):
        ThreadSafeSingleton._instances.pop(InstanceCircuitBreaker, None)
        yield controller_config


def test_restart_window_count_and_reload(config: ControllerConfig) -> None:
    unconfigured_breaker = InstanceCircuitBreaker()
    breaker = InstanceCircuitBreaker(config)
    assert InstanceCircuitBreaker() is breaker is unconfigured_breaker
    instance = Instance(job_name="new-job", model_name="model", id=200, role="prefill")
    with patch(
        "motor.controller.fault_tolerance.instance_circuit_breaker.time.monotonic", side_effect=[0, 10, 310, 609, 950]
    ):
        assert breaker.record_instance_start(instance) == 0
        assert breaker.last_restart_instances[instance.job_name] == 0
        assert not breaker.get_circuit_broken_jobs()
        replacement = instance.model_copy(update={"id": 201})
        assert breaker.record_instance_start(replacement) == 2
        assert breaker.record_instance_start(instance) == 1  # exactly 5 minutes
        assert breaker.record_instance_start(instance) == 2
        config.fault_tolerance_config.instance_circuit_breaker_window = 15
        breaker.update_config(config)
        assert breaker.record_instance_start(instance) == 2

    config.fault_tolerance_config.instance_circuit_breaker_window = 0
    breaker.update_config(config)
    assert not breaker.last_restart_instances


def test_enable_instance_circuit_breaker_tracks_config_reload(config: ControllerConfig) -> None:
    breaker = InstanceCircuitBreaker()
    for window, enabled in ((5, True), (0, False)):
        config.fault_tolerance_config.instance_circuit_breaker_window = window
        breaker.update_config(config)
        assert breaker.enable_instance_circuit_breaker is enabled


def test_circuit_broken_jobs_returns_snapshot(config: ControllerConfig) -> None:
    breaker = InstanceCircuitBreaker(config)
    breaker.circuit_broken_instances.add("prefill-a")
    jobs = breaker.get_circuit_broken_jobs()
    config.fault_tolerance_config.instance_circuit_breaker_window = 0
    breaker.update_config(config)
    assert jobs == frozenset({"prefill-a"})
    assert not breaker.get_circuit_broken_jobs()


def test_circuit_broken_jobs_is_empty_when_disabled(config: ControllerConfig) -> None:
    config.fault_tolerance_config.instance_circuit_breaker_window = 0
    breaker = InstanceCircuitBreaker(config)
    with patch.object(breaker, "circuit_broken_instances", {"prefill-a"}):
        assert breaker.get_circuit_broken_jobs() == frozenset()


@pytest.mark.parametrize(
    "scenario",
    [
        "1p1d",
        "2p1d",
        "unique_decode",
        "paused",
        "other_model",
        "concurrent",
        "1u",
        "2u",
        "epd_no_encoder",
        "epd_inactive_encoder",
        "epd_unique_encoder",
        "epd_two_encoders",
    ],
)
def test_restart_window_circuit_breaker_capacity(config: ControllerConfig, scenario: str) -> None:
    endpoint = Endpoint(id=0, ip="127.0.0.1", business_port="8080")
    prefill = Instance(
        job_name="prefill-a",
        model_name="model",
        id=200,
        role="prefill",
        endpoints={endpoint.ip: {endpoint.id: endpoint}},
    )
    target = prefill
    peer = prefill.model_copy(update={"id": 100, "job_name": "prefill-b"})
    decode = prefill.model_copy(update={"id": 101, "job_name": "decode", "role": "decode"})
    candidates = [prefill, decode]
    if scenario != "1p1d":
        candidates.append(peer)
    if scenario == "unique_decode":
        target = decode
    elif scenario == "paused":
        peer.recovery_paused = True
    elif scenario == "other_model":
        peer.model_name = "different-model"
    elif scenario in ("1u", "2u"):
        prefill.role = "union"
        peer.role = "union"
        candidates = [prefill, peer] if scenario == "2u" else [prefill]

    for candidate in candidates:
        candidate.status = InsStatus.ACTIVE
    if scenario == "epd_no_encoder":
        config.has_encode_instances = True
    elif scenario.startswith("epd_"):
        encoder = prefill.model_copy(update={"id": 102, "job_name": "encoder-a", "role": "encode"})
        candidates.append(encoder)
        if scenario == "epd_inactive_encoder":
            encoder.status = InsStatus.INACTIVE
        else:
            target = encoder
            if scenario == "epd_two_encoders":
                candidates.append(encoder.model_copy(update={"id": 103, "job_name": "encoder-b"}))

    breaker = InstanceCircuitBreaker(config)
    targets = [target]
    if scenario == "concurrent":
        targets.append(peer)

    for instance in targets:
        assert breaker.record_instance_start(instance) == 0

    barrier = Barrier(len(targets))

    def reach_threshold(instance: Instance) -> int:
        barrier.wait(timeout=5)
        return breaker.record_instance_start(instance)

    with (
        patch.object(InstanceManager, "get_instances", return_value=list(map(ReadOnlyInstance, candidates))),
        ThreadPoolExecutor(max_workers=len(targets)) as executor,
    ):
        assert list(executor.map(reach_threshold, targets)) == [2] * len(targets)

    if scenario == "concurrent":
        assert len(breaker.circuit_broken_instances) == 1
        assert breaker.circuit_broken_instances <= {"prefill-a", "prefill-b"}
    else:
        expected = {
            "2p1d": {"prefill-a"},
            "2u": {"prefill-a"},
            "epd_two_encoders": {"encoder-a"},
        }
        assert breaker.circuit_broken_instances == expected.get(scenario, set())

    config.fault_tolerance_config.instance_circuit_breaker_window = 0
    breaker.update_config(config)
    assert not breaker.circuit_broken_instances
