# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import pytest
import queue
from unittest.mock import Mock, patch, MagicMock

from motor.config.controller import ControllerConfig
from motor.controller.core.event_pusher import EventPusher, Event
from motor.common.resources.instance import Instance, InsStatus, ReadOnlyInstance
from motor.common.resources.endpoint import Endpoint, EndpointStatus
from motor.controller.core.observer import ObserverEvent
from motor.common.resources.http_msg_spec import EventType
from motor.controller.fault_tolerance.engine_recovery.runtime import FtPhase, FtRuntime, get_ft_runtime_store
from motor.common.discovery.monitor import DiscoveryUnavailable, EndpointSnapshot
from motor.config.service_discovery import ServiceDiscoveryConfig, ServiceEndpoint
from motor.controller.api_client.coordinator_api_client import CoordinatorApiClient
from motor.controller.core.instance_manager import InstanceManager
from motor.controller.fault_tolerance.instance_circuit_breaker import InstanceCircuitBreaker
from motor.common.utils.singleton import ThreadSafeSingleton


@pytest.fixture
def event_pusher():
    """create EventPusher object fixture"""
    with patch("threading.Thread") as mock_thread_class:
        mock_thread = MagicMock()
        mock_thread_class.return_value = mock_thread

        # Create EventPusher instance (threads are created in __init__)
        config = ControllerConfig()
        return EventPusher(config)


@pytest.fixture
def mock_instance():
    """mock Instance fixture"""
    instance = Mock(spec=Instance)
    instance.job_name = "test_job"
    return instance


@pytest.fixture
def mock_http_client():
    """mock HTTP client fixture"""
    with patch("motor.controller.core.event_pusher.CoordinatorApiClient.send_instance_refresh") as mock_send_method:
        mock_send_method.return_value = True
        yield mock_send_method


def test_init(event_pusher):
    """init test case"""
    assert not event_pusher.is_coordinator_reset
    assert isinstance(event_pusher.event_queue, queue.Queue)
    assert event_pusher.instances == {}

    # check threads are None before start() is called
    assert event_pusher.event_consumer_thread is None
    assert event_pusher.heartbeat_detector_thread is None


def test_update_bypasses_serving_overlay_when_scale_down_is_disabled(event_pusher):
    config = ControllerConfig()
    config.fault_tolerance_config.enable_fault_tolerance = False
    config.fault_tolerance_config.enable_dp_scale_down = True
    event_pusher.update_config(config)
    instance = ReadOnlyInstance(Instance(job_name="baseline", model_name="model", id=100, role="decode"))

    with patch("motor.controller.core.event_pusher._get_serving_overlay") as get_overlay:
        event_pusher.update(instance, ObserverEvent.INSTANCE_READY)

    assert event_pusher.enable_dp_scale_down is False
    get_overlay.assert_not_called()
    event = event_pusher.event_queue.get_nowait()
    assert event.event_type == EventType.ADD
    assert event.instance.id == 100


@pytest.mark.parametrize("resume", [False, True])
def test_fast_recovery_enables_isolation_projection_without_scale_down(event_pusher, resume):
    config = ControllerConfig()
    config.fault_tolerance_config.enable_fault_tolerance = True
    config.fault_tolerance_config.enable_fast_recovery = True
    config.fault_tolerance_config.enable_dp_scale_down = False
    config.fault_tolerance_config.resume_requests_after_recovery = resume
    event_pusher.update_config(config)
    instance = ReadOnlyInstance(Instance(job_name="prefill", model_name="model", id=100, role="prefill"))
    with patch("motor.controller.core.event_pusher._get_serving_overlay") as overlay:
        overlay.return_value.project.return_value = None
        assert event_pusher._project_instance(instance) is None
        overlay.return_value.project.assert_called_once_with(instance)
        overlay.return_value.project_many.return_value = []
        event_pusher.instances["prefill"] = instance
        projected, _ = event_pusher._serving_snapshot()
        assert projected == []


def test_start():
    """test start method creates and starts threads"""
    with patch("threading.Thread") as mock_thread_class:
        mock_thread = MagicMock()
        mock_thread_class.return_value = mock_thread

        # Create EventPusher instance
        config = ControllerConfig()
        event_pusher = EventPusher(config)

        # Before start, threads should be None
        assert event_pusher.event_consumer_thread is None
        assert event_pusher.heartbeat_detector_thread is None

        # Call start
        event_pusher.start()

        # After start, threads should be created and started
        assert event_pusher.event_consumer_thread is not None
        assert event_pusher.heartbeat_detector_thread is not None
        assert event_pusher.event_consumer_thread.daemon
        assert event_pusher.heartbeat_detector_thread.daemon

        # Verify threads were started
        mock_thread.start.assert_called()
        assert mock_thread.start.call_count == 2


def test_event_consumer_add_event(event_pusher, mock_http_client):
    """test event consumer add event"""
    # add instances
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances["test_job"] = readonly_instance

    test_event = Event(event_type=EventType.ADD, instance=readonly_instance.to_instance())
    event_pusher.event_queue.put(test_event)
    # Put sentinel None to signal end of real events
    event_pusher.event_queue.put(None)

    # Save original get, then mock to drain the real queue and raise StopIteration
    _original_get = event_pusher.event_queue.get

    def mock_get(timeout=None):
        try:
            return _original_get(block=False)
        except queue.Empty:
            raise StopIteration

    with patch.object(event_pusher.event_queue, "get", side_effect=mock_get):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

        # check send_instance_refresh is called
        mock_http_client.assert_called_once()


def test_event_consumer_del_event(event_pusher, mock_http_client):
    """test event consumer del event"""
    # add instances
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances["test_job"] = readonly_instance

    test_event = Event(event_type=EventType.DEL, instance=readonly_instance.to_instance())
    event_pusher.event_queue.put(test_event)
    # Put sentinel None to signal end of real events
    event_pusher.event_queue.put(None)

    _original_get = event_pusher.event_queue.get

    def mock_get(timeout=None):
        try:
            return _original_get(block=False)
        except queue.Empty:
            raise StopIteration

    with patch.object(event_pusher.event_queue, "get", side_effect=mock_get):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

        # check send_instance_refresh is called
        mock_http_client.assert_called_once()


def test_event_consumer_set_event(event_pusher, mock_http_client):
    """test event consumer set event"""
    # add multi instance - ensure we have both prefill and decode instances
    for i in range(2):
        # Add prefill instance
        job_name = "test_prefill_job" + str(i)
        test_instance = Instance(job_name=job_name, model_name="test_model", id=i, role="prefill")
        readonly_instance = ReadOnlyInstance(test_instance)
        event_pusher.instances[job_name] = readonly_instance

        # Add decode instance
        job_name = "test_decode_job" + str(i)
        test_instance = Instance(job_name=job_name, model_name="test_model", id=i + 10, role="decode")
        readonly_instance = ReadOnlyInstance(test_instance)
        event_pusher.instances[job_name] = readonly_instance

    test_event = Event(event_type=EventType.SET, instance=None)

    event_pusher.event_queue.put(test_event)
    event_pusher.event_queue.put(None)

    _original_get = event_pusher.event_queue.get

    def mock_get(timeout=None):
        try:
            return _original_get(block=False)
        except queue.Empty:
            raise StopIteration

    with patch.object(event_pusher.event_queue, "get", side_effect=mock_get):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

        # check send_instance_refresh is called
        mock_http_client.assert_called_once()


def test_event_consumer_set_projects_scaled_down_view_without_mutating_source(event_pusher, mock_http_client):
    event_pusher.enable_dp_scale_down = True
    test_instance = Instance(job_name="test_decode_job", model_name="test_model", id=20, role="decode")
    test_instance.add_endpoints(
        "192.0.2.1",
        {0: Endpoint(id=0, ip="192.0.2.1", business_port="8000")},
    )
    test_instance.add_endpoints(
        "192.0.2.2",
        {1: Endpoint(id=1, ip="192.0.2.2", business_port="8000")},
    )
    event_pusher.instances[test_instance.job_name] = ReadOnlyInstance(test_instance)
    get_ft_runtime_store().put(
        FtRuntime(
            instance_id=20,
            phase=FtPhase.SCALED_DOWN_RUNNING,
            dead_committed=[1],
            serving_published=False,
            last_error="ServingOverlay publication pending",
        )
    )

    try:
        with patch.object(
            event_pusher.event_queue,
            "get",
            side_effect=[Event(event_type=EventType.SET, instance=None), StopIteration],
        ):
            with (
                patch(
                    "motor.controller.core.instance_manager.InstanceManager.get_instance",
                    return_value=ReadOnlyInstance(test_instance),
                ),
                pytest.raises(StopIteration),
            ):
                event_pusher._event_consumer()

        event_msg = mock_http_client.call_args.args[0]
        assert event_msg.event == EventType.SET
        assert [endpoint.id for endpoint in event_msg.instances[0].get_all_endpoints(True)] == [0]
        assert sorted(endpoint.id for endpoint in test_instance.get_all_endpoints(True)) == [0, 1]
        runtime = get_ft_runtime_store().get(20)
        assert runtime["serving_published"] is True
        assert runtime["can_serve"] is True
        assert runtime["last_error"] is None
    finally:
        get_ft_runtime_store().clear()


def test_event_consumer_set_during_warmup_publishes_survivor_ranks_only(event_pusher, mock_http_client):
    """A full SET while scale-up is warming must not advertise joiner ranks.

    Heartbeat maps engine READY to EndpointStatus.NORMAL before FT is healthy,
    so the filter is the survivor rank list, not endpoint status.
    """
    event_pusher.enable_dp_scale_down = True
    test_instance = Instance(job_name="test_decode_job", model_name="test_model", id=11, role="decode")
    test_instance.add_endpoints(
        "10.0.0.2",
        {
            0: Endpoint(id=0, ip="10.0.0.2", business_port="8000", status=EndpointStatus.NORMAL),
            1: Endpoint(id=1, ip="10.0.0.2", business_port="8002", status=EndpointStatus.NORMAL),
        },
    )
    test_instance.add_endpoints(
        "10.0.0.3",
        {
            2: Endpoint(id=2, ip="10.0.0.3", business_port="18000", status=EndpointStatus.NORMAL),
            3: Endpoint(id=3, ip="10.0.0.3", business_port="18002", status=EndpointStatus.NORMAL),
        },
    )
    event_pusher.instances[test_instance.job_name] = ReadOnlyInstance(test_instance)
    get_ft_runtime_store().put(
        FtRuntime(
            instance_id=11,
            phase=FtPhase.WARMING_UP,
            original_dp_ranks=[0, 1, 2, 3],
            serving_dp_ranks=[0, 1],
            dead_committed=[],
        )
    )

    try:
        with patch.object(
            event_pusher.event_queue,
            "get",
            side_effect=[Event(event_type=EventType.SET, instance=None), StopIteration],
        ):
            with pytest.raises(StopIteration):
                event_pusher._event_consumer()

        event_msg = mock_http_client.call_args.args[0]
        assert event_msg.event == EventType.SET
        published = event_msg.instances[0]
        assert sorted(endpoint.id for endpoint in published.get_all_endpoints(True)) == [0, 1]
        assert list(published.endpoints) == ["10.0.0.2"]
        assert sorted(endpoint.id for endpoint in test_instance.get_all_endpoints(True)) == [0, 1, 2, 3]
    finally:
        get_ft_runtime_store().clear()


def test_event_consumer_set_event_missing_decode(event_pusher, mock_http_client):
    """test event consumer set event is skipped when missing decode instance"""
    # add only prefill instances
    for i in range(2):
        job_name = "test_prefill_job" + str(i)
        test_instance = Instance(job_name=job_name, model_name="test_model", id=i, role="prefill")
        readonly_instance = ReadOnlyInstance(test_instance)
        event_pusher.instances[job_name] = readonly_instance

    test_event = Event(event_type=EventType.SET, instance=None)

    event_pusher.event_queue.put(test_event)
    event_pusher.event_queue.put(None)

    _original_get = event_pusher.event_queue.get

    def mock_get(timeout=None):
        try:
            return _original_get(block=False)
        except queue.Empty:
            raise StopIteration

    with patch.object(event_pusher.event_queue, "get", side_effect=mock_get):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

        # check send_instance_refresh is called even missing decode instance
        mock_http_client.assert_called()


@pytest.mark.parametrize("event_type", [EventType.ADD, EventType.DEL, EventType.PAUSE, EventType.RESUME])
def test_event_consumer_failed_incremental_event_queues_set(event_pusher, mock_http_client, event_type):
    """A failed incremental refresh must trigger one full-state reconciliation."""
    mock_http_client.return_value = False
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances["test_job"] = readonly_instance
    test_event = Event(event_type=event_type, instance=readonly_instance.to_instance())

    with patch.object(event_pusher.event_queue, "get", side_effect=[test_event, StopIteration]):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

    mock_http_client.assert_called_once()
    reconciliation = event_pusher.event_queue.get_nowait()
    assert reconciliation.event_type == EventType.SET
    assert reconciliation.instance is None
    assert event_pusher.event_queue.empty()


def test_event_consumer_failed_set_does_not_mark_synced_or_loop(event_pusher, mock_http_client):
    """A failed SET stays eligible for later reconciliation without recursively requeueing itself."""
    mock_http_client.return_value = False
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    event_pusher.instances["test_job"] = ReadOnlyInstance(test_instance)
    test_event = Event(event_type=EventType.SET, instance=None)

    with patch.object(event_pusher.event_queue, "get", side_effect=[test_event, StopIteration]):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

    mock_http_client.assert_called_once()
    assert event_pusher._last_sent_fingerprint is None
    assert event_pusher.event_queue.empty()


def test_event_consumer_coalesces_consecutive_failed_incremental_events(event_pusher, mock_http_client):
    """Consecutive incremental failures must share one pending SET reconciliation."""
    mock_http_client.return_value = False
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    events = [
        Event(event_type=EventType.ADD, instance=readonly_instance.to_instance()),
        Event(event_type=EventType.DEL, instance=readonly_instance.to_instance()),
    ]

    with patch.object(event_pusher.event_queue, "get", side_effect=[*events, StopIteration]):
        try:
            event_pusher._event_consumer()
        except StopIteration:
            pass

    assert mock_http_client.call_count == 2
    reconciliation = event_pusher.event_queue.get_nowait()
    assert reconciliation.event_type == EventType.SET
    assert event_pusher.event_queue.empty()


def test_heartbeat_detector_normal(event_pusher):
    """test heartbeat detector"""
    # Mock CoordinatorApiClient.query_status to return successful response
    with patch("motor.controller.core.event_pusher.CoordinatorApiClient.query_status") as mock_query_status:
        mock_query_status.return_value = {"ready": True}

        # mock reset flag，重置为 True 时应发送一次 SET 事件并清零标志
        event_pusher.is_coordinator_reset = True

        # set loop count
        call_count = 0

        def mock_wait(timeout=None):
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                raise StopIteration

        with patch.object(event_pusher.work_condition, "wait", side_effect=mock_wait):
            try:
                event_pusher._coordinator_heartbeat_detector()
            except StopIteration:
                pass

            # check reset flag
            assert not event_pusher.is_coordinator_reset
            # 当检测到重置时，应推送一次 SET 事件
            assert not event_pusher.event_queue.empty()
            evt = event_pusher.event_queue.get()
            assert evt.event_type == EventType.SET
            assert evt.instance is None


def test_heartbeat_detector_failure(event_pusher):
    """test heartbeat detector failure"""
    # Mock CoordinatorApiClient.query_status to raise exception after first success
    call_count = 0

    def mock_query_status(params: dict = None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First call succeeds to establish connection
            event_pusher.is_first_heartbeat_success = True
            return {"ready": True}
        else:
            # Subsequent calls fail
            raise RuntimeError("Connection failed")

    with patch(
        "motor.controller.core.event_pusher.CoordinatorApiClient.query_status",
        side_effect=mock_query_status,
    ):
        sleep_count = 0

        def mock_wait(timeout=None):
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count >= 5:  # Run enough iterations to trigger reset detection
                raise StopIteration

        with patch("motor.controller.core.event_pusher.logger") as mock_logger:
            with patch.object(event_pusher.work_condition, "wait", side_effect=mock_wait):
                try:
                    event_pusher._coordinator_heartbeat_detector()
                except StopIteration:
                    pass

                # Check that coordinator reset detection was triggered at least once
                assert mock_logger.warning.call_count >= 1
                # Check that the warning message indicates restart detection
                warning_calls = [
                    call
                    for call in mock_logger.warning.call_args_list
                    if "Coordinator heartbeat lost. Possible restart detected" in str(call)
                ]
                assert len(warning_calls) >= 1


def test_heartbeat_detector_ready_false_not_repeated(event_pusher):
    """SET event should only fire once when ready=False persists across iterations."""
    ready_values = [
        {"ready": True},  # iteration 1: normal
        {"ready": False},  # iteration 2: transition → SET triggered
        {"ready": False},  # iteration 3: still not ready → no SET
        {"ready": False},  # iteration 4: still not ready → no SET
        {"ready": True},  # iteration 5: ready again → flag reset
        {"ready": False},  # iteration 6: transition again → SET triggered
    ]
    call_count = 0

    def mock_query_status(params: dict = None):
        nonlocal call_count
        if call_count < len(ready_values):
            val = ready_values[call_count]
        else:
            raise StopIteration
        call_count += 1
        return val

    with patch(
        "motor.controller.core.event_pusher.CoordinatorApiClient.query_status",
        side_effect=mock_query_status,
    ):
        iter_count = 0

        def mock_wait(timeout=None):
            nonlocal iter_count
            iter_count += 1
            if iter_count > len(ready_values):
                raise StopIteration

        with patch.object(event_pusher.work_condition, "wait", side_effect=mock_wait):
            try:
                event_pusher._coordinator_heartbeat_detector()
            except StopIteration:
                pass

    # Collect all SET events from the queue
    set_events = []
    while not event_pusher.event_queue.empty():
        evt = event_pusher.event_queue.get()
        if evt.event_type == EventType.SET:
            set_events.append(evt)

    # Should have exactly 2 SET events (iteration 2 and iteration 6), not 4
    assert len(set_events) == 2, f"Expected 2 SET events (one per ready transition), got {len(set_events)}"


def test_update_add_instance(event_pusher):
    """test update add instance"""
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_READY)

    # Verify that the instance was added to the dictionary
    assert readonly_instance.job_name in event_pusher.instances
    assert event_pusher.instances[readonly_instance.job_name] == readonly_instance

    # Verify that the event has been placed in the queue
    assert not event_pusher.event_queue.empty()
    event = event_pusher.event_queue.get()
    assert event.event_type == EventType.ADD
    assert event.instance.job_name == readonly_instance.job_name


def test_update_remove_instance(event_pusher):
    """test update remove instance"""
    test_instance = Instance(job_name="test_job", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances[readonly_instance.job_name] = readonly_instance

    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_REMOVED)

    # INSTANCE_REMOVED 应作为 DEL 事件通知 Coordinator 清理 paused_pool
    assert not event_pusher.event_queue.empty()
    event = event_pusher.event_queue.get()
    assert event.event_type == EventType.DEL
    assert event.instance.job_name == readonly_instance.job_name
    assert readonly_instance.job_name not in event_pusher.instances
    assert event_pusher._serving_snapshot()[0] == []


def test_update_remove_skips_del_for_superseded_instance(event_pusher):
    """Heartbeat timeout of an old id must not DEL after a newer READY instance exists."""
    live = ReadOnlyInstance(Instance(job_name="test_job", model_name="test_model", id=5, role="decode"))
    stale = ReadOnlyInstance(Instance(job_name="test_job", model_name="test_model", id=2, role="decode"))
    event_pusher.instances[live.job_name] = live

    event_pusher.update(stale, ObserverEvent.INSTANCE_REMOVED)

    assert event_pusher.event_queue.empty()
    assert event_pusher.instances[live.job_name].id == live.id
    assert [instance.id for instance in event_pusher._serving_snapshot()[0]] == [live.id]


def test_update_seperated_instance(event_pusher):
    """test update seperated instance"""
    test_instance = Instance(job_name="test_job_seperated", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances[readonly_instance.job_name] = readonly_instance

    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_SEPARATED)

    # Verify that the event has been placed in the queue
    assert not event_pusher.event_queue.empty()
    event = event_pusher.event_queue.get()
    # INSTANCE_SEPARATED 应作为 DEL 事件通知
    assert event.event_type == EventType.DEL
    assert event.instance.job_name == readonly_instance.job_name


def test_update_seperated_instance_recovery(event_pusher):
    """test update seperated instance recovery"""
    test_instance = Instance(job_name="test_job_recovery", model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances[readonly_instance.job_name] = readonly_instance

    # First separate the instance
    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_SEPARATED)
    # Clear the queue
    while not event_pusher.event_queue.empty():
        event_pusher.event_queue.get()

    # Then recover the instance
    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_READY)

    # Verify that the recovery event has been placed in the queue
    assert not event_pusher.event_queue.empty()
    event = event_pusher.event_queue.get()
    assert event.event_type == EventType.ADD
    assert event.instance.job_name == readonly_instance.job_name


def test_update_deep_copy_instance(event_pusher):
    """test that update method performs deep copy of instance for data consistency"""
    # Create a test instance with some data
    original_job_name = "original_job"
    original_model_name = "original_model"
    test_instance = Instance(job_name=original_job_name, model_name=original_model_name, id=1, role="prefill")

    # Add some test data
    from motor.common.resources.instance import NodeManagerInfo

    test_instance.node_managers.append(NodeManagerInfo(pod_ip="192.168.1.1", host_ip="10.0.0.1", port="8080"))

    # Wrap in ReadOnlyInstance
    readonly_instance = ReadOnlyInstance(test_instance)

    # Call update method (this should perform deep copy)
    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_READY)

    # Get the event from queue
    assert not event_pusher.event_queue.empty()
    event = event_pusher.event_queue.get()
    assert event.event_type == EventType.ADD

    # Verify the event instance is a deep copy by checking it's not the same object
    assert event.instance is not readonly_instance
    assert event.instance.job_name == original_job_name
    assert event.instance.model_name == original_model_name

    # Verify nested objects are also deep copied
    assert event.instance.node_managers is not test_instance.node_managers
    assert len(event.instance.node_managers) == len(test_instance.node_managers)
    assert event.instance.node_managers[0].pod_ip == test_instance.node_managers[0].pod_ip

    # Modify the original instance after the event was created (through the underlying instance)
    test_instance.job_name = "modified_job"
    test_instance.model_name = "modified_model"
    test_instance.node_managers[0].pod_ip = "192.168.1.2"

    # Verify that the event instance is unaffected by the modifications
    assert event.instance.job_name == original_job_name
    assert event.instance.model_name == original_model_name
    assert event.instance.node_managers[0].pod_ip == "192.168.1.1"

    # Verify that the instance in the internal dictionary is still the original reference
    assert event_pusher.instances[original_job_name] is readonly_instance


def test_update_deep_copy_seperated_instance(event_pusher):
    """test that update method performs deep copy for seperated instance events"""

    # Create and add a test instance
    original_job_name = "seperated_job"
    test_instance = Instance(job_name=original_job_name, model_name="test_model", id=1, role="prefill")
    readonly_instance = ReadOnlyInstance(test_instance)
    event_pusher.instances[readonly_instance.job_name] = readonly_instance

    # Call update method for seperated event (this should perform deep copy)
    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_SEPARATED)

    # Get the event from queue
    assert not event_pusher.event_queue.empty()
    event = event_pusher.event_queue.get()
    assert event.event_type == EventType.DEL

    # Verify the event instance is a deep copy
    assert event.instance is not readonly_instance
    assert event.instance.job_name == original_job_name

    # Modify the original instance after the event was created
    test_instance.job_name = "modified_seperated_job"

    # Verify that the event instance is unaffected
    assert event.instance.job_name == original_job_name


def test_update_seperated_instance_initial_stage_abnormal(event_pusher):
    """test update seperated instance when instance abnormal in initial stage"""
    test_instance = Instance(
        job_name="test_job_initial_abnormal",
        model_name="test_model",
        id=1,
        role="prefill",
    )
    readonly_instance = ReadOnlyInstance(test_instance)
    # Intentionally do not add the instance to event_pusher.instances
    # dict to simulate abnormal instance in initial stage

    event_pusher.update(readonly_instance, ObserverEvent.INSTANCE_SEPARATED)

    # When instance abnormal in initial stage, the event should be
    # ignored and no event should be pushed to the queue
    assert event_pusher.event_queue.empty()
    # Verify that the instance was not added to the dictionary
    assert readonly_instance.job_name not in event_pusher.instances


def test_update_config():
    """Test update_config method updates configuration"""
    with patch("threading.Thread") as mock_thread_class:
        mock_thread = MagicMock()
        mock_thread_class.return_value = mock_thread

        # Create EventPusher instance
        config = ControllerConfig()
        event_pusher = EventPusher(config)

        # Store original config field
        original_coordinator_heartbeat_interval = event_pusher.coordinator_heartbeat_interval

        # Create new config with different event settings
        new_config = ControllerConfig()
        new_config.event_config.coordinator_heartbeat_interval = 20.0

        # Update config
        event_pusher.update_config(new_config)

        # Verify config was updated
        assert event_pusher.coordinator_heartbeat_interval == 20.0
        assert event_pusher.coordinator_heartbeat_interval != original_coordinator_heartbeat_interval


def test_publication_ack_does_not_complete_new_recovery_owner(event_pusher):
    config = ControllerConfig()
    config.fault_tolerance_config.enable_dp_scale_down = True
    event_pusher.update_config(config)
    instance = Instance(job_name="owner-race", model_name="model", id=7002, role="decode")
    instance.add_endpoints("192.0.2.1", {0: Endpoint(id=0, ip="192.0.2.1", business_port="8000")})
    store = get_ft_runtime_store()
    store.clear()
    store.transition(instance.id, recovery_id="old", phase=FtPhase.SCALED_DOWN_RUNNING, serving_published=False)
    event_pusher.event_queue.put(Event(EventType.ADD, instance))

    def send(_event):
        store.transition(instance.id, recovery_id="new", serving_published=False)
        event_pusher.stop_event.set()
        return True

    try:
        with patch("motor.controller.core.event_pusher.CoordinatorApiClient.send_instance_refresh", side_effect=send):
            event_pusher._event_consumer()
        assert store.get(instance.id)["serving_published"] is False
        assert store.get(instance.id)["recovery_id"] == "new"
    finally:
        store.clear()


def test_queued_add_is_rechecked_after_recovery_withdraws_instance(event_pusher):
    config = ControllerConfig()
    config.fault_tolerance_config.enable_dp_scale_down = True
    event_pusher.update_config(config)
    instance = Instance(job_name="queued-before-fault", model_name="model", id=7003, role="decode")
    store = get_ft_runtime_store()
    store.clear()
    store.transition(instance.id, phase=FtPhase.WAITING_ENGINE_FAULT)

    def queued(*args, **kwargs):
        event_pusher.stop_event.set()
        return Event(EventType.ADD, instance)

    try:
        with (
            patch.object(event_pusher.event_queue, "get", side_effect=queued),
            patch("motor.controller.core.event_pusher.CoordinatorApiClient.send_instance_refresh") as send,
        ):
            event_pusher._event_consumer()
        send.assert_not_called()
    finally:
        store.clear()


@pytest.mark.parametrize("completed_runtime", [False, True])
def test_engine_abnormal_pause_keeps_roster_and_request_endpoint(event_pusher, completed_runtime, request):
    config = ControllerConfig()
    config.fault_tolerance_config.enable_fast_recovery = True
    event_pusher.update_config(config)
    instance = Instance(job_name="pause-before-ft", model_name="model", id=991, role="decode", recovery_paused=True)
    if completed_runtime:
        store = get_ft_runtime_store()
        store.transition(instance.id, stage="completed", recovery_paused=False)
        request.addfinalizer(lambda: store.remove(instance.id))
    endpoint = Endpoint(id=0, ip="10.0.0.1", business_port="8000", status=EndpointStatus.NORMAL)
    instance.add_endpoints(endpoint.ip, {0: endpoint})
    readonly = ReadOnlyInstance(instance)
    event_pusher.instances[instance.job_name] = readonly
    event_pusher.update(readonly, ObserverEvent.INSTANCE_SEPARATED)
    event = event_pusher.event_queue.get_nowait()
    assert event.event_type == EventType.ADD
    assert event.instance.recovery_paused
    assert instance.job_name in event_pusher.instances
    assert event.instance.get_all_endpoints()[0].business_port == "8000"

    event_pusher.update(readonly, ObserverEvent.INSTANCE_REMOVED)
    assert event_pusher.event_queue.get_nowait().event_type == EventType.DEL
    assert instance.job_name not in event_pusher.instances
    assert event_pusher._serving_snapshot()[0] == []


@pytest.mark.parametrize("outcomes", [(True, False, False), (True, None, None)])
def test_probe_cache_keeps_existing_heartbeat_recovery(event_pusher, monkeypatch, outcomes):
    """Cached unready or unavailable targets drive the original one-SET recovery."""
    endpoint = ServiceEndpoint("192.0.2.11", {"management": 1026})
    monitor = MagicMock()
    monitor.select.side_effect = [
        EndpointSnapshot(endpoint, "management", ready=value)
        if value is not None
        else DiscoveryUnavailable("No available Coordinator")
        for value in outcomes
    ]
    monkeypatch.setattr(CoordinatorApiClient, "_monitor", monitor)
    monkeypatch.setattr(
        CoordinatorApiClient,
        "discovery_config",
        ServiceDiscoveryConfig(endpoints={"coordinator": (endpoint,)}),
    )
    event_pusher._set_sync_interval = 0
    with (
        patch.object(event_pusher.work_condition, "wait", side_effect=[None, None, StopIteration]),
        patch("motor.controller.api_client.coordinator_api_client.SafeHTTPSClient") as http,
        pytest.raises(StopIteration),
    ):
        event_pusher._coordinator_heartbeat_detector()
    http.assert_not_called()
    assert event_pusher.event_queue.get_nowait().event_type == EventType.SET
    assert event_pusher.event_queue.empty()
    assert event_pusher._resync_after_hb_loss is (outcomes[-1] is None)


def test_event_pusher_publishes_circuit_break_and_release(event_pusher) -> None:
    config = ControllerConfig()
    config.fault_tolerance_config.instance_circuit_breaker_window = 15
    target = Instance(job_name="union-a", model_name="model", id=200, role="union", status=InsStatus.ACTIVE)
    peer = Instance(job_name="union-b", model_name="model", id=201, role="union", status=InsStatus.ACTIVE)
    peer.add_endpoints("127.0.0.1", {0: Endpoint(id=0, ip="127.0.0.1", business_port="8080")})
    event_pusher.instances[target.job_name] = ReadOnlyInstance(target)

    with (
        patch.dict(ThreadSafeSingleton._instances),
        patch.object(InstanceManager, "get_instances", return_value=[ReadOnlyInstance(peer)]),
        patch.object(CoordinatorApiClient, "_instance_refresh_filter", None),
        patch.object(CoordinatorApiClient, "_generate_client_args", return_value={"address": "localhost"}),
        patch("motor.controller.api_client.coordinator_api_client._instance_refresh_hosts", return_value=[None]),
        patch("motor.controller.api_client.coordinator_api_client.SafeHTTPSClient") as client,
    ):
        ThreadSafeSingleton._instances.pop(InstanceCircuitBreaker, None)
        breaker = InstanceCircuitBreaker(config)
        breaker.attach(event_pusher.push_event)
        CoordinatorApiClient.register_instance_refresh_filter(breaker.apply_circuit_breaks_to_refresh_event)
        post = client.return_value.__enter__.return_value.post

        breaker.record_instance_start(target)
        breaker.record_instance_start(target)
        for paused in (True, False):
            event = event_pusher.event_queue.get_nowait()
            with patch.object(event_pusher.event_queue, "get", side_effect=[event, StopIteration]):
                with pytest.raises(StopIteration):
                    event_pusher._event_consumer()
            assert post.call_args.kwargs["data"]["instances"][0]["recovery_paused"] is paused
            if paused:
                config.fault_tolerance_config.instance_circuit_breaker_window = 0
                breaker.update_config(config)
