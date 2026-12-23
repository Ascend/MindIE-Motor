# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Exercise StandbyManager role transitions without an etcd service."""

import threading
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec

import pytest

from motor.common.standby import standby_manager
from motor.common.standby.standby_manager import (
    CONTROLLER_REPORT_EVENT_KEY,
    COORDINATOR_REPORT_EVENT_KEY,
    StandbyManager,
    StandbyRole,
)
from motor.config.etcd import EtcdConfig
from motor.config.standby import StandbyConfig


@pytest.fixture(autouse=True)
def reset_standby_singleton() -> Iterator[None]:
    StandbyManager.reset_instance()
    yield
    StandbyManager.reset_instance()


@pytest.fixture
def config() -> SimpleNamespace:
    return SimpleNamespace(
        etcd_config=EtcdConfig(),
        etcd_tls_config=None,
        standby_config=StandbyConfig(master_lock_key="/test/master_lock"),
    )


@pytest.fixture
def etcd_client_class(monkeypatch: pytest.MonkeyPatch) -> Mock:
    client_class = create_autospec(standby_manager.EtcdClient, spec_set=True)
    monkeypatch.setattr(standby_manager, "EtcdClient", client_class)
    return client_class


def run_loop(manager: StandbyManager, monkeypatch: pytest.MonkeyPatch, cycles: int) -> None:
    """Stop after the requested polls in scenarios without internal retry sleeps."""

    def sleep(_seconds: float) -> None:
        nonlocal cycles
        cycles -= 1
        if cycles == 0:
            manager.stop_event.set()

    with monkeypatch.context() as patch:
        patch.setattr(standby_manager.time, "sleep", sleep)
        manager._master_standby_loop()


def test_singleton_requires_config_and_can_be_reset(config: SimpleNamespace, etcd_client_class: Mock) -> None:
    assert not StandbyManager.is_initialized()
    with pytest.raises(ValueError, match="config must be provided for first initialization"):
        StandbyManager()

    assert not StandbyManager.is_initialized()
    first_manager = StandbyManager(config)
    assert StandbyManager.is_initialized()
    assert StandbyManager() is first_manager
    assert not first_manager.is_master()
    etcd_client_class.assert_called_once_with(etcd_config=config.etcd_config, tls_config=config.etcd_tls_config)

    StandbyManager.reset_instance()
    assert not StandbyManager.is_initialized()
    assert StandbyManager(config) is not first_manager
    assert StandbyManager.is_initialized()
    assert etcd_client_class.call_count == 2


def test_start_and_stop_manage_worker_and_callbacks(
    config: SimpleNamespace, etcd_client_class: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Mock(spec=threading.Thread)
    worker.is_alive.side_effect = [True, False]
    monkeypatch.setattr(
        standby_manager,
        "threading",
        SimpleNamespace(Thread=Mock(return_value=worker), Lock=threading.Lock, Event=threading.Event),
    )
    manager = StandbyManager(config)
    manager.stop_event.set()
    callbacks = Mock()
    manager.start(
        callbacks.master, callbacks.standby, on_lock_unhealthy=callbacks.unhealthy, on_lock_healthy=callbacks.healthy
    )
    manager.start(Mock(), Mock())

    worker.start.assert_called_once_with()
    assert manager.is_running
    assert not manager.stop_event.is_set()
    assert manager.on_become_master is callbacks.master
    assert manager.on_become_standby is callbacks.standby

    manager.stop()
    manager.stop()

    worker.join.assert_called_once_with(timeout=30)
    etcd_client_class.return_value.close.assert_called_once_with()
    assert not manager.is_running
    assert manager.stop_event.is_set()
    assert manager.on_become_master is None
    assert manager.on_become_standby is None
    assert manager.on_lock_unhealthy is None
    assert manager.on_lock_healthy is None


@pytest.mark.parametrize(
    ("report_event_key", "should_report_event"),
    [(CONTROLLER_REPORT_EVENT_KEY, False), (COORDINATOR_REPORT_EVENT_KEY, True)],
)
def test_promotion_reports_event_and_releases_lock_on_exit(
    config: SimpleNamespace,
    etcd_client_class: Mock,
    monkeypatch: pytest.MonkeyPatch,
    report_event_key: str,
    should_report_event: bool,
) -> None:
    manager = StandbyManager(config)
    manager.report_event_key = report_event_key
    etcd = etcd_client_class.return_value
    etcd.acquire_lock.return_value = "lease"
    etcd.get_bool.return_value = should_report_event
    manager.on_become_master = Mock()

    run_loop(manager, monkeypatch, cycles=1)

    manager.on_become_master.assert_called_once_with(should_report_event)
    etcd.set_bool.assert_called_once_with(key=report_event_key, value=True)
    etcd.release_lock.assert_called_once_with(config.standby_config.master_lock_key)
    assert manager.has_set_role
    assert not manager.is_master()


def test_contended_lock_then_lease_loss_and_reacquisition(
    config: SimpleNamespace,
    etcd_client_class: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = StandbyManager(config)
    etcd = etcd_client_class.return_value
    etcd.acquire_lock.side_effect = [None, "first-lease", "second-lease"]
    etcd.get_bool.side_effect = [False, True]
    monkeypatch.setattr(manager, "_renew_master_lock", Mock(return_value=False))
    changes = Mock()
    manager.on_become_master = lambda report: changes.master(manager.is_master(), report)
    manager.on_become_standby = lambda: changes.standby(manager.is_master())

    run_loop(manager, monkeypatch, cycles=3)

    assert changes.mock_calls == [
        call.master(True, False),
        call.standby(False),
        call.master(True, True),
    ]
    assert etcd.acquire_lock.call_count == 3
    etcd.release_lock.assert_called_once_with(config.standby_config.master_lock_key)
    assert not manager.is_master()


@pytest.mark.parametrize(("lock_ttl", "renew_attempts"), [(8, 2), (15, 3)], ids=["short_ttl", "default_ttl"])
def test_renew_master_lock_exhausts_ttl_retry_budget(
    config: SimpleNamespace,
    etcd_client_class: Mock,
    monkeypatch: pytest.MonkeyPatch,
    lock_ttl: int,
    renew_attempts: int,
) -> None:
    config.standby_config.master_lock_ttl = lock_ttl
    manager = StandbyManager(config)
    manager.set_role(StandbyRole.MASTER)
    etcd = etcd_client_class.return_value
    etcd.renew_lease.return_value = False
    manager.on_lock_unhealthy = Mock()

    with monkeypatch.context() as patch:
        patch.setattr(standby_manager.time, "sleep", Mock())
        assert not manager._renew_master_lock()

    assert etcd.renew_lease.call_count == renew_attempts
    manager.on_lock_unhealthy.assert_called_once_with()


def test_transient_renewal_exception_restores_health_without_demotion(
    config: SimpleNamespace, etcd_client_class: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = StandbyManager(config)
    manager.set_role(StandbyRole.MASTER)
    etcd = etcd_client_class.return_value
    etcd.renew_lease.side_effect = [RuntimeError("renew failed"), False, True]
    callbacks = Mock()
    manager.on_lock_unhealthy = lambda: callbacks.unhealthy(manager.is_master())
    manager.on_lock_healthy = lambda: callbacks.healthy(manager.is_master())
    manager.on_become_standby = callbacks.standby

    with monkeypatch.context() as patch:
        patch.setattr(standby_manager.time, "sleep", Mock())
        assert manager._renew_master_lock()

    assert callbacks.mock_calls == [call.unhealthy(True), call.healthy(True)]
    assert manager.is_master()


@pytest.mark.parametrize(
    ("attempts", "promoted"),
    [([RuntimeError("acquire failed"), "lease"], True), ([RuntimeError("acquire failed")] * 3, False)],
    ids=["retry_recovers", "retry_budget_exhausted"],
)
def test_lock_acquisition_retry_paths(
    config: SimpleNamespace,
    etcd_client_class: Mock,
    monkeypatch: pytest.MonkeyPatch,
    attempts: list[RuntimeError | str],
    promoted: bool,
) -> None:
    manager = StandbyManager(config)
    etcd = etcd_client_class.return_value
    etcd.acquire_lock.side_effect = attempts
    wait = Mock(return_value=False)
    monkeypatch.setattr(manager.stop_event, "wait", wait)

    assert manager._try_become_master() is promoted

    assert etcd.acquire_lock.call_count == len(attempts)
    assert wait.call_args_list == [call(config.standby_config.master_lock_retry_interval)] * (len(attempts) - 1)
    assert manager.is_master() is promoted


def test_stop_event_interrupts_acquisition_retry(config: SimpleNamespace, etcd_client_class: Mock) -> None:
    manager = StandbyManager(config)
    etcd = etcd_client_class.return_value

    def fail_acquisition(**_kwargs: str | int) -> None:
        manager.stop_event.set()
        raise RuntimeError("acquire failed while stopping")

    etcd.acquire_lock.side_effect = fail_acquisition

    assert not manager._try_become_master()

    etcd.acquire_lock.assert_called_once()
    assert not manager.is_master()


def test_loop_keeps_renewing_after_callback_error(
    config: SimpleNamespace, etcd_client_class: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = StandbyManager(config)
    etcd = etcd_client_class.return_value
    etcd.acquire_lock.return_value = "lease"
    etcd.get_bool.return_value = True
    etcd.renew_lease.return_value = True
    callback = Mock(side_effect=RuntimeError("master callback failed"))
    manager.on_become_master = callback

    run_loop(manager, monkeypatch, cycles=2)

    callback.assert_called_once_with(True)
    etcd.set_bool.assert_not_called()
    etcd.renew_lease.assert_called_once_with(config.standby_config.master_lock_key)
    etcd.release_lock.assert_called_once_with(config.standby_config.master_lock_key)
    assert not manager.is_master()


def test_release_error_still_leaves_manager_in_standby(
    config: SimpleNamespace, etcd_client_class: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = StandbyManager(config)
    etcd = etcd_client_class.return_value
    etcd.acquire_lock.return_value = "lease"
    etcd.release_lock.side_effect = RuntimeError("release failed")

    run_loop(manager, monkeypatch, cycles=1)

    etcd.release_lock.assert_called_once_with(config.standby_config.master_lock_key)
    assert not manager.is_master()
