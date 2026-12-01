# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You may obtain a copy of the Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
# See the Mulan PSL v2 for more details.

import threading
from unittest.mock import MagicMock

import pytest

from motor.common.etcd.locks import Lock
from motor.common.etcd.etcd_client import EtcdClient


@pytest.fixture
def lock():
    client = MagicMock()
    value = Lock("worker", ttl=30, etcd_client=client)
    value.kv_stub = MagicMock()
    value.lease_stub = MagicMock()
    return value


@pytest.fixture(autouse=True)
def set_etcd_key_prefix(monkeypatch):
    """Use a deterministic namespace and job name for lock key normalization."""
    monkeypatch.setenv("POD_NAMESPACE", "test-ns")
    monkeypatch.setenv("JOB_NAME", "test-job")
    # etcd_client reads these values at import time, so update its cached values too.
    monkeypatch.setattr("motor.common.etcd.etcd_client.namespace", "test-ns")
    monkeypatch.setattr("motor.common.etcd.etcd_client.job_name", "test-job")


def test_acquire_writes_key_with_granted_lease(lock):
    lock.lease_stub.LeaseGrant.return_value.ID = 17
    lock.kv_stub.Txn.return_value.succeeded = True

    assert lock.acquire(timeout=2) is True
    request = lock.kv_stub.Txn.call_args.args[0]
    assert request.success[0].request_put.lease == 17
    assert request.success[0].request_put.key == b"/locks/worker"
    lock.lease_stub.LeaseRevoke.assert_not_called()


def test_acquire_revokes_lease_when_key_is_already_held(lock):
    lock.lease_stub.LeaseGrant.return_value.ID = 18
    lock.kv_stub.Txn.return_value.succeeded = False

    assert lock.acquire() is False
    lock.lease_stub.LeaseRevoke.assert_called_once()
    assert lock.lease_stub.LeaseRevoke.call_args.args[0].ID == 18


def test_acquire_handles_grant_error_and_revoke_error(lock):
    lock.lease_stub.LeaseGrant.side_effect = RuntimeError("etcd unavailable")
    lock.lease_stub.LeaseRevoke.side_effect = RuntimeError("lease already gone")

    assert lock.acquire() is False
    lock.kv_stub.Txn.assert_not_called()
    lock.lease_stub.LeaseRevoke.assert_called_once()


def _client_with_lease(key="test-ns/test-job/locks/worker", lease_id=17):
    client = EtcdClient.__new__(EtcdClient)
    client._leases = {key: lease_id}
    client._lock = threading.Lock()
    client._lease_keepalive_timeout = 3
    client.timeout = 5
    client.lease_stub = MagicMock()
    return client


def test_renew_lease_sends_keepalive_and_accepts_positive_ttl():
    client = _client_with_lease()
    response_stream = iter([MagicMock(TTL=30)])
    client.lease_stub.LeaseKeepAlive.return_value = response_stream

    assert client.renew_lease("/locks/worker") is True
    request_iter = client.lease_stub.LeaseKeepAlive.call_args.args[0]
    assert next(request_iter).ID == 17
    client.lease_stub.LeaseKeepAlive.assert_called_once_with(request_iter, timeout=3)


def test_renew_lease_removes_tracking_when_lease_expired():
    client = _client_with_lease()
    client.lease_stub.LeaseKeepAlive.return_value = iter([MagicMock(TTL=0)])

    assert client.renew_lease("/locks/worker") is False
    assert client._leases == {}
    client.lease_stub.LeaseRevoke.assert_not_called()


def test_release_lock_revokes_lease_and_removes_tracking():
    client = _client_with_lease()

    assert client.release_lock("/locks/worker") is True
    assert client._leases == {}
    assert client.lease_stub.LeaseRevoke.call_args.args[0].ID == 17


def test_release_lock_failure_cleans_tracking_and_returns_false():
    client = _client_with_lease()
    client.lease_stub.LeaseRevoke.side_effect = RuntimeError("etcd unavailable")

    assert client.release_lock("/locks/worker") is False
    assert client._leases == {}
