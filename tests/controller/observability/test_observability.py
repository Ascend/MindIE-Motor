# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from unittest.mock import MagicMock, patch
import pytest

from motor.common.alarm.record import Record
from motor.common.utils.singleton import ThreadSafeSingleton
from motor.config.controller import ControllerConfig
from motor.controller.observability.alarm.alarm_store import AlarmStore
from motor.controller.observability.observability import Observability


_FULL_METRICS = "# HELP test_metric Test metric\n# TYPE test_metric gauge\ntest_metric 1.0\n"


def _cleanup_singletons():
    """Clean up singleton instances to ensure test isolation."""
    singletons_to_cleanup = [Observability, AlarmStore]
    for singleton_cls in singletons_to_cleanup:
        if singleton_cls in ThreadSafeSingleton._instances:
            try:
                instance = ThreadSafeSingleton._instances[singleton_cls]
                if hasattr(instance, "stop"):
                    instance.stop()
            except Exception:
                pass
            del ThreadSafeSingleton._instances[singleton_cls]


@pytest.fixture(autouse=True)
def cleanup_singletons():
    """Auto cleanup singletons before and after each test."""
    _cleanup_singletons()
    yield
    _cleanup_singletons()


@pytest.fixture
def observability():
    config = ControllerConfig()
    return Observability(config)


def _make_record() -> Record:
    return Record(alarm_id="ORCH_ALARM", alarm_name="orch", additional_information="info")


# ---------------------------------------------------------------------------
# Orchestration: init / lifecycle
# ---------------------------------------------------------------------------


def test_singleton_returns_same_instance():
    first = Observability(ControllerConfig())
    second = Observability(ControllerConfig())
    assert first is second


def test_init_wires_alarm_store(observability):
    assert isinstance(observability.alarm_store, AlarmStore)
    assert isinstance(observability.config, ControllerConfig)


def test_init_uses_default_config_when_omitted():
    observability = Observability()
    assert isinstance(observability.config, ControllerConfig)


@patch("motor.controller.observability.observability.logger")
def test_start_logs_info(mock_logger, observability):
    observability.start()
    mock_logger.info.assert_called_once_with("Starting observability...")


@patch("motor.controller.observability.observability.logger")
def test_stop_logs_info(mock_logger, observability):
    observability.stop()
    mock_logger.info.assert_called_once_with("Stopping observability...")


# ---------------------------------------------------------------------------
# Orchestration: alarm delegation
# ---------------------------------------------------------------------------


def test_add_alarm_delegates_to_alarm_store(observability):
    record = _make_record()
    observability.alarm_store.add_alarms = MagicMock(return_value=True)

    assert observability.add_alarm(record) is True
    observability.alarm_store.add_alarms.assert_called_once_with([record])


def test_add_alarms_delegates_multiple_records_to_alarm_store(observability):
    records = [_make_record(), _make_record()]
    observability.alarm_store.add_alarms = MagicMock(return_value=True)

    assert observability.add_alarms(records) is True
    observability.alarm_store.add_alarms.assert_called_once_with(records)


def test_add_alarm_returns_false_when_store_rejects(observability):
    record = _make_record()
    observability.alarm_store.add_alarms = MagicMock(return_value=False)

    assert observability.add_alarm(record) is False


def test_add_alarm_returns_false_on_store_exception(observability):
    record = _make_record()
    observability.alarm_store.add_alarms = MagicMock(side_effect=RuntimeError("store failed"))

    assert observability.add_alarm(record) is False


def test_get_alarms_delegates_to_alarm_store(observability):
    expected = [[{"alarmId": "ORCH_ALARM"}]]
    observability.alarm_store.get_alarms = MagicMock(return_value=expected)

    assert observability.get_alarms("np1") == expected
    observability.alarm_store.get_alarms.assert_called_once_with("np1")


def test_get_alarms_returns_empty_list_on_store_exception(observability):
    observability.alarm_store.get_alarms = MagicMock(side_effect=RuntimeError("read failed"))

    assert observability.get_alarms("np1") == []


# ---------------------------------------------------------------------------
# Tests for get_metrics (internal API, not exposed via HTTP)
# ---------------------------------------------------------------------------


@patch("motor.controller.observability.observability.CoordinatorApiClient.get_metrics")
def test_get_metrics_full_default(mock_get_metrics, observability):
    mock_get_metrics.return_value = _FULL_METRICS
    result = observability.get_metrics()
    assert result == _FULL_METRICS
    mock_get_metrics.assert_called_once_with(metrics_type="full", role=None)


@patch("motor.controller.observability.observability.CoordinatorApiClient.get_metrics")
def test_get_metrics_api_returns_none(mock_get_metrics, observability):
    mock_get_metrics.return_value = None
    result = observability.get_metrics()
    assert result == ""


@patch("motor.controller.observability.observability.CoordinatorApiClient.get_metrics")
def test_get_metrics_exception(mock_get_metrics, observability):
    mock_get_metrics.side_effect = RuntimeError("boom")
    result = observability.get_metrics()
    assert result == ""


@patch("motor.controller.observability.observability.CoordinatorApiClient.get_metrics")
def test_get_metrics_with_role_filter(mock_get_metrics, observability):
    mock_get_metrics.return_value = _FULL_METRICS
    result = observability.get_metrics(metrics_type="role", role="prefill")
    assert result == _FULL_METRICS
    mock_get_metrics.assert_called_once_with(metrics_type="role", role="prefill")
