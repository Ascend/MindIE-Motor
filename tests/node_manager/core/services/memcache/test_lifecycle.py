# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from motor.common.resources.instance import PDRole
from motor.config.node_manager import KVCacheStoreConfig, NodeManagerConfig
from motor.node_manager.core.services.memcache import (
    lifecycle,
    migration,
    standalone,
    worker,
)
from motor.node_manager.core.services.memcache.lifecycle import LocalService
from motor.node_manager.core.services.memcache.migration import DrainSubmissionRejected

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


DRAIN_UUID = "01234567-89ab-cdef-0123-456789abcdef"


def _make_ls(*, migration_enabled=False, **overrides) -> LocalService:
    """Quick one-off LocalService with overrides on top of defaults."""
    cfg = KVCacheStoreConfig()
    cfg.enable = True
    cfg.backend = "memcache"
    cfg.service = "kvs-master:50088"
    cfg.port = 50088
    cfg.local_service_mode = "inprocess"
    cfg.local_config_path = "/tmp/mmc-local-inprocess.conf"
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return LocalService(
        hardware_type="800I_A3",
        kv_cache_store_config=cfg,
        local_world_size=4,
        kv_migration_enabled=migration_enabled,
    )


def _write_conf(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _cleanup(*paths: str) -> None:
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


# ===================================================================
# should_launch
# ===================================================================


def test_should_launch_standalone():
    assert _make_ls(local_service_mode="standalone").should_launch() is True


def test_should_launch_inprocess():
    assert _make_ls(local_service_mode="inprocess").should_launch() is False


def test_should_launch_disabled():
    assert _make_ls(enable=False, local_service_mode="standalone").should_launch() is False


def test_should_launch_not_memcache():
    assert _make_ls(backend="mooncake", local_service_mode="standalone").should_launch() is False


# ===================================================================
# prepare()
# ===================================================================


def test_prepare_sets_mmc_local_config_path_env():
    """prepare() exports MMC_LOCAL_CONFIG_PATH env var pointing to the conf file."""
    ls = _make_ls(local_service_mode="inprocess")
    ls._endpoints_count = 1
    _write_conf("/tmp/mmc-local-inprocess.conf", "")
    try:
        ls.prepare(endpoints_count=1)
        assert os.environ["MMC_LOCAL_CONFIG_PATH"] == "/tmp/mmc-local-inprocess.conf"
    finally:
        _cleanup("/tmp/mmc-local-inprocess.conf")


def test_prepare_no_conf_warns(caplog):
    """When conf file doesn't exist, prepare() warns and returns early."""
    ls = _make_ls(local_service_mode="inprocess")
    ls._kv_cfg.local_config_path = "/tmp/nonexistent.conf"
    ls.prepare(endpoints_count=0)
    assert "not found" in caplog.text


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("custom_label", [None, "storage-a"])
def test_standalone_drain_label_only_on_storage_config(monkeypatch, tmp_path, custom_label, enabled):
    key = "ock.mmc.local_service.node_label"
    backend = "ock.mmc.local_service.backend_id = inference-a\n"
    client = tmp_path / "mmc-local-inprocess.conf"
    storage = tmp_path / "mmc-local-standalone.conf"
    client.write_text(f"{key}=old\n{backend}{key} = old\n", encoding="utf-8")
    storage.write_text(backend, encoding="utf-8")
    monkeypatch.setenv("POD_IP", "10.0.0.4")
    monkeypatch.setenv("MMC_LOCAL_CONFIG_PATH", str(client))
    monkeypatch.delenv("MMC_LOCAL_SERVICE_NODE_LABEL", raising=False)
    if custom_label:
        monkeypatch.setenv("MMC_LOCAL_SERVICE_NODE_LABEL", custom_label)
    service = _make_ls(migration_enabled=enabled, local_service_mode="standalone", local_config_path=str(client))
    service.prepare()
    service.prepare()  # Engine relaunch in the same Pod.
    assert os.environ["MMC_LOCAL_CONFIG_PATH"] == str(client)
    assert client.read_text(encoding="utf-8") == (backend if enabled else f"{key}=old\n{backend}{key} = old\n")
    expected = f"{backend}{key} = {custom_label or '10.0.0.4'}\n" if enabled else backend
    assert storage.read_text(encoding="utf-8") == expected


def test_standalone_rejects_shared_client_and_storage_config(tmp_path):
    shared = tmp_path / "mmc-local-standalone.conf"
    shared.touch()
    service = _make_ls(local_service_mode="standalone", local_config_path=str(shared))
    service.prepare()  # Shared configs are valid when the feature is off.
    service = _make_ls(migration_enabled=True, local_service_mode="standalone", local_config_path=str(shared))
    with pytest.raises(ValueError, match="separate config files"):
        service.prepare()


def test_prepare_a2_forces_inprocess(tmp_path, monkeypatch):
    """A2 hardware forces inprocess mode even if standalone is configured."""
    ls = _make_ls(migration_enabled=True, local_service_mode="standalone")
    ls.hardware_type = "800I_A2"
    client = tmp_path / "mmc-local-inprocess.conf"
    client.touch()
    ls._kv_cfg.local_config_path = str(client)
    monkeypatch.setenv("POD_IP", "10.0.0.4")
    monkeypatch.delenv("MMC_LOCAL_SERVICE_NODE_LABEL", raising=False)
    monkeypatch.setenv("MMC_LOCAL_CONFIG_PATH", str(client))
    ls.prepare(endpoints_count=0)
    assert ls._kv_cfg.local_service_mode == "inprocess"
    assert ls.should_launch() is False
    assert client.read_text(encoding="utf-8") == ""


# ===================================================================
# pull() — standalone LS (Popen)
# ===================================================================


@patch("subprocess.Popen")
def test_pull_launches_standalone_as_subprocess(mock_popen):
    """pull() starts standalone LS via Popen with standalone conf in env."""
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None  # process still running
    mock_popen.return_value = mock_proc

    _write_conf("/tmp/mmc-local-standalone.conf", "")
    try:
        ls = _make_ls(local_service_mode="standalone")
        ls._kv_cfg.local_config_path = "/tmp/mmc-local-inprocess.conf"
        ls.pull()

        # Verify Popen was called with sys.executable -m
        mock_popen.assert_called_once()
        call_args, call_kwargs = mock_popen.call_args
        cmd = call_args[0]
        assert cmd == [sys.executable, "-m", "motor.node_manager.core.services.memcache.worker"]
        assert ls.migration is None
        assert call_kwargs["shell"] is False
        assert "pass_fds" not in call_kwargs
        # Env should have standalone conf path (os.path.join -> '\' on Windows)
        assert Path(call_kwargs["env"]["MMC_LOCAL_CONFIG_PATH"]) == Path("/tmp/mmc-local-standalone.conf")

        assert ls.is_alive() is True
    finally:
        _cleanup("/tmp/mmc-local-standalone.conf")


@patch("subprocess.Popen")
def test_pull_process_exits_immediately(mock_popen):
    """When the LS process exits immediately, pull() raises and marks dead."""
    mock_proc = MagicMock()
    mock_proc.poll.return_value = 1  # exited with error
    mock_popen.return_value = mock_proc

    _write_conf("/tmp/mmc-local-standalone.conf", "")
    try:
        ls = _make_ls(local_service_mode="standalone")
        ls._kv_cfg.local_config_path = "/tmp/mmc-local-inprocess.conf"
        ls.pull()

        assert ls.is_alive() is False
        assert ls.is_started() is False
    finally:
        _cleanup("/tmp/mmc-local-standalone.conf")


def test_stop_kills_process():
    ls = _make_ls(local_service_mode="standalone")
    mock_proc = MagicMock()
    mock_proc.pid = 12345
    ls._ls_process = mock_proc

    mock_proc.poll.return_value = None
    ls.stop()
    mock_proc.kill.assert_called_once_with()
    mock_proc.wait.assert_called_once()


def test_stop_process_not_found():
    """stop() handles ProcessLookupError gracefully (process already dead)."""
    ls = _make_ls(local_service_mode="standalone")
    mock_proc = MagicMock()
    mock_proc.pid = 12345
    ls._ls_process = mock_proc

    mock_proc.poll.return_value = None
    mock_proc.kill.side_effect = ProcessLookupError
    ls.stop()
    mock_proc.wait.assert_called_once_with(timeout=5)
    assert ls._ls_process is None


def test_a3_stop_timeout_releases_identity_and_allows_next_launch(tmp_path):
    (tmp_path / "mmc-local-standalone.conf").touch()
    service = _make_ls(
        migration_enabled=True, local_service_mode="standalone", local_config_path=str(tmp_path / "client.conf")
    )
    old, new = MagicMock(), MagicMock()
    old.poll.return_value = new.poll.return_value = None
    old.wait.side_effect = subprocess.TimeoutExpired("LocalService", 5)
    with patch("subprocess.Popen", side_effect=[old, new]) as spawn:
        service.pull()
        old_dir = Path(spawn.call_args.args[0][-1]).parent
        assert old_dir.is_dir()
        service.stop()
        old.wait.assert_called_once_with(timeout=5)
        assert not service.is_started() and not old_dir.exists()
        service.health_check()
        spawn.assert_called_once()
        try:
            service.pull()
            assert service.is_alive() and spawn.call_count == 2
        finally:
            service.stop()


def test_a3_health_check_restarts_worker_inline(tmp_path):
    (tmp_path / "mmc-local-standalone.conf").touch()
    service = _make_ls(local_service_mode="standalone", local_config_path=str(tmp_path / "client.conf"))
    previous = MagicMock()
    previous.poll.return_value = 1
    service._ls_process = previous
    monitor_thread = get_ident()
    replacement = MagicMock()
    replacement.poll.return_value = None

    def spawn(*args, **kwargs):
        assert get_ident() == monitor_thread
        return replacement

    with patch("subprocess.Popen", side_effect=spawn) as popen:
        try:
            service.health_check()
            popen.assert_called_once()
            assert service._ls_process is replacement
        finally:
            service.stop()


def test_a3_concurrent_migration_pulls_recheck_under_submission_guard(tmp_path):
    (tmp_path / "mmc-local-standalone.conf").touch()
    service = _make_ls(
        migration_enabled=True, local_service_mode="standalone", local_config_path=str(tmp_path / "client.conf")
    )
    submission_guard = service.migration.submission_guard
    callers = Barrier(2)

    @contextmanager
    def concurrent_submissions():
        callers.wait(timeout=5)
        with submission_guard():
            yield

    with (
        patch.object(service.migration, "submission_guard", concurrent_submissions),
        patch("subprocess.Popen") as spawn,
    ):
        spawn.return_value.poll.return_value = None
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda _: service.pull(), range(2)))
            spawn.assert_called_once()
            assert service.is_alive() and "--check-init" not in spawn.call_args.args[0]
        finally:
            service.stop()


@pytest.fixture
def a5_config(tmp_path, monkeypatch):
    monkeypatch.setattr(standalone, "NODE_PROVIDER_DIR", tmp_path)
    cfg = NodeManagerConfig()
    cfg.kv_cache_store_config = KVCacheStoreConfig(enable=True, local_service_mode="standalone")
    cfg.basic_config.engine_type = "vllm"
    cfg.basic_config.role = PDRole.ROLE_P
    monkeypatch.setenv("ROLE", "prefill")
    for name, size in (("inprocess", "0GB"), ("standalone", "4GB")):
        path = tmp_path / f"mmc-local-{name}.conf"
        path.write_text(
            "ock.mmc.meta_service_url = tcp://meta:50088\n"
            "ock.mmc.local_service.config_store_url = tcp://meta:50089\n"
            "ock.mmc.local_service.protocol = host_shm:device_urma\n"
            "ock.mmc.local_service.deployment_mode = standalone\n"
            f"ock.mmc.local_service.dram.size = {size}\n",
            encoding="utf-8",
        )
    cfg.kv_cache_store_config.local_config_path = str(tmp_path / "mmc-local-inprocess.conf")
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES", '{"version":"1.3"}')
    monkeypatch.delenv("ASCEND_GLOBAL_RESOURCE_CONFIG", raising=False)
    monkeypatch.delenv("ASCEND_LOCAL_COMM_RES_PATH", raising=False)
    monkeypatch.delenv("MF_HYBM_RDMA_USE_HCOMM", raising=False)
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    monkeypatch.setenv("POD_IP", "10.0.0.1")
    monkeypatch.setenv("MMC_LOCAL_CONFIG_PATH", "")
    return cfg


@pytest.mark.parametrize("migration_enabled", [False, True])
def test_a5_provider_launch_is_optimistic_and_idempotent(a5_config, tmp_path, monkeypatch, migration_enabled):
    a5_config.fault_tolerance_config.enable_kv_migration = migration_enabled
    if not migration_enabled:
        monkeypatch.delenv("MMC_DRAIN_API_URL")
    # The real worker imports this stand-in for the image's native Memcache library.
    (tmp_path / "memcache_hybrid.py").write_text(
        "import os, time\nfrom pathlib import Path\nclass DistributedObjectStore:\n"
        "    def init(self, device):\n"
        "        assert device == 0 and os.environ['MMC_LOCAL_CONFIG_PATH'].endswith('mmc-local-standalone.conf')\n"
        "        gate = Path(__file__).with_name('allow-init')\n"
        "        deadline = time.monotonic() + 10\n"
        "        while not gate.exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
        "        return 0 if gate.exists() else 17\n    def get_local_service_id(self): return 7\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), *sys.path]))
    get = MagicMock(side_effect=AssertionError("unexpected capacity query"))
    monkeypatch.setattr(requests, "get", get)
    spawn = MagicMock(wraps=lifecycle.subprocess.Popen)
    monkeypatch.setattr(lifecycle.subprocess, "Popen", spawn)
    service = lifecycle._create_local_service("Ascend950", a5_config)
    try:
        service.prepare(endpoints_count=4)
        assert not service.is_started()
        spawn.assert_not_called()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: service.pull(), range(3)))
        spawn.assert_called_once()
        assert service.is_alive()
        process = service._ls_process
        assert os.environ["MMC_LOCAL_CONFIG_PATH"] == a5_config.kv_cache_store_config.local_config_path
        provider_conf = (tmp_path / "mmc-local-standalone.conf").read_text(encoding="utf-8")
        assert ("node_label" in provider_conf) is migration_enabled
        if migration_enabled:
            # The worker publishes its identity asynchronously for the migration API.
            identity = Path(spawn.call_args.args[0][-1])
            assert not identity.exists()
            (tmp_path / "allow-init").touch()
            deadline = time.monotonic() + 10
            while not identity.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert service._live_storage_rank() == (process, 7)
        else:
            assert spawn.call_args.args[0][-1] == "--check-init"
        process.kill()
        process.wait(timeout=5)
        service.health_check()
        service._recovery_thread.join(timeout=10)
        assert service.is_alive() and service._ls_process.pid != process.pid
        get.assert_not_called()
    finally:
        service.stop()


def test_a5_immediate_provider_exit_is_reported_and_a_new_launch_can_succeed(a5_config):
    service = LocalService("Ascend950-Pod16", a5_config.kv_cache_store_config)
    failed = MagicMock(pid=310, returncode=9)
    failed.poll.return_value = 9
    replacement = MagicMock(pid=311)
    replacement.poll.return_value = None
    with patch("subprocess.Popen", side_effect=[failed, replacement]) as spawn:
        service.prepare()
        with pytest.raises(RuntimeError, match="exited with code 9"):
            service.pull()
        assert not service.is_started()
        failed.wait.assert_called_once()
        service.pull()
        assert service.is_alive() and spawn.call_count == 2
        service.stop()


def test_a5_health_check_during_concurrent_pulls(a5_config):
    service = LocalService("Ascend950", a5_config.kv_cache_store_config)
    spawning, resume = Event(), Event()
    process = MagicMock()
    process.poll.return_value = None

    def spawn(*args, **kwargs):
        spawning.set()
        assert resume.wait(5)
        return process

    with (
        patch.object(lifecycle, "claim_node_provider") as claim,
        patch("subprocess.Popen", side_effect=spawn) as popen,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        try:
            first = pool.submit(service.pull)
            assert spawning.wait(5)
            second = pool.submit(service.pull)
            try:
                pool.submit(service.health_check).result(timeout=3)
            finally:
                resume.set()
            first.result(timeout=5)
            second.result(timeout=5)
            popen.assert_called_once()
            claim.assert_called_once()
            assert service._ls_process is process
        finally:
            resume.set()
            service.stop()


@pytest.mark.parametrize("startup_failure", [False, True])
def test_a5_stop_timeout_keeps_lease_and_identity_until_worker_exits(a5_config, startup_failure):
    service = LocalService("Ascend950", a5_config.kv_cache_store_config, kv_migration_enabled=True)
    exited = Event()
    process = MagicMock()
    process.poll.return_value = None
    if startup_failure:
        process.poll.side_effect = [ValueError("launch failed"), None]

    def wait(timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired("LocalService", timeout)
        assert exited.wait(5)
        return 0

    process.wait.side_effect = wait
    with (
        patch.object(lifecycle, "claim_node_provider") as claim,
        patch("subprocess.Popen", return_value=process) as spawn,
    ):
        service.prepare()
        try:
            if startup_failure:
                with pytest.raises(ValueError, match="launch failed"):
                    service.pull()
            else:
                service.pull()
            rank_dir = Path(spawn.call_args.args[0][-1]).parent
            assert "--check-init" in spawn.call_args.args[0]
            service.stop()
            reaper = service._reaper
            service.stop()
            service.health_check()
            for launch in (service.prepare, service.pull):
                with pytest.raises(RuntimeError, match="still stopping"):
                    launch()
            with pytest.raises(RuntimeError, match="live standalone source"):
                service._live_storage_rank()
            assert service._reaper is reaper and rank_dir.is_dir() and service.is_started()
            claim.return_value.close.assert_not_called()
        finally:
            pending = service._reaper
            exited.set()
            if pending is not None:
                pending.join(5)
        assert not service.is_started() and not rank_dir.exists()
        claim.return_value.close.assert_called_once()
        service.health_check()
        spawn.assert_called_once()


def _a5_pod(config, role):
    config.basic_config.role = role
    return lifecycle._create_local_service("Ascend950", config)


@pytest.mark.parametrize("startup_failure", [False, True])
def test_stop_timeout_keeps_lease_until_exit_and_preserves_start_error(a5_config, startup_failure):
    a5_config.fault_tolerance_config.enable_kv_migration = True
    service = _a5_pod(a5_config, PDRole.ROLE_P)
    service.prepare()
    exited = Event()
    process = MagicMock(pid=310)
    process.poll.side_effect = [ValueError("launch failed"), None] if startup_failure else None
    process.poll.return_value = None

    def wait(timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired("LocalService", timeout)
        assert exited.wait(5)
        return 0

    process.wait.side_effect = wait
    with patch("subprocess.Popen", return_value=process) as spawn:
        try:
            if startup_failure:
                with pytest.raises(ValueError, match="launch failed"):
                    service.pull()
            else:
                service.pull()
            service.stop()
            reaper = service._reaper
            service.stop()
            service.health_check()
            with pytest.raises(RuntimeError, match="still stopping"):
                service.pull()
            spawn.assert_called_once()
            rank_dir = Path(spawn.call_args.args[0][-1]).parent
            assert rank_dir.is_dir() and service.is_started()
            assert standalone.claim_node_provider(service._pool_endpoints) is None
            assert service._reaper is reaper
        finally:
            exited.set()
            thread = service._reaper
            if thread is not None:
                thread.join(5)
        assert not service.is_started() and not rank_dir.exists()
        with standalone.claim_node_provider(service._pool_endpoints) as lease:
            assert not lease.closed
        service.health_check()
        spawn.assert_called_once()


def _tick(service):
    service.health_check()
    if service._recovery_thread:
        service._recovery_thread.join(timeout=5)
        assert not service._recovery_thread.is_alive()


@pytest.mark.parametrize("decode_prepared_first", [False, True])
def test_a5_prefill_wins_even_when_decode_launches_first(a5_config, decode_prepared_first):
    d = _a5_pod(a5_config, PDRole.ROLE_D)
    if decode_prepared_first:
        d.prepare()
    p = _a5_pod(a5_config, PDRole.ROLE_P)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            if not decode_prepared_first:
                d.prepare()
            # P's NodeManager exists but has not received its start command yet.
            d.pull()
            _tick(d)
            spawn.assert_not_called()
            p.prepare()
            p.pull()
            assert p.is_alive() and not d.is_started()
            spawn.assert_called_once()
            p.stop()
            _tick(d)
            assert d.is_alive() and spawn.call_count == 2
        finally:
            p.stop()
            d.stop()
        _tick(d)
        assert spawn.call_count == 2


def test_a5_late_prefill_preserves_live_decode_worker_and_wins_rebuild(a5_config):
    d = _a5_pod(a5_config, PDRole.ROLE_D)
    process = MagicMock(pid=8001)
    replacement = MagicMock(pid=8002)
    process.poll.return_value = replacement.poll.return_value = None
    with patch("subprocess.Popen", side_effect=[process, replacement]) as spawn:
        d.prepare()
        d.pull()
        p = _a5_pod(a5_config, PDRole.ROLE_P)
        try:
            p.prepare()
            p.pull()
            d.pull()
            _tick(d)
            _tick(p)
            assert d.is_alive() and d._ls_process is process and not p.is_started()
            process.kill.assert_not_called()
            spawn.assert_called_once()
            # Natural loss of D's worker: let D try to recover before P.
            process.poll.return_value = 7
            _tick(d)
            assert not d.is_started()
            _tick(p)
            assert p.is_alive() and p._ls_process is replacement
            _tick(d)
            assert not d.is_started() and spawn.call_count == 2
        finally:
            p.stop()
            d.stop()


def test_a5_decode_waits_for_last_prefill_to_exit(a5_config):
    p0, p1 = [_a5_pod(a5_config, PDRole.ROLE_P) for _ in range(2)]
    d = _a5_pod(a5_config, PDRole.ROLE_D)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            p0.pull()
            p1.pull()
            d.pull()
            p0.stop()
            _tick(d)
            assert not d.is_started()
            _tick(p1)
            assert p1.is_alive()
            p1.stop()
            _tick(d)
            assert d.is_alive() and spawn.call_count == 3
        finally:
            for pod in (p0, p1, d):
                pod.stop()


def test_a5_controller_role_updates_prefill_registration(a5_config):
    original_p = _a5_pod(a5_config, PDRole.ROLE_P)
    new_p = _a5_pod(a5_config, PDRole.ROLE_D)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            new_p.prepare(role=PDRole.ROLE_P)
            original_p.prepare(role=PDRole.ROLE_D)
            original_p.pull()
            new_p.pull()
            assert new_p.is_alive() and not original_p.is_started()
            spawn.assert_called_once()
            new_p.stop()
            _tick(original_p)
            assert original_p.is_alive()
        finally:
            original_p.stop()
            new_p.stop()


def test_a5_failed_prefill_start_allows_decode_fallback(a5_config):
    d = _a5_pod(a5_config, PDRole.ROLE_D)
    p = _a5_pod(a5_config, PDRole.ROLE_P)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            d.pull()
            undo = p.prepare()
            undo()
            _tick(d)
            assert d.is_alive() and not p.is_started()
            spawn.assert_called_once()
        finally:
            p.stop()
            d.stop()


def test_a5_prefill_presence_disappears_on_process_death(a5_config, tmp_path):
    endpoints = ("tcp://meta:50088", "tcp://meta:50089")
    source = (
        "import sys; from pathlib import Path; "
        "from motor.node_manager.core.services.memcache import standalone as s; "
        "s.NODE_PROVIDER_DIR=Path(sys.argv[1]); "
        "presence=s.register_node_prefill((sys.argv[2],sys.argv[3])); "
        "print('registered', flush=True); sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", source, str(tmp_path), *endpoints],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            assert child.stdout.readline().strip() == "registered"
            assert standalone.claim_node_provider(endpoints, decode=True) is None
            # A different pool's P vote does not reserve this empty host for that pool.
            with standalone.claim_node_provider(("tcp://other:50088", endpoints[1]), decode=True):
                pass
        finally:
            child.kill()
            child.wait(timeout=5)
    with standalone.claim_node_provider(endpoints, decode=True) as lease:
        assert not lease.closed


def test_a5_parallel_node_claim(a5_config):
    pods = [lifecycle._create_local_service("Ascend950", a5_config) for _ in range(8)]
    barrier = Barrier(len(pods))

    def launch(pod):
        barrier.wait(timeout=10)
        pod.pull()

    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            with ThreadPoolExecutor(max_workers=len(pods)) as pool:
                list(pool.map(launch, pods))
            spawn.assert_called_once()
            assert sum(pod.is_alive() for pod in pods) == 1
        finally:
            for pod in pods:
                pod.stop()


def test_a5_distinct_node_mounts_each_start_a_provider(a5_config, tmp_path, monkeypatch):
    p = _a5_pod(a5_config, PDRole.ROLE_P)
    d = _a5_pod(a5_config, PDRole.ROLE_D)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            p.pull()
            other_node = tmp_path / "node2"
            other_node.mkdir()
            monkeypatch.setattr(standalone, "NODE_PROVIDER_DIR", other_node)
            d.pull()
            assert p.is_alive() and d.is_alive() and spawn.call_count == 2
        finally:
            p.stop()
            d.stop()


def test_a5_worker_inherits_node_lease_until_exit(a5_config, monkeypatch):
    endpoints = ("tcp://meta:50088", "tcp://meta:50089")
    lease = standalone.claim_node_provider(endpoints)
    assert lease is not None
    with (
        lease,
        subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, pass_fds=(lease.fileno(),)
        ) as child,
    ):
        lease.close()
        try:
            assert standalone.claim_node_provider(endpoints) is None
            with pytest.raises(RuntimeError, match="different Memcache pool"):
                standalone.claim_node_provider(("tcp://other:50088", endpoints[1]))
            with monkeypatch.context() as scoped:
                scoped.setenv("POD_NAMESPACE", "another-namespace")
                with pytest.raises(RuntimeError, match="different Memcache pool"):
                    standalone.claim_node_provider(endpoints)
        finally:
            child.communicate(timeout=5)
    with standalone.claim_node_provider(endpoints) as new_lease:
        assert not new_lease.closed


def test_a5_migration_requires_own_provider_and_failed_prepare_releases_it(a5_config):
    a5_config.fault_tolerance_config.enable_kv_migration = True
    first, second = (lifecycle._create_local_service("Ascend950", a5_config) for _ in range(2))
    try:
        undo = first.prepare()
        assert callable(undo)
        with pytest.raises(ValueError, match="requires a local provider"):
            second.prepare()
        undo()
        assert callable(second.prepare())
    finally:
        first.stop()
        second.stop()


@pytest.mark.parametrize("owner_role, peer_role", [(PDRole.ROLE_U, PDRole.ROLE_P), (PDRole.ROLE_P, PDRole.ROLE_D)])
def test_a5_disabled_restart_releases_dead_workers_lease(a5_config, owner_role, peer_role):
    owner = LocalService("Ascend950", a5_config.kv_cache_store_config, restart_local_service=False, role=owner_role)
    peer = _a5_pod(a5_config, peer_role)
    old, new = MagicMock(), MagicMock()
    old.poll.return_value = new.poll.return_value = None
    with patch("subprocess.Popen", side_effect=[old, new]) as spawn:
        try:
            owner.pull()
            peer.pull()
            assert (owner._prefill_presence is not None) == (owner_role == PDRole.ROLE_P)
            assert peer._standby and spawn.call_count == 1
            old.returncode = old.poll.return_value = 1
            with patch.object(lifecycle.logger, "warning") as warning:
                owner.health_check()
                owner.health_check()
                warning.assert_called_once_with("LocalService PID %s exited with code %s", old.pid, 1)
            assert owner._recovery_thread is None
            assert owner._prefill_presence is None
            peer.health_check()
            peer._recovery_thread.join(timeout=5)
            assert peer.is_alive() and spawn.call_count == 2
        finally:
            owner.stop()
            peer.stop()


def test_a5_disabled_prefill_restart_withdraws_vote_for_decode(a5_config):
    owner = LocalService("Ascend950", a5_config.kv_cache_store_config, restart_local_service=False, role=PDRole.ROLE_P)
    peer = _a5_pod(a5_config, PDRole.ROLE_D)
    lease, vote, new_lease = MagicMock(), MagicMock(), MagicMock()

    def claim(endpoints, *, decode):
        if not decode:
            return lease
        return new_lease if vote.close.called and lease.close.called else None

    with (
        patch.object(lifecycle, "register_node_prefill", return_value=vote),
        patch.object(lifecycle, "claim_node_provider", side_effect=claim),
        patch("subprocess.Popen") as spawn,
    ):
        old, new = MagicMock(), MagicMock()
        old.poll.return_value = new.poll.return_value = None
        spawn.side_effect = [old, new]
        try:
            owner.pull()
            peer.pull()
            assert peer._standby and spawn.call_count == 1
            old.poll.return_value = old.returncode = 1
            owner.health_check()
            vote.close.assert_called_once_with()
            lease.close.assert_called_once_with()
            peer.health_check()
            peer._recovery_thread.join(timeout=5)
            assert peer.is_alive() and peer._provider_lease is new_lease
            owner.health_check()
            assert owner._recovery_thread is None and spawn.call_count == 2
        finally:
            owner.stop()
            peer.stop()


def test_a5_missing_node_mount_rejected_before_launch(a5_config, monkeypatch, tmp_path):
    monkeypatch.setattr(standalone, "NODE_PROVIDER_DIR", tmp_path / "missing")
    service = lifecycle._create_local_service("Ascend950", a5_config)
    with patch("subprocess.Popen") as spawn, pytest.raises(FileNotFoundError):
        service.prepare()
    spawn.assert_not_called()


def test_a3_decode_does_not_claim_a5_node(a5_config, monkeypatch, tmp_path):
    monkeypatch.setattr(standalone, "NODE_PROVIDER_DIR", tmp_path / "missing")
    monkeypatch.setenv("ROLE", "decode")
    a5_config.basic_config.role = PDRole.ROLE_D
    service = lifecycle._create_local_service("800I_A3", a5_config)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            service.prepare()
            service.pull()
            assert service.is_alive()
        finally:
            service.stop()


@pytest.mark.parametrize(
    ("mode", "migration_enabled", "error"),
    [("separated", False, "combined"), ("combined", True, "HTTP URL")],
)
def test_a5_rejects_unsupported_service_profile(a5_config, monkeypatch, mode, migration_enabled, error):
    a5_config.kv_cache_store_config.mode = mode
    a5_config.fault_tolerance_config.enable_kv_migration = migration_enabled
    monkeypatch.delenv("MMC_DRAIN_API_URL")
    with pytest.raises(ValueError, match=error):
        lifecycle._create_local_service("Ascend950", a5_config).prepare()


@pytest.mark.parametrize("pool_uboe", [None, "1"])
def test_a5_pd_uboe_does_not_override_memcache_transport(a5_config, monkeypatch, pool_uboe):
    monkeypatch.setenv("ASCEND_GLOBAL_RESOURCE_CONFIG", '{"comm_resource_config.protocol_desc":["uboe:device"]}')
    if pool_uboe is None:
        monkeypatch.delenv("MF_DEVICE_URMA_ENABLE_UBOE", raising=False)
    else:
        monkeypatch.setenv("MF_DEVICE_URMA_ENABLE_UBOE", pool_uboe)
    service = lifecycle._create_local_service("Ascend950", a5_config)
    with patch("subprocess.Popen") as spawn:
        spawn.return_value.poll.return_value = None
        try:
            service.prepare()
            service.pull()
            spawn.assert_called_once()
            assert spawn.call_args.kwargs["env"].get("MF_DEVICE_URMA_ENABLE_UBOE") == pool_uboe
        finally:
            service.stop()


@pytest.mark.parametrize("operation", ["prepare", "pull"])
def test_a5_unsupported_fabric_fails_before_spawn(a5_config, monkeypatch, operation):
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES_PATH", "/etc/hixlep")
    service = lifecycle._create_local_service("Ascend950", a5_config)
    with patch("subprocess.Popen") as spawn, pytest.raises(ValueError, match="ASCEND_LOCAL_COMM_RES"):
        getattr(service, operation)()
    spawn.assert_not_called()


@pytest.mark.parametrize(
    ("worker_protocol", "provider_protocol"),
    [
        ("device_urma", "device_urma"),
        ("device_urma", "host_shm:device_urma"),
        ("host_shm", "host_shm"),
        (None, None),
    ],
)
def test_a5_prepare_accepts_only_matching_device_urma_transports(
    a5_config, tmp_path, worker_protocol, provider_protocol
):
    for mode, protocol in (("inprocess", worker_protocol), ("standalone", provider_protocol)):
        path = tmp_path / f"mmc-local-{mode}.conf"
        content = path.read_text(encoding="utf-8").replace(
            "ock.mmc.local_service.protocol = host_shm:device_urma\n",
            f"ock.mmc.local_service.protocol = {protocol}\n" if protocol is not None else "",
        )
        content = content.replace("ock.mmc.local_service.deployment_mode = standalone\n", "")
        path.write_text(content, encoding="utf-8")
    service = lifecycle._create_local_service("Ascend950", a5_config)
    if worker_protocol == provider_protocol == "device_urma":
        service.prepare()
        assert os.environ["MMC_LOCAL_CONFIG_PATH"] == a5_config.kv_cache_store_config.local_config_path
    else:
        with pytest.raises(ValueError, match="ock.mmc.local_service.protocol"):
            service.prepare()


@pytest.mark.parametrize("conf_name", ["mmc-local-inprocess.conf", "mmc-local-standalone.conf"])
@pytest.mark.parametrize("mode", [None, "in_process"])
def test_a5_mixed_transport_requires_native_standalone_mode(a5_config, tmp_path, conf_name, mode):
    path = tmp_path / conf_name
    content = path.read_text(encoding="utf-8").replace(
        "ock.mmc.local_service.deployment_mode = standalone\n",
        f"ock.mmc.local_service.deployment_mode = {mode}\n" if mode is not None else "",
    )
    path.write_text(content, encoding="utf-8")
    service = lifecycle._create_local_service("Ascend950", a5_config)
    with pytest.raises(ValueError, match=f"deployment_mode=standalone in {conf_name}"):
        service.prepare()


def test_worker_init_failure_exits_without_identity(tmp_path, monkeypatch):
    store = MagicMock()
    store.init.return_value = 17
    monkeypatch.setitem(sys.modules, "memcache_hybrid", SimpleNamespace(DistributedObjectStore=lambda: store))
    monkeypatch.setattr(worker, "set_process_title", lambda _: None)
    identity = tmp_path / "identity.json"
    with pytest.raises(RuntimeError, match="status 17"):
        worker.main(identity)
    assert not identity.exists()
    store.get_local_service_id.assert_not_called()


@pytest.mark.parametrize("check_init", [False, True])
def test_worker_init_without_migration_uses_launch_policy(monkeypatch, check_init):
    store = MagicMock()
    store.init.return_value = 17
    monkeypatch.setitem(sys.modules, "memcache_hybrid", SimpleNamespace(DistributedObjectStore=lambda: store))
    monkeypatch.setattr(worker, "set_process_title", lambda _: None)
    with patch.object(worker.threading, "Event") as event:
        if check_init:
            with pytest.raises(RuntimeError, match="status 17"):
                worker.main(check_init=True)
            event.return_value.wait.assert_not_called()
        else:
            worker.main()
            event.return_value.wait.assert_called_once_with()
    store.init.assert_called_once_with(0)
    store.get_local_service_id.assert_not_called()


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("standalone", "4GB", "0GB"),
        ("inprocess", "0GB", "8GB"),
        ("standalone", "device_urma", "device_sdma"),
        ("inprocess", "meta:50088", "other:50088"),
        ("standalone", "4GB", "4GB\nock.mmc.local_service.storage.enabled = true"),
    ],
)
def test_a5_rejects_inconsistent_configs_before_allocating(a5_config, tmp_path, field, old, new):
    path = tmp_path / f"mmc-local-{field}.conf"
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    with patch("subprocess.Popen") as spawn, pytest.raises(ValueError):
        lifecycle._create_local_service("Ascend950", a5_config).prepare()
    spawn.assert_not_called()


def test_a5_inprocess_skips_provider(a5_config):
    a5_config.kv_cache_store_config.local_service_mode = "inprocess"
    service = lifecycle._create_local_service("Ascend950", a5_config)
    with patch("subprocess.Popen") as spawn:
        service.prepare(endpoints_count=4)
        service.pull()
    assert not service.should_launch()
    assert "node_label" not in Path(a5_config.kv_cache_store_config.local_config_path).read_text(encoding="utf-8")
    spawn.assert_not_called()


def _response(body):
    response = MagicMock()
    response.json.return_value = body
    return response


@pytest.mark.parametrize("worker_identity", [None, "123 7", "124 7", "123 9", "replaced"])
def test_inventory_uses_only_the_running_worker_rank(monkeypatch, tmp_path, worker_identity):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    monkeypatch.setenv("POD_IP", "10.0.0.4")
    monkeypatch.setenv("POD_UID", "source-uid")
    service = _make_ls(migration_enabled=True, local_service_mode="standalone")
    service._kv_cfg.local_config_path = str(tmp_path / "mmc-local-inprocess.conf")
    (tmp_path / "mmc-local-standalone.conf").touch()
    with patch("subprocess.Popen", return_value=MagicMock(pid=123, poll=MagicMock(return_value=None))) as spawn:
        service.pull()
    rank_file = Path(spawn.call_args.args[0][-1])
    if worker_identity == "replaced":

        def read_during_replacement(*_args, **_kwargs):
            service.stop()
            return "123 7"

        with patch.object(Path, "read_text", read_during_replacement), patch("requests.get") as get:
            with pytest.raises(RuntimeError, match="changed while reading"):
                service.migration.drain_inventory()
            get.assert_not_called()
        return
    if worker_identity is not None:
        rank_file.write_text(worker_identity, encoding="ascii")
    snapshot = {
        "data_source_ready": True,
        "degraded": False,
        "segments": [{"segment_name": f"rank-{rank}-dram"} for rank in (7, 8)],
    }
    with patch("requests.get", return_value=_response(snapshot)) as get:
        if worker_identity in (None, "124 7"):
            with pytest.raises(RuntimeError, match="standalone storage rank"):
                service.migration.drain_inventory()
            get.assert_not_called()
            return
        if worker_identity == "123 9":
            with pytest.raises(RuntimeError, match="no verifiable segments"):
                service.migration.drain_inventory()
            return
        assert service.migration.drain_inventory() == {
            "uid": "source-uid",
            "label": "10.0.0.4",
            "pool": "http://meta:50090",
            "ranks": [7],
        }
        get.assert_called_once_with("http://meta:50090/api/v1/capacity/segment_remaining", timeout=3)


@patch("motor.node_manager.core.services.memcache.migration.requests.post")
def test_start_drain_submits_node_labels_and_keeps_uuid(mock_post, monkeypatch):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    monkeypatch.setenv("POD_IP", "10.0.0.4")
    mock_post.return_value = _response({"success": True, "status": "submitted", "drain_id": DRAIN_UUID})
    ls = _make_ls(migration_enabled=True).migration

    result = ls.start_drain(["10.0.0.1"], 3)

    assert result["drain_id"] == DRAIN_UUID
    assert result["state"] == "migrating"
    assert mock_post.call_args.args[0] == "http://meta:50090/api/v1/drain_jobs"
    assert mock_post.call_args.kwargs["json"] == {
        "node_label": "10.0.0.4",
        "target_node_labels": ["10.0.0.1"],
        "max_concurrency": 3,
    }


@patch("motor.node_manager.core.services.memcache.migration.requests.get")
def test_query_drain_uses_explicit_uuid_and_maps_cancelled(mock_get, monkeypatch):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    mock_get.return_value = _response({"success": True, "status": "cancelled", "drain_id": "uuid-2"})
    ls = _make_ls(migration_enabled=True).migration

    result = ls.query_drain("uuid-2")

    assert result["state"] == "migration_cancelled"
    assert mock_get.call_args.kwargs["params"] == {"drain_id": "uuid-2"}


@pytest.mark.parametrize(
    "successful_keys,skipped_keys,evicted_keys",
    [(93, 7, 0), (0, 7, 0), (5, 0, 2)],
    ids=["partially-skipped", "all-skipped", "evicted-on-retry"],
)
@patch("motor.node_manager.core.services.memcache.migration.requests.get")
def test_done_with_skipped_or_evicted_keys_is_completed(
    mock_get, monkeypatch, successful_keys, skipped_keys, evicted_keys
):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    mock_get.return_value = _response(
        {
            "success": True,
            "status": "done",
            "drain_id": "uuid-3",
            "total_keys": successful_keys + skipped_keys + evicted_keys,
            "successful_keys": successful_keys,
            "skipped_keys": skipped_keys,
            "evicted_keys": evicted_keys,
            "moved_blobs": successful_keys + evicted_keys,
            "failed_keys": 0,
            "oom_keys": 0,
            "cancelled_keys": 0,
        }
    )
    ls = _make_ls(migration_enabled=True).migration

    result = ls.query_drain("uuid-3")

    assert result["state"] == "migration_completed"
    assert result["status"] == "done"
    assert result["successful_keys"] == successful_keys
    assert result["skipped_keys"] == skipped_keys
    assert result["evicted_keys"] == evicted_keys


@pytest.mark.parametrize(
    "counter,count", [("failed_keys", 2), ("oom_keys", 2), ("cancelled_keys", 2), ("failed_keys", "2")]
)
@patch("motor.node_manager.core.services.memcache.migration.requests.get")
def test_done_with_incomplete_keys_is_not_reported_as_success(mock_get, monkeypatch, counter, count):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    mock_get.return_value = _response(
        {"success": True, "status": "done", "drain_id": "uuid-3", "skipped_keys": 1, "evicted_keys": 1, counter: count}
    )
    ls = _make_ls(migration_enabled=True).migration

    assert ls.query_drain("uuid-3")["state"] == "migration_failed"


@pytest.mark.parametrize(
    "counters",
    [
        {"failed_keys": True},
        {"oom_keys": False},
        {"cancelled_keys": -1},
        {"failed_keys": 1, "oom_keys": -1},
        {"failed_keys": 0.5},
        {"failed_keys": "invalid"},
    ],
)
@patch("motor.node_manager.core.services.memcache.migration.requests.get")
def test_done_rejects_invalid_failure_counters(mock_get, monkeypatch, counters):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    mock_get.return_value = _response({"status": "done", "drain_id": "uuid-3", **counters})
    ls = _make_ls(migration_enabled=True).migration

    with pytest.raises(RuntimeError, match="invalid memcache drain failure counter"):
        ls.query_drain("uuid-3")


@patch("motor.node_manager.core.services.memcache.migration.requests.post")
def test_cancel_drain_posts_explicit_uuid(mock_post, monkeypatch):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    mock_post.return_value = _response({"success": True, "status": "cancelling", "drain_id": "uuid-4"})
    ls = _make_ls(migration_enabled=True).migration

    result = ls.cancel_drain("uuid-4")

    assert result["status"] == "cancelling"
    assert mock_post.call_args.kwargs["json"] == {"drain_id": "uuid-4"}


@pytest.mark.parametrize("operation", ["query", "cancel"])
def test_drain_rejects_a_reply_for_another_uuid(monkeypatch, operation):
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta")
    service = _make_ls(migration_enabled=True).migration
    reply = _response({"success": True, "drain_id": "other-job", "status": "cancelling"})
    with (
        patch.object(migration.requests, "get", return_value=reply) as get,
        patch.object(migration.requests, "post", return_value=reply) as post,
    ):
        with pytest.raises(RuntimeError, match="different drain UUID"):
            if operation == "query":
                service.query_drain("requested-job")
            else:
                service.cancel_drain("requested-job")
    assert get.call_count == int(operation == "query")
    assert post.call_count == int(operation == "cancel")


def test_parallel_submissions_share_one_ack_while_another_job_can_be_queried_and_cancelled(
    monkeypatch,
    tmp_path,
):
    uid = "source"
    monkeypatch.setenv("POD_UID", uid)
    monkeypatch.setenv("POD_IP", "10.0.0.4")
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    service = _make_ls(migration_enabled=True).migration
    monkeypatch.setattr(service, "drain_inventory", lambda **_: {"ranks": [4]})
    receipt_pending, release_receipt = Event(), Event()
    duplicate_started = Event()

    def post(url, *, json, timeout):
        if url.endswith("/cancel"):
            assert json == {"drain_id": "existing-job"}
            return _response({"success": True, "drain_id": "existing-job", "status": "cancelling"})
        assert url == "http://meta/api/v1/drain_jobs"
        receipt_pending.set()
        assert release_receipt.wait(10)
        return _response({"success": True, "drain_id": DRAIN_UUID})

    def submit_again():
        duplicate_started.set()
        return service.submit_directed_drain("op", uid, ["peer"], None)

    send = MagicMock(side_effect=post)
    monkeypatch.setattr(migration.requests, "post", send)
    get = MagicMock(
        side_effect=[
            _response({"success": True, "drain_id": "existing-job", "status": status})
            for status in ("running", "cancelled")
        ]
    )
    monkeypatch.setattr(migration.requests, "get", get)
    with ThreadPoolExecutor(max_workers=3) as workers:
        first = workers.submit(service.submit_directed_drain, "op", uid, ["peer"], None)
        try:
            assert receipt_pending.wait(5)
            duplicate = workers.submit(submit_again)
            assert duplicate_started.wait(5)
            assert workers.submit(service.query_drain, "existing-job").result(timeout=5)["status"] == "running"
            ack = workers.submit(service.cancel_drain, "existing-job").result(timeout=5)
            assert ack["status"] == "cancelling"
            get.assert_called_once()
        finally:
            release_receipt.set()
        assert first.result(timeout=5) == duplicate.result(timeout=5)
        assert first.result()["drain_id"] == DRAIN_UUID

    assert service.query_drain("existing-job")["status"] == "cancelled"
    assert [call.kwargs["params"] for call in get.call_args_list] == [{"drain_id": "existing-job"}] * 2
    assert [call.args[0] for call in send.call_args_list] == [
        "http://meta/api/v1/drain_jobs",
        "http://meta/api/v1/drain_jobs/cancel",
    ]


@pytest.mark.parametrize("first_outcome", ["http_rejected", "explicit_rejection", "unknown", "invalid_id"])
def test_directed_drain_retries_only_a_definite_submission_rejection(monkeypatch, tmp_path, first_outcome):
    uid = "uid-4"
    monkeypatch.setenv("POD_UID", uid)
    monkeypatch.setenv("POD_IP", "10.0.0.4")
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta:50090")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    service = _make_ls(migration_enabled=True).migration
    monkeypatch.setattr(service, "drain_inventory", lambda **_: {"ranks": [4]})
    if first_outcome == "http_rejected":
        first = requests.Response()
        first.status_code = 400
        error = requests.HTTPError
    elif first_outcome == "explicit_rejection":
        first = _response({"success": False, "status": "error", "drain_id": ""})
        error = DrainSubmissionRejected
    elif first_outcome == "invalid_id":
        first = _response({"success": True, "drain_id": "not-a-uuid"})
        error = RuntimeError
    else:
        first = requests.Timeout("submission acknowledgement lost")
        error = requests.Timeout
    post = MagicMock(side_effect=[first, _response({"success": True, "drain_id": DRAIN_UUID})])
    monkeypatch.setattr(migration.requests, "post", post)

    with pytest.raises(error):
        service.submit_directed_drain("op", uid, ["peer"], None)
    if first_outcome in ("unknown", "invalid_id"):
        with pytest.raises(RuntimeError, match="unacknowledged"):
            service.submit_directed_drain("op", uid, ["peer"], None)
        post.assert_called_once()
    else:
        first_success = service.submit_directed_drain("op", uid, ["peer"], None)
        assert service.submit_directed_drain("op", uid, ["peer"], None) == first_success
        assert first_success["drain_id"] == DRAIN_UUID
        assert post.call_count == 2


@pytest.fixture
def scale_in_service(monkeypatch, tmp_path):
    # NodeManager loads its config when the transport class is first imported.
    config_file = tmp_path / "user_config.json"
    config_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ROLE", "decode")
    monkeypatch.setenv("USER_CONFIG_PATH", str(config_file))
    from motor.node_manager.api_client import controller_api_client

    monkeypatch.setenv("POD_UID", "uid-4")
    monkeypatch.setenv("POD_IP", "source")
    monkeypatch.setenv("MMC_DRAIN_API_URL", "http://meta")
    monkeypatch.setenv("MMC_LOCAL_SERVICE_NODE_LABEL", "source")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    service = _make_ls(migration_enabled=True, local_service_mode="standalone")
    plan = {"source_uid": "uid-4", "src_ranks": [4], "targets": ["peer"], "dst_ranks": [1]}
    service._ls_process = MagicMock(pid=123, poll=MagicMock(return_value=None))
    service._ls_rank_directory = SimpleNamespace(name=str(tmp_path))
    (tmp_path / "rank").write_text("123 4", encoding="ascii")
    transport = MagicMock()
    discovery = transport.__enter__.return_value.post
    discovery.return_value = plan

    def connect(*, address, timeout):
        assert address == "controller" and 0 < timeout <= 30
        discovery.rpc_timeout = timeout
        return transport

    monkeypatch.setattr(
        controller_api_client.ControllerApiClient, "_generate_client_args", lambda: {"address": "controller"}
    )
    monkeypatch.setattr(controller_api_client, "SafeHTTPSClient", connect)
    return service.migration, plan, discovery


@pytest.mark.parametrize(
    "native,state",
    [("done", "migration_completed"), ("failed", "migration_failed"), ("cancelled", "migration_cancelled")],
)
def test_prestop_waits_for_native_terminal_state_without_scanning_keys(monkeypatch, scale_in_service, native, state):
    service, _, discovery = scale_in_service
    post = MagicMock(return_value=_response({"success": True, "drain_id": DRAIN_UUID}))
    replies = iter([requests.Timeout("lost status"), "running", native])

    def query(url, *, params, timeout):
        assert url == "http://meta/api/v1/drain_jobs/query" and params == {"drain_id": DRAIN_UUID}
        assert 0 < timeout <= 5
        value = next(replies)
        if isinstance(value, Exception):
            raise value
        return _response({"status": value, "drain_id": DRAIN_UUID})

    monkeypatch.setattr(migration.requests, "get", query)
    monkeypatch.setattr(migration.requests, "post", post)
    result = service.prepare_local_exit("uid-4", True, 30)
    assert (result["source_uid"], result["drain_id"], result["state"]) == ("uid-4", DRAIN_UUID, state)
    discovery.assert_called_once()
    budget = discovery.rpc_timeout
    assert 10 < budget <= 30
    assert discovery.call_args.args[1] == {"source_ip": "source", "source_uid": "uid-4", "timeout_sec": budget}
    post.assert_called_once()
    assert post.call_args.kwargs["json"] == {"node_label": "source", "target_node_labels": ["peer"]}


@pytest.mark.parametrize("accepted_during_planning", [False, True])
def test_prestop_reuses_a_reconfiguration_receipt(monkeypatch, tmp_path, scale_in_service, accepted_during_planning):
    service, plan, discovery = scale_in_service
    record = tmp_path / "motor-drain-uid-4" / "operation.json"

    def save_receipt(*args):
        record.parent.mkdir()
        record.write_text(json.dumps({"response": {"drain_id": DRAIN_UUID}}), encoding="utf-8")
        return plan

    if accepted_during_planning:
        discovery.side_effect = save_receipt
    else:
        save_receipt()
    query = MagicMock(
        side_effect=[_response({"status": state, "drain_id": DRAIN_UUID}) for state in ("running", "done")]
    )
    monkeypatch.setattr(migration.requests, "get", query)
    monkeypatch.setattr(migration.requests, "post", lambda *args, **kwargs: pytest.fail("unexpected submit or cancel"))
    result = service.prepare_local_exit("uid-4", accepted_during_planning, 5)
    assert (result["drain_id"], result["state"]) == (DRAIN_UUID, "migration_completed")
    assert query.call_count == 2
    assert discovery.call_count == int(accepted_during_planning)


@pytest.mark.parametrize("completes", [True, False])
def test_prestop_preserves_source_for_entire_budget(monkeypatch, tmp_path, scale_in_service, completes):
    from motor.common.utils import kv_migration

    service, _, discovery = scale_in_service
    record = tmp_path / "motor-drain-uid-4" / "operation.json"
    record.parent.mkdir()
    record.write_text(json.dumps({"response": {"drain_id": DRAIN_UUID}}))
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda sec: now.__setitem__(0, now[0] + sec))
    monkeypatch.setattr(kv_migration, "time", clock)
    monkeypatch.setattr(migration, "time", clock)
    cancelled = Event()

    def query(drain_id, timeout):
        assert drain_id == DRAIN_UUID and 0 < timeout <= 30 - now[0]
        state = "migration_completed" if completes and now[0] >= 29.5 else "migrating"
        return {"state": state, "drain_id": drain_id}

    def cancel(drain_id, timeout):
        assert now[0] == 30 and drain_id == DRAIN_UUID and timeout == 1
        cancelled.set()

    monkeypatch.setattr(service, "query_drain", query)
    monkeypatch.setattr(service, "cancel_drain", cancel)
    if completes:
        assert service.prepare_local_exit("uid-4", False, 30)["state"] == "migration_completed"
        assert 29.5 <= now[0] < 30 and not cancelled.is_set()
    else:
        with pytest.raises(TimeoutError, match=DRAIN_UUID):
            service.prepare_local_exit("uid-4", False, 30)
        assert now[0] == 30 and cancelled.wait(timeout=2)
    discovery.assert_not_called()


def test_invalid_saved_receipt_blocks_both_paths_without_resubmitting(monkeypatch, tmp_path, scale_in_service):
    service, _, discovery = scale_in_service
    record = tmp_path / "motor-drain-uid-4" / "operation.json"
    record.parent.mkdir()
    record.write_text(json.dumps({"intent": {"operation_id": "exit-uid-4"}, "response": {"drain_id": "bad"}}))
    post = MagicMock()
    monkeypatch.setattr(migration.requests, "post", post)
    with pytest.raises(RuntimeError, match="UUID"):
        service.prepare_local_exit("uid-4", True, 5)
    with pytest.raises(RuntimeError, match="UUID"):
        service.submit_directed_drain("exit-uid-4", "uid-4", ["peer"], None)
    post.assert_not_called()
    discovery.assert_not_called()


@pytest.mark.parametrize(
    "uid,drained,changes,error",
    [
        ("another-pod", True, {}, "UID"),
        ("uid-4", False, {}, "until requests drain"),
        ("uid-4", True, {"targets": [], "dst_ranks": []}, "No verified provider exit targets"),
        ("uid-4", True, {"src_ranks": [7]}, "Source identity changed"),
    ],
)
def test_prestop_requires_source_identity_drained_requests_and_verified_targets(
    monkeypatch, scale_in_service, uid, drained, changes, error
):
    service, plan, discovery = scale_in_service
    post = MagicMock()
    monkeypatch.setattr(migration.requests, "post", post)
    plan.update(changes)
    with pytest.raises(ValueError, match=error):
        service.prepare_local_exit(uid, drained, 5)
    if not drained or uid != "uid-4":
        discovery.assert_not_called()
    post.assert_not_called()


def test_prestop_does_not_resubmit_after_acknowledgement_is_lost(monkeypatch, scale_in_service):
    service, _, discovery = scale_in_service
    post = MagicMock(side_effect=requests.Timeout("no submission response"))
    monkeypatch.setattr(migration.requests, "post", post)
    with pytest.raises(requests.Timeout, match="no submission response"):
        service.prepare_local_exit("uid-4", True, 5)
    with pytest.raises(RuntimeError, match="no acknowledged UUID"):
        service.prepare_local_exit("uid-4", True, 5)
    post.assert_called_once()
    discovery.assert_called_once()


@pytest.mark.parametrize("journal", ["none", "accepted", "unknown", "corrupt"])
def test_exit_planning_rejection_rechecks_concurrent_receipt(monkeypatch, tmp_path, scale_in_service, journal):
    from motor.node_manager.core.services.memcache.migration import DrainNotStarted

    service, _, discovery = scale_in_service
    record = tmp_path / "motor-drain-uid-4" / "operation.json"

    def no_targets(*args, **kwargs):
        if journal != "none":
            record.parent.mkdir(exist_ok=True)
            content = {"response": {"drain_id": DRAIN_UUID}} if journal == "accepted" else {"intent": {}}
            record.write_text("broken" if journal == "corrupt" else json.dumps(content), encoding="utf-8")
        return {"source_uid": "uid-4", "src_ranks": [4], "targets": [], "dst_ranks": []}

    discovery.side_effect = no_targets
    post = MagicMock()
    monkeypatch.setattr(migration.requests, "post", post)
    monkeypatch.setattr(
        migration.requests, "get", lambda *_, **__: _response({"status": "done", "drain_id": DRAIN_UUID})
    )
    if journal == "accepted":
        assert service.prepare_local_exit("uid-4", True, 1)["state"] == "migration_completed"
    else:
        expected = {"none": DrainNotStarted, "unknown": RuntimeError, "corrupt": ValueError}[journal]
        with pytest.raises(expected) as error:
            service.prepare_local_exit("uid-4", True, 1)
        assert isinstance(error.value, DrainNotStarted) == (journal == "none")
        if journal == "none":
            with pytest.raises(DrainNotStarted):
                service.prepare_local_exit("uid-4", True, 1)
            with pytest.raises(RuntimeError, match="another operation"):
                service.submit_directed_drain("exit-uid-4", "uid-4", ["peer"], None)
    post.assert_not_called()
