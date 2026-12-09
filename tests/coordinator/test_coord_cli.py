# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""One-command standalone startup and registration contracts."""

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.error import HTTPError

import pytest

from motor.coord import __main__ as cli
from motor.coord import bootstrap
from motor.coordinator import register


def test_two_instances_per_role_keep_group_boundaries():
    arguments = []
    for role, subnet in (("prefill", 1), ("decode", 2)):
        for node in (1, 3):
            arguments.extend([f"--{role}", f"10.0.{subnet}.{node}:8000,8001;10.0.{subnet}.{node + 1}:8000,8001"])
    args = cli.parse_args(arguments)
    groups = args.prefill + args.decode
    assert len(groups) == 4
    assert all(len(group.split(",")) == 4 for group in groups)
    assert groups[0] == "10.0.1.1:8000,10.0.1.1:8001,10.0.1.2:8000,10.0.1.2:8001"


@pytest.mark.parametrize(
    "group",
    [
        "",
        "bad:8000",
        "10.0.0.1:",
        "10.0.0.1:8,",
        "10.0.0.1:0",
        "10.0.0.1:65536",
        "10.0.0.1:1;",
        "10.0.0.1:1,01",
        "10.0.0.2:2",
    ],
)
def test_invalid_groups_fail_before_start(group, capsys):
    with pytest.raises(SystemExit):
        cli.parse_args(["--prefill", "10.0.0.2:2", "--decode", group])
    assert "--decode group 1" in capsys.readouterr().err


@pytest.mark.parametrize("use_template", [False, True])
def test_packaged_features_require_explicit_config(use_template):
    flags = ["--prefill", "127.0.0.1:7100", "--decode", "127.0.0.1:7200"]
    if use_template:
        template = Path(__file__).resolve().parents[2] / "packaging/coordinator/coordinator.json"
        flags.extend(["--config", str(template)])
    cfg = cli.load_config(cli.parse_args(flags))
    assert cfg.render_config.enable is use_template
    assert cfg.scheduler_config.uses_kv_cache_affinity() is use_template
    assert cfg.scheduler_config.kv_conductor_config.conductor_service == ("127.0.0.1" if use_template else "")


def test_both_roles_required():
    with pytest.raises(SystemExit):
        cli.parse_args(["--prefill", "127.0.0.1:8000"])


@pytest.mark.parametrize(
    "bad_model, flags, capability",
    [
        (False, [], "prefill_handoff_decode"),
        (False, ["--dispatch-mode", "cpcd"], "prefill_handoff_decode"),
        (False, ["--dispatch-mode", "cdp"], "concurrent_engine_sync"),
        (True, [], "prefill_handoff_decode"),
    ],
)
def test_registration_uses_one_complete_set_and_waits_for_readiness(monkeypatch, bad_model, flags, capability):
    payloads = []
    readiness = iter([False, True])
    membership_reads = []
    decode_attempts = iter([False, True])
    decode_replies = iter(["<html>", '{"data":{}}', '{"data":[null]}'])

    def http(method, url, body=None, timeout=10, headers=None):
        if url.endswith("/v1/models"):
            if ":7200/" in url and not next(decode_attempts, True):
                assert not payloads
                raise ConnectionRefusedError
            if ":7200/" in url and (invalid := next(decode_replies, None)) is not None:
                assert not payloads
                return 200, invalid
            models = ["local", "model", "alias"] if ":7100/" in url else ["alias", "model"]
            if bad_model and ":7101/" in url:
                models = ["other"]
            return 200, json.dumps({"data": [{"id": model} for model in models]})
        if url.endswith("/liveness"):
            return 200, "{}"
        if url.endswith("/instances/refresh"):
            assert method == "POST"
            payloads.append(body)
            return 200, "{}"
        if url.endswith("/instances"):
            membership_reads.append(url)
            if payloads and len(membership_reads) == 2:
                raise ConnectionResetError
            if payloads and len(membership_reads) == 3:
                raise HTTPError(url, 503, "unavailable", {}, None)
            instances = payloads[0]["instances"] if payloads and len(membership_reads) > 4 else []
            return 200, json.dumps({"instances": instances})
        assert url.endswith("/readiness")
        return 200, json.dumps({"ready": next(readiness)})

    monkeypatch.setattr(register, "http_json", http)
    monkeypatch.setattr(bootstrap.time, "sleep", lambda _: None)
    argv = ["--prefill", "127.0.0.1:7100,127.0.0.1:7101", "--decode", "127.0.0.1:7200"]
    mode = cli.parse_args(["--prefill", "127.0.0.1:7100", "--decode", "127.0.0.1:7200", *flags]).dispatch_mode
    settings = dict(
        prefill=[argv[1]],
        decode=[argv[3]],
        mgmt_port=1026,
        host="127.0.0.1",
        port=8000,
        timeout=5,
        dispatch_mode=mode,
        api_key_file="",
        infer_tls={},
        callbacks=[],
        render_names=[],
        render_address=None,
        conductor_address=None,
    )
    if bad_model:
        with pytest.raises(ValueError, match="check --served-model-name"):
            bootstrap.main(settings)
        assert not payloads
        return
    bootstrap.main(settings)
    assert len(payloads) == 1
    assert payloads[0]["event"] == "set"
    assert all(item["dispatch_capabilities"] == [capability] for item in payloads[0]["instances"])
    assert all(item["model_name"] == "model" for item in payloads[0]["instances"])
    assert len(membership_reads) == 6
    assert [item["id"] for item in payloads[0]["instances"]] == [
        register.derive_instance_id("prefill", argv[1]),
        register.derive_instance_id("decode", argv[3]),
    ]


def test_membership_probe_rejects_invalid_credentials(monkeypatch):
    error = HTTPError("http://localhost/instances", 401, "unauthorized", {}, None)
    monkeypatch.setattr(register, "http_json", Mock(side_effect=error))
    with pytest.raises(SystemExit, match="HTTP 401"):
        bootstrap.registered_topology("http://localhost", {})


@pytest.mark.asyncio
async def test_registration_failure_stops_daemon_and_uses_allocated_port(monkeypatch, tmp_path):
    args = cli.parse_args(["--prefill", "127.0.0.1:7100", "--decode", "127.0.0.1:7101"])
    config = cli.load_config(args)
    config.api_config.coordinator_api_mgmt_port = 11000
    monkeypatch.setattr("motor.coord.components.preflight", lambda _: None)
    released = asyncio.Event()

    async def run():
        try:
            await asyncio.Future()
        finally:
            released.set()

    monkeypatch.setattr(
        "motor.coordinator.daemon.coordinator_daemon.CoordinatorDaemon", Mock(return_value=Mock(run=run))
    )
    listener = Mock(return_value=nullcontext(Mock()))
    monkeypatch.setattr(cli.socket, "create_server", listener)
    registration = AsyncMock(side_effect=RuntimeError("registration failed"))
    monkeypatch.setattr(cli, "register_topology", registration)
    with pytest.raises(RuntimeError, match="registration failed"):
        await cli.run_services(args, config, tmp_path)
    assert released.is_set()
    assert config.scheduler_config.enable_pd_separation_fallback_to_hybrid is False
    listener.assert_called_once_with(("127.0.0.1", 11000))
    assert registration.await_args.args[0]["mgmt_port"] == 11000


@pytest.mark.asyncio
async def test_registration_keeps_waiting_for_engines(monkeypatch):
    worker = Mock(returncode=None)
    stopped = asyncio.Event()

    async def wait():
        await stopped.wait()
        worker.returncode = 0
        return 0

    worker.wait = wait
    worker.kill.side_effect = stopped.set
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=worker))
    asyncio.get_running_loop().call_later(0.06, stopped.set)
    worker.stdin.drain = AsyncMock()
    await cli.register_topology({"timeout": 0.02})
    worker.kill.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host, base, message",
    [("0.0.0.0", 12000, "POD_IP"), ("127.0.0.1", 0, "base_port"), ("127.0.0.1", 65535, "base_port")],
)
async def test_invalid_cdp_callback_rejected_before_binding(monkeypatch, tmp_path, host, base, message):
    args = cli.parse_args(["--prefill", "127.0.0.1:7100", "--decode", "127.0.0.1:7200", "--dispatch-mode", "cdp"])
    config = Mock()
    config.mgmt_tls_config.enable_tls = False
    config.inference_workers_config.num_workers = 2
    config.inference_workers_config.worker_metaserver_base_port = base
    monkeypatch.setattr("motor.coordinator.process.inference_manager.metaserver_bind_host", lambda _: host)
    with pytest.raises(ValueError, match=message):
        await cli.run_services(args, config, tmp_path)


def test_conductor_requires_each_prefill_rank(monkeypatch):
    workers = {"workers": [{"instance_id": "P", "endpoints": {"0": {}}}]}
    monkeypatch.setattr(register, "http_json", Mock(return_value=(200, json.dumps(workers))))
    required = {("P", 0): "10.0.0.1:8000", ("P", 1): "10.0.0.1:8001"}
    assert bootstrap.missing_registrations("localhost:13333", required, 1) == ["10.0.0.1:8001"]


@pytest.mark.parametrize("wrapped", [False, True])
def test_config_merge_and_environment_isolation(tmp_path, monkeypatch, wrapped):
    monkeypatch.setenv("USER_CONFIG_PATH", str(tmp_path / "unused.json"))
    path = tmp_path / "chosen.json"
    config = {"api_config": {"coordinator_api_infer_port": 8000}}
    path.write_text(json.dumps({"motor_coordinator_config": config} if wrapped else config))
    flags = ["--prefill", "127.0.0.1:7100", "--decode", "127.0.0.1:7200", "--host", "127.0.0.3", "--port", "9000"]
    effective = cli.load_config(cli.parse_args([*flags, "--config", str(path)]))
    assert effective.api_config.coordinator_api_host == "127.0.0.3"
    assert effective.api_config.coordinator_api_infer_port == 8000
    assert not effective.scheduler_config.enable_pd_separation_fallback_to_hybrid
    assert cli.load_config(cli.parse_args(flags)).api_config.coordinator_api_infer_port == 9000


@pytest.mark.parametrize(
    "document",
    [
        None,
        "",
        "{",
        '{"render_confg": {}}',
        '{"render_config":{"endpoint":{"port":0}}}',
        '{"render_config":{"endpoint":{"port":65536}}}',
        '{"render_config": {"enable": "true"}}',
        '{"motor_coordinator_config": {}, "api_config": {}}',
        '{"scheduler_config": {"enable_pd_separation_fallback_to_hybrid": true}}',
    ],
)
def test_invalid_config_identifies_the_file(tmp_path, document):
    path = tmp_path / "invalid.json"
    if document is not None:
        path.write_text(document)
    args = cli.parse_args(["--prefill", "127.0.0.1:7100", "--decode", "127.0.0.1:7200", "--config", str(path)])
    with pytest.raises(ValueError, match="invalid.json"):
        cli.load_config(args)
