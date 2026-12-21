# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Exercise collection and shutdown without opening sockets or starting threads."""

import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import zmq

from motor.common.logger import log_collector
from motor.config.log_config import LoggingConfig


@pytest.fixture
def dependencies(monkeypatch: pytest.MonkeyPatch):
    # Register restoration before the constructor overwrites the environment.
    monkeypatch.delenv("MOTOR_LOG_COLLECTOR_ADDRESS", raising=False)
    with (
        patch.object(log_collector.zmq.Context, "instance") as context,
        patch.object(log_collector, "CompressedRotatingFileHandler") as handler,
    ):
        yield SimpleNamespace(context=context.return_value, handler=handler)


@pytest.mark.parametrize("relative_path", ["combined.log", "nested/combined.log"])
def test_init_binds_socket_and_applies_rotation_config(
    dependencies, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_path: str
) -> None:
    monkeypatch.chdir(tmp_path)
    config = LoggingConfig(
        log_rotation_size=3,
        log_rotation_count=4,
        log_compress=True,
        log_compress_level=2,
        log_max_total_size=30,
        log_cleanup_interval=12,
    )
    collector = log_collector.LogCollector(relative_path, config)
    dependencies.context.socket.assert_called_once_with(zmq.PULL)
    socket = dependencies.context.socket.return_value
    socket.set_hwm.assert_called_once_with(10000)
    socket.bind.assert_called_once_with(collector.address)
    assert collector.address.startswith("ipc:///tmp/motor-log-")
    assert os.environ["MOTOR_LOG_COLLECTOR_ADDRESS"] == collector.address
    assert (tmp_path / relative_path).parent.is_dir()
    dependencies.handler.assert_called_once_with(
        filename=relative_path,
        maxBytes=3 * 1024 * 1024,
        backupCount=4,
        compress=True,
        compress_level=2,
        max_total_size=30 * 1024 * 1024,
        cleanup_interval=12,
    )
    formatter = dependencies.handler.return_value.setFormatter.call_args.args[0]
    record = logging.makeLogRecord({"msg": "already formatted"})
    assert formatter.format(record) == "already formatted"


def test_start_is_idempotent(dependencies, tmp_path: Path) -> None:
    collector = log_collector.LogCollector(str(tmp_path / "combined.log"), LoggingConfig())
    with patch.object(log_collector.threading, "Thread") as thread:
        collector.start()
        collector.start()
        thread.assert_called_once_with(target=collector._run, name="log-collector", daemon=True)
        thread.return_value.start.assert_called_once_with()


@pytest.mark.parametrize("failure", [None, zmq.Again(), RuntimeError("receiver failed")])
def test_receive_recovers_and_preserves_log_order(dependencies, tmp_path: Path, failure: Exception | None) -> None:
    """A sentinel is ignored while the stop Event is clear; data records retain their order."""
    collector = log_collector.LogCollector(str(tmp_path / "combined.log"), LoggingConfig())
    socket = dependencies.context.socket.return_value
    messages = [b"__SHUTDOWN__", "worker one: 中文".encode(), b"worker two: \xff"]
    if failure is not None:
        messages.insert(0, failure)
    # One idle poll and exactly one iteration per queued item: never sleep or spin.
    collector._stop_event = MagicMock()
    collector._stop_event.is_set.side_effect = [False] * (len(messages) + 1) + [True]
    socket.poll.side_effect = [False] + [True] * len(messages)
    socket.recv.side_effect = messages
    collector._run()
    records = [call.args[0] for call in dependencies.handler.return_value.emit.call_args_list]
    assert dependencies.handler.return_value.emit.call_count == 2
    assert [record.getMessage() for record in records] == ["worker one: 中文", r"worker two: \xff"]
    assert all(record.name == "merged" and record.levelno == logging.INFO for record in records)
    assert socket.recv.call_count == len(messages)
    socket.recv.assert_called_with(zmq.NOBLOCK)
    socket.poll.assert_called_with(timeout=500)


def test_emit_failure_does_not_drop_next_message(dependencies, tmp_path: Path) -> None:
    collector = log_collector.LogCollector(str(tmp_path / "combined.log"), LoggingConfig())
    collector._stop_event = MagicMock()
    collector._stop_event.is_set.side_effect = [False, False, True]
    socket = dependencies.context.socket.return_value
    socket.poll.return_value = True
    socket.recv.side_effect = [b"first", b"second"]
    handler = dependencies.handler.return_value
    handler.emit.side_effect = [OSError("disk unavailable"), None]
    collector._run()
    assert handler.emit.call_count == 2
    assert handler.emit.call_args.args[0].getMessage() == "second"


@pytest.mark.parametrize("thread_state", ["absent", "stopped", "alive"])
@pytest.mark.parametrize("cleanup_error", [False, True])
def test_stop_releases_resources_and_tolerates_ipc_cleanup_failure(
    dependencies, tmp_path: Path, thread_state: str, cleanup_error: bool
) -> None:
    collector = log_collector.LogCollector(str(tmp_path / "combined.log"), LoggingConfig())
    pull_socket = dependencies.context.socket.return_value
    push_socket = MagicMock()
    dependencies.context.socket.return_value = push_socket
    thread = None if thread_state == "absent" else MagicMock()
    if thread is not None:
        thread.is_alive.return_value = thread_state == "alive"
    collector._thread = thread
    with (
        patch.object(log_collector.os.path, "exists", return_value=True),
        patch.object(log_collector.os, "remove", side_effect=OSError("busy") if cleanup_error else None) as remove,
    ):
        collector.stop(timeout=0.25)
    assert collector._stop_event.is_set()
    assert collector._thread is None
    if thread is not None:
        thread.join.assert_called_once_with(timeout=0.25)
    if thread_state == "alive":
        dependencies.context.socket.assert_called_with(zmq.PUSH)
        push_socket.connect.assert_called_once_with(collector.address)
        push_socket.send.assert_called_once_with(b"__SHUTDOWN__", zmq.NOBLOCK)
        push_socket.close.assert_called_once_with(linger=0)
    else:
        push_socket.send.assert_not_called()
    dependencies.handler.return_value.close.assert_called_once_with()
    pull_socket.close.assert_called_once_with(linger=0)
    remove.assert_called_once_with(collector.address.removeprefix("ipc://"))
    # The singleton context is shared by other process loggers.
    dependencies.context.term.assert_not_called()


@pytest.mark.parametrize(
    ("failure_stage", "close_fails"),
    [
        (None, False),
        ("create", False),
        ("connect", False),
        ("send", False),
        (None, True),
        ("connect", True),
        ("send", True),
    ],
)
def test_stop_closes_created_push_and_continues_cleanup(
    dependencies, tmp_path: Path, failure_stage: str | None, close_fails: bool
) -> None:
    """Attempt PUSH close even after sentinel failure; close errors must not interrupt cleanup (#867)."""
    collector = log_collector.LogCollector(str(tmp_path / "combined.log"), LoggingConfig())
    pull_socket = dependencies.context.socket.return_value
    push_socket = MagicMock()
    dependencies.context.socket.reset_mock()
    dependencies.context.socket.return_value = push_socket
    if failure_stage == "create":
        dependencies.context.socket.side_effect = zmq.Again()
    elif failure_stage is not None:
        getattr(push_socket, failure_stage).side_effect = zmq.Again()
    if close_fails:
        push_socket.close.side_effect = zmq.Again()
    thread = MagicMock()
    collector._thread = thread
    with patch.object(log_collector.os.path, "exists", return_value=False):
        collector.stop(timeout=0.25)
    dependencies.context.socket.assert_called_once_with(zmq.PUSH)
    if failure_stage == "create":
        push_socket.close.assert_not_called()
    else:
        push_socket.close.assert_called_once_with(linger=0)
        push_socket.connect.assert_called_once_with(collector.address)
    if failure_stage in (None, "send"):
        push_socket.send.assert_called_once_with(b"__SHUTDOWN__", zmq.NOBLOCK)
    else:
        push_socket.send.assert_not_called()
    assert collector._stop_event.is_set()
    thread.join.assert_called_once_with(timeout=0.25)
    dependencies.handler.return_value.close.assert_called_once_with()
    pull_socket.close.assert_called_once_with(linger=0)
    dependencies.context.term.assert_not_called()
    assert collector._thread is None


def test_shutdown_sentinel_wakes_receiver_after_stop_signal(dependencies, tmp_path: Path) -> None:
    """The real stop Event ends the receiver after the sentinel wakes its pending poll."""
    collector = log_collector.LogCollector(str(tmp_path / "combined.log"), LoggingConfig())
    socket = dependencies.context.socket.return_value

    def signal_stop_before_sentinel_arrives(*, timeout: int) -> bool:
        assert timeout == 500
        collector._stop_event.set()
        return True

    socket.poll.side_effect = signal_stop_before_sentinel_arrives
    socket.recv.return_value = b"__SHUTDOWN__"
    collector._run()
    assert collector._stop_event.is_set()
    socket.poll.assert_called_once_with(timeout=500)
    socket.recv.assert_called_once_with(zmq.NOBLOCK)
    dependencies.handler.return_value.emit.assert_not_called()
