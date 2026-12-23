# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""ras_monitor.py 的 IO/运行时层单测。

纯决策逻辑（vLLM 别名解析、指标 stop 过滤、readiness payload 校验、deploy 命令拼装、
service 记账）由同目录 test_ras_monitor.py 覆盖，本文件只补其未覆盖的分支，不重复断言。
外部效果（kubectl/subprocess/TLS/urllib3/getpass/time）全部 mock，用例跨平台确定性运行。
"""

import importlib.util
import json
import os
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ras_monitor",
    Path(__file__).parents[3] / "examples" / "features" / "fault_tolerance" / "ras_monitor" / "ras_monitor.py",
)
rm = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = rm
_SPEC.loader.exec_module(rm)

_PARAMS = dict(
    with_cert=False,
    model_name="test-model",
    input_content="hi",
    coordinator_port="1025",
    coordinator_obs_port="1027",
    namespace="job-1",
    coordinator_ip="10.0.0.1",
)


def params(**overrides):
    return rm.CheckParams(**{**_PARAMS, **overrides})


def user_config(api_config=None):
    return {
        "motor_deploy_config": {"job_id": "job-1"},
        "motor_coordinator_config": {"api_config": api_config} if api_config else {},
        "motor_engine_prefill_config": {"engine_config": {"served_model_name": "test-model"}},
    }


class Resp:
    def __init__(self, status=200, data=b"{}"):
        self.status, self.data = status, data


class Pool:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0) if self.responses else Resp()
        if isinstance(item, Exception):
            raise item  # pylint: disable=raising-non-exception
        return item


class Stop(Exception):
    """由 mock 抛出，用于跳出 main() 的常驻循环。"""


def test_format_address_and_service_matching():
    assert rm.format_address("10.0.0.1", "1025") == "10.0.0.1:1025"
    assert rm.format_address("2001:db8::1", "1025") == "[2001:db8::1]:1025"
    assert rm.format_address("[2001:db8::1]", "1025") == "[2001:db8::1]:1025"
    assert rm.format_address("localhost", "1025") == "localhost:1025"
    assert rm.pod_belongs_to_service("service1-vllm-0", "") is True


def test_resolve_coordinator_ip_prefers_explicit_then_looks_up_pods(monkeypatch):
    assert rm.resolve_coordinator_ip(params(coordinator_ip="10.1.1.1")) == "10.1.1.1"
    lookup = MagicMock(return_value="10.2.2.2")
    monkeypatch.setattr(rm, "fetch_ip_with_namespace_and_name", lookup)
    assert rm.resolve_coordinator_ip(params(coordinator_ip="", service_name="service2")) == "10.2.2.2"
    lookup.assert_called_once_with("job-1", "coordinator", "service2")


def test_resolve_model_name_branches_left_by_sibling():
    assert (
        rm.resolve_model_name(
            {"motor_engine_prefill_config": {"engine_type": "sglang", "engine_config": {"served-model-name": "sgl"}}}
        )
        == "sgl"
    )
    assert (
        rm.resolve_model_name(
            {"motor_engine_prefill_config": {"engine_type": "other", "engine_config": {"served_model_name": "eng"}}}
        )
        == "eng"
    )
    assert (
        rm.resolve_model_name(
            {"motor_engine_prefill_config": {"engine_type": "other", "model_config": {"model_name": "legacy"}}}
        )
        == "legacy"
    )
    assert (
        rm.resolve_model_name({"motor_engine_prefill_config": {"engine_config": {"model": "/weights"}}}) == "/weights"
    )
    assert rm.resolve_model_name({}, default="fallback") == "fallback"
    with pytest.raises(ValueError):
        rm.resolve_model_name({"motor_engine_prefill_config": {"engine_config": {"served_model_name": ["ok", "  "]}}})


@pytest.mark.parametrize(
    ("probe", "cache", "help_text", "expected"),
    [
        ("deploy_supports_nostep", "_DEPLOY_NOSTEP_SUPPORTED", "usage: deploy.py --nostep", True),
        ("deploy_supports_nostep", "_DEPLOY_NOSTEP_SUPPORTED", "usage: deploy.py", False),
        ("deploy_supports_skip_check", "_DEPLOY_SKIP_CHECK_SUPPORTED", "usage: deploy.py --skip-check", True),
        ("deploy_supports_skip_check", "_DEPLOY_SKIP_CHECK_SUPPORTED", "usage: deploy.py", False),
    ],
)
def test_deploy_capability_probes_cache_their_result(monkeypatch, probe, cache, help_text, expected):
    monkeypatch.setattr(rm, cache, None)
    monkeypatch.setattr(rm.shutil, "which", lambda _: "/usr/bin/python3")
    run = MagicMock(return_value=MagicMock(stdout="", stderr=help_text))
    monkeypatch.setattr(rm.subprocess, "run", run)
    assert getattr(rm, probe)() is expected
    assert getattr(rm, probe)() is expected
    assert run.call_count == 1


def test_kubectl_get_pods_reports_missing_binary_and_failures(monkeypatch):
    monkeypatch.setattr(rm.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="kubectl not found"):
        rm.kubectl_get_pods("job-1")
    monkeypatch.setattr(rm.shutil, "which", lambda _: "/usr/bin/kubectl")
    monkeypatch.setattr(
        rm.subprocess, "run", MagicMock(return_value=MagicMock(returncode=1, stdout="", stderr="forbidden"))
    )
    with pytest.raises(RuntimeError, match="Cannot list pods in job-1: forbidden"):
        rm.kubectl_get_pods("job-1")


@pytest.mark.parametrize("payload", [json.dumps({"items": "oops"}), json.dumps({"items": [1, 2]})])
def test_kubectl_get_pods_rejects_payload_shape_violations(monkeypatch, payload):
    monkeypatch.setattr(rm.shutil, "which", lambda _: "/usr/bin/kubectl")
    monkeypatch.setattr(
        rm.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0, stdout=payload, stderr=""))
    )
    with pytest.raises(RuntimeError, match="Cannot parse pod list"):
        rm.kubectl_get_pods("job-1")


def test_kubectl_get_pods_and_service_names_return_data(monkeypatch):
    items = [{"metadata": {"name": "service1-vllm-0"}}]
    monkeypatch.setattr(rm.shutil, "which", lambda _: "/usr/bin/kubectl")
    monkeypatch.setattr(
        rm.subprocess,
        "run",
        MagicMock(return_value=MagicMock(returncode=0, stdout=json.dumps({"items": items}), stderr="")),
    )
    assert rm.kubectl_get_pods("job-1") == items
    monkeypatch.setattr(
        rm.subprocess,
        "run",
        MagicMock(return_value=MagicMock(returncode=0, stdout="service1 service2 <none>\n", stderr="")),
    )
    assert rm.list_service_names("job-1") == {"service1", "service2"}
    monkeypatch.setattr(rm.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="kubectl not found"):
        rm.list_service_names("job-1")


def test_load_cert_returns_none_when_files_are_absent(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert rm.load_cert() is None


@pytest.mark.parametrize("failure", ["permissive", "stat_error"])
def test_load_cert_rejects_untrusted_files(monkeypatch, tmp_path, failure):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "security").mkdir()
    for name in ("ca.pem", "cert.pem", "cert.key.pem"):
        (tmp_path / "security" / name).write_text("pem", encoding="utf-8")
    # os.path.exists() 建立在 os.stat() 之上，先固定存在性，确保走到权限校验分支。
    monkeypatch.setattr(rm.os.path, "exists", lambda path: True)
    real_stat = os.stat
    if failure == "stat_error":
        monkeypatch.setattr(rm.os, "stat", MagicMock(side_effect=OSError("stat denied")))
    else:
        monkeypatch.setattr(
            rm.os,
            "stat",
            lambda path, *a, **k: os.stat_result((0o100644,) + tuple(real_stat(path, *a, **k))[1:]),
        )
    assert rm.load_cert() is None


def test_load_cert_builds_context_when_permissions_are_tight(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "security").mkdir()
    for name in ("ca.pem", "cert.pem", "cert.key.pem"):
        (tmp_path / "security" / name).write_text("pem", encoding="utf-8")
    real_stat = os.stat
    context = MagicMock()
    monkeypatch.setattr(
        rm.os, "stat", lambda path, *a, **k: os.stat_result((0o100600,) + tuple(real_stat(path, *a, **k))[1:])
    )
    monkeypatch.setattr(rm, "create_default_context", MagicMock(return_value=context))
    monkeypatch.setattr(rm.getpass, "getpass", MagicMock(return_value="secret"))
    monkeypatch.setattr(rm.ctypes, "memset", MagicMock())
    assert rm.load_cert() is context
    context.load_cert_chain.assert_called_once_with(
        certfile=os.path.join("./security", "cert.pem"),
        keyfile=os.path.join("./security", "cert.key.pem"),
        password="secret",
    )


def test_resolve_user_config_path_branches(tmp_path):
    (tmp_path / "user_config.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required configuration"):
        rm.resolve_user_config_path([])
    for argv in (["--user_config_path"], ["--config_dir", "--oops"]):
        with pytest.raises(ValueError, match="requires a value"):
            rm.resolve_user_config_path(argv)
    ignored = ["--service", "service2", "--config_dir", str(tmp_path)]
    assert rm.resolve_user_config_path(ignored) == str(tmp_path / "user_config.json")
    explicit = ["--user_config_path", "explicit.json", "--config_dir", str(tmp_path)]
    assert rm.resolve_user_config_path(explicit) == "explicit.json"
    with pytest.raises(FileNotFoundError, match="user_config.json not found"):
        rm.resolve_user_config_path(["--config_dir", str(tmp_path / "missing")])


def test_fetch_user_config_returns_none_on_unreadable_input(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"motor_deploy_config": {"job_id": "job-1"}}), encoding="utf-8")
    assert rm.fetch_user_config(str(good))["motor_deploy_config"]["job_id"] == "job-1"
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert rm.fetch_user_config(str(bad)) is None
    assert rm.fetch_user_config(str(tmp_path / "missing.json")) is None


def test_check_service_status_covers_request_and_failure_paths(monkeypatch):
    with monkeypatch.context() as ctx:
        ctx.setattr(rm, "resolve_coordinator_ip", lambda p: "")
        assert rm.check_service_status(Pool(), params()) is False
    pool = Pool(Resp(200, b"{}"))
    assert rm.check_service_status(pool, params()) is True
    method, url, kwargs = pool.calls[0]
    assert (method, url) == ("POST", "http://10.0.0.1:1025/v1/completions")
    assert json.loads(kwargs["body"])["model"] == "test-model"
    assert kwargs["headers"] == {"Content-Type": "application/json"}
    assert rm.check_service_status(Pool(Resp(503, b"down")), params()) is False
    assert rm.check_service_status(Pool(OSError("connection refused")), params()) is False
    tls = Pool(Resp())
    assert rm.check_service_status(tls, params(with_cert=True)) is True
    assert tls.calls[0][1].startswith("https://")


def test_get_metrics_values_returns_sentinels_on_io_failures(monkeypatch):
    with monkeypatch.context() as ctx:
        ctx.setattr(rm, "resolve_coordinator_ip", lambda p: "")
        assert rm.get_metrics_values(Pool(), params(), "a", "b") == (-1, -1)
    assert rm.get_metrics_values(Pool(Resp(500, b"boom")), params(), "request_success_total") == (-1,)
    assert rm.get_metrics_values(Pool(OSError("down")), params(), "request_success_total") == (-1,)
    assert rm.get_metrics_values(
        Pool(Resp(data=b"vllm:num_requests_running unavailable")), params(), "num_requests_running"
    ) == (-1,)
    assert rm.get_metrics_values(Pool(Resp(data=b"vllm:other_metric 1")), params(), "num_requests_running") == (-1,)


def test_get_metrics_values_reads_the_obs_port():
    body = "\n".join(
        [
            "# HELP vllm:request_success_total",
            'vllm:request_success_total{finished_reason="stop"} 42',
            "vllm:num_requests_running 3",
        ]
    )
    pool = Pool(Resp(data=body.encode()))
    assert rm.get_metrics_values(pool, params(), "request_success_total", "num_requests_running") == (42, 3)
    assert pool.calls[0][1] == "http://10.0.0.1:1027/metrics"


def test_query_coordinator_ready_is_unknown_without_a_reachable_target(monkeypatch):
    with monkeypatch.context() as ctx:
        ctx.setattr(rm, "resolve_coordinator_ip", lambda p: "")
        assert rm.query_coordinator_ready(Pool(), params()) is None
    assert rm.query_coordinator_ready(Pool(OSError("no route")), params()) is None


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        ((1, 0, 0), (-1, 0, 0), "Success metrics unavailable"),
        ((1, 0, 0), (2, 0, 0), ""),
        ((2, 0, 0), (1, 0, 0), ""),
        ((1, 0, 0), (1, 1, 1), "Failure count increased without successful requests"),
        ((1, 0, 0), (1, 0, 0), "Service is idle"),
        ((1, 0, 0), (1, -1, 1), ""),
    ],
)
def test_metrics_probe_reason_branches(previous, current, expected):
    assert rm.metrics_probe_reason(previous, current) == expected


def test_infer_with_retry_accounting(monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr(rm.time, "sleep", sleep)
    monkeypatch.setattr(rm, "check_service_status", MagicMock(return_value=True))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(return_value=(0,)))
    assert rm.infer_with_retry(Pool(), params(), 5, 180) is True
    sleep.assert_not_called()

    monkeypatch.setattr(rm, "check_service_status", MagicMock(return_value=False))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(5,), (9,)]))
    assert rm.infer_with_retry(Pool(), params(), 3, 180) is True

    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(5,), (5,), (5,)]))
    assert rm.infer_with_retry(Pool(), params(), 2, 180) is False
    assert [call.args[0] for call in sleep.call_args_list] == [180, 180]


def test_restart_service_requires_delete_script(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rm.shutil, "which", lambda _: "bash")
    monkeypatch.setattr(rm.subprocess, "run", MagicMock())
    with pytest.raises(RuntimeError, match="delete.sh not found"):
        rm.restart_service("job-1", [], "service2")


def test_restart_service_legacy_mode_waits_then_redeploys(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "delete.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    monkeypatch.setattr(rm.shutil, "which", lambda _: "bash")
    monkeypatch.setattr(rm.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
    monkeypatch.setattr(rm, "build_deploy_cmd", lambda boot_args: ["python3", "deploy.py"])
    monkeypatch.setattr(rm, "is_mindie_service_detected", MagicMock(side_effect=[True, False, True]))
    sleep = MagicMock()
    monkeypatch.setattr(rm.time, "sleep", sleep)
    assert rm.restart_service("job-1", []) == ""
    sleep.assert_called_once_with(10)


def test_fault_exit_and_argument_parsing():
    with pytest.raises(SystemExit) as result:
        rm.record_docker_fault_and_exit(params(), "inference failed")
    assert result.value.code == 1
    args, boot_args = rm.parse_ras_monitor_args(
        ["--coordinator-ip", "10.0.0.9", "--service", "service2", "--config_dir", "cfg"]
    )
    assert (args.coordinator_ip, args.service, boot_args) == ("10.0.0.9", "service2", ["--config_dir", "cfg"])
    assert rm.parse_coordinator_ip(None) == ""
    assert rm.parse_coordinator_ip(" 10.0.0.9 ") == "10.0.0.9"
    assert rm.parse_coordinator_ip("[2001:db8::1]") == "2001:db8::1"
    with pytest.raises(SystemExit) as result:
        rm.parse_coordinator_ip("not-an-ip")
    assert result.value.code == 1


def _main_env(monkeypatch, tmp_path, coordinator_ip, service="", api_config=None, detected=None, present=None):
    """固定 main() 的全部协作者，只留编排逻辑本身。"""
    monkeypatch.chdir(tmp_path)
    uc_path = tmp_path / "user_config.json"
    uc_path.write_text(json.dumps(user_config(api_config)), encoding="utf-8")
    monkeypatch.setattr(
        rm,
        "parse_ras_monitor_args",
        lambda: (Namespace(coordinator_ip=coordinator_ip, service=service), ["--user_config_path", str(uc_path)]),
    )
    monkeypatch.setattr(rm, "load_cert", lambda: None)
    pool = Pool()
    monkeypatch.setattr(rm.urllib3, "PoolManager", MagicMock(return_value=pool))
    if detected is not None:
        monkeypatch.setattr(rm, "is_mindie_service_detected", MagicMock(side_effect=detected))
    if present is not None:
        monkeypatch.setattr(rm, "list_service_names", MagicMock(return_value=present))
    sleeps = []
    monkeypatch.setattr(rm.time, "sleep", sleeps.append)
    return pool, sleeps


def test_main_docker_mode_records_fault_and_exits(monkeypatch, tmp_path):
    pool, sleeps = _main_env(monkeypatch, tmp_path, "10.0.0.1")
    monkeypatch.setattr(rm, "check_service_status", MagicMock(return_value=True))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(1, 0, 0), (1, 1, 0)]))
    monkeypatch.setattr(rm, "query_coordinator_ready", MagicMock(return_value=False))
    infer = MagicMock(return_value=False)
    monkeypatch.setattr(rm, "infer_with_retry", infer)
    with pytest.raises(SystemExit) as result:
        rm.main()
    assert result.value.code == 1
    assert sleeps == [300]
    assert infer.call_args.args[0] is pool
    assert infer.call_args.args[2:] == (5, 180)


def test_main_default_ports_and_tls_pool(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    uc_path = tmp_path / "user_config.json"
    uc_path.write_text(json.dumps(user_config()), encoding="utf-8")
    monkeypatch.setattr(
        rm,
        "parse_ras_monitor_args",
        lambda: (Namespace(coordinator_ip="10.0.0.1", service=""), ["--user_config_path", str(uc_path)]),
    )
    context = MagicMock()
    monkeypatch.setattr(rm, "load_cert", lambda: context)
    seen = {}

    def fake_pool(**kwargs):
        seen.update(kwargs)
        return Pool()

    monkeypatch.setattr(rm.urllib3, "PoolManager", fake_pool)
    captured = {}

    def fake_check(http_pool_manager, checked):
        captured["params"] = checked
        return True

    monkeypatch.setattr(rm, "check_service_status", fake_check)
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(1, 0, 0), (1, 1, 0)]))
    monkeypatch.setattr(rm, "query_coordinator_ready", MagicMock(return_value=False))
    monkeypatch.setattr(rm, "infer_with_retry", MagicMock(return_value=False))
    monkeypatch.setattr(rm.time, "sleep", MagicMock())
    with pytest.raises(SystemExit):
        rm.main()
    assert captured["params"].coordinator_port == "1025"
    assert captured["params"].coordinator_obs_port == "1027"
    assert captured["params"].coordinator_api_mgmt_port == "1026"
    assert seen["ssl_context"] is context
    assert seen["assert_hostname"] is False
    assert seen["retries"] is False


def test_main_exits_when_several_services_are_unnamed(monkeypatch, tmp_path):
    _main_env(monkeypatch, tmp_path, None, present={"service1", "service2"}, detected=[True])
    with pytest.raises(SystemExit) as result:
        rm.main()
    assert result.value.code == 1


def test_main_waits_for_the_service_then_keeps_monitoring(monkeypatch, tmp_path):
    _, sleeps = _main_env(monkeypatch, tmp_path, None, present={"service1"}, detected=[False, True])
    monkeypatch.setattr(rm, "check_service_status", MagicMock(return_value=True))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(1, 0, 0), (1, 0, 0), Stop()]))
    monkeypatch.setattr(rm, "query_coordinator_ready", MagicMock(return_value=True))
    with pytest.raises(Stop):
        rm.main()
    assert sleeps == [10, 300]


def test_main_waits_for_a_named_service_while_listing_is_unavailable(monkeypatch, tmp_path):
    _main_env(monkeypatch, tmp_path, None, service="service2", detected=[False, False, True])
    present = MagicMock(side_effect=[RuntimeError("forbidden"), {"service2"}])
    monkeypatch.setattr(rm, "list_service_names", present)
    monkeypatch.setattr(rm, "check_service_status", MagicMock(return_value=True))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(1, 0, 0), (1, 0, 0), Stop()]))
    monkeypatch.setattr(rm, "query_coordinator_ready", MagicMock(return_value=True))
    with pytest.raises(Stop):
        rm.main()
    assert present.call_count == 2


def test_main_retries_readiness_before_monitoring(monkeypatch, tmp_path):
    _main_env(monkeypatch, tmp_path, "10.0.0.1")
    monkeypatch.setattr(rm, "check_service_status", MagicMock(side_effect=[False, True]))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(1, 0, 0), (1, 0, 0), Stop()]))
    monkeypatch.setattr(rm, "query_coordinator_ready", MagicMock(return_value=True))
    with pytest.raises(Stop):
        rm.main()


def test_main_restarts_the_service_and_adopts_its_new_name(monkeypatch, tmp_path):
    _main_env(monkeypatch, tmp_path, None, service="service2", detected=[True])
    monkeypatch.setattr(rm, "check_service_status", MagicMock(return_value=True))
    monkeypatch.setattr(rm, "get_metrics_values", MagicMock(side_effect=[(1, 0, 0), (1, 0, 0)]))
    monkeypatch.setattr(rm, "query_coordinator_ready", MagicMock(return_value=True))
    monkeypatch.setattr(rm, "infer_with_retry", MagicMock(return_value=False))
    restart = MagicMock(side_effect=Stop())
    monkeypatch.setattr(rm, "restart_service", restart)
    with pytest.raises(Stop):
        rm.main()
    assert restart.call_args.args[0] == "job-1"
    assert restart.call_args.args[2] == "service2"
