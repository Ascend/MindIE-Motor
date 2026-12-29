# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import importlib.util
import sys
from argparse import Namespace
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest
from urllib3.exceptions import HTTPError


_MODULE_PATH = (
    Path(__file__).parents[3] / "examples" / "features" / "fault_tolerance" / "ras_monitor" / "ras_monitor.py"
)
_SPEC = importlib.util.spec_from_file_location("ras_monitor", _MODULE_PATH)
ras_monitor = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = ras_monitor
_SPEC.loader.exec_module(ras_monitor)


def test_resolve_model_name_for_pd_separation_and_mixed_deployment() -> None:
    prefill = {"engine_config": {"served_model_name": "prefill-model"}}
    union = {"engine_type": "sglang", "engine_config": {"served-model-name": "union-model"}}
    assert ras_monitor.resolve_model_name({"motor_engine_prefill_config": prefill}) == "prefill-model"
    assert ras_monitor.resolve_model_name({"motor_engine_union_config": union}) == "union-model"
    config = {"motor_engine_prefill_config": prefill, "motor_engine_union_config": union}
    assert ras_monitor.resolve_model_name(config) == "prefill-model"
    assert ras_monitor.resolve_model_name(config | {"motor_engine_prefill_config": None}) == "union-model"
    config["motor_deploy_config"] = {"hybrid_instances_num": 0}
    assert ras_monitor.resolve_model_name(config) == "union-model"


def _params() -> ras_monitor.CheckParams:
    return ras_monitor.CheckParams(
        with_cert=False,
        model_name="test",
        input_content="test",
        coordinator_port="1025",
        coordinator_obs_port="1027",
        namespace="test",
        coordinator_ip="127.0.0.1",
    )


@pytest.mark.parametrize("include_stop", [True, False])
def test_success_metrics_select_stop_finish_reason(include_stop: bool) -> None:
    lines = [
        '# HELP vllm:request_success_total Requests finished with stop or length.',
        'vllm:request_success_total{finished_reason="length",model_name="stop-model"} 20',
        'vllm:request_success_total{finished_reason="abort"} 3',
    ]
    if include_stop:
        lines.append('vllm:request_success_total{finished_reason="stop"} 100')
    pool = MagicMock()
    pool.request.return_value = MagicMock(status=200, data="\n".join(lines).encode())

    assert ras_monitor.get_metrics_values(pool, _params(), "request_success_total") == (100 if include_stop else -1,)


@pytest.mark.parametrize(
    ("status", "data", "expected"),
    [
        (200, b'{"ready":true}', True),
        (200, b'{"status":"ok","ready":false}', False),
        (503, b'{"ready":true}', None),
        (200, b'{"status":"ok"}', None),
        (200, b'{"ready":"false"}', None),
        (200, b'{"ready":0}', None),
        (200, b'["ready"]', None),
        (200, b"invalid json", None),
    ],
)
def test_query_coordinator_ready_requires_http_200_and_a_boolean(
    status: int,
    data: bytes,
    expected: bool | None,
) -> None:
    pool = MagicMock()
    pool.request.return_value = MagicMock(status=status, data=data)

    assert ras_monitor.query_coordinator_ready(pool, _params()) is expected
    pool.request.assert_called_once_with(
        "GET",
        "http://127.0.0.1:1026/readiness",
        timeout=5.0,
        redirect=False,
    )


def test_query_coordinator_ready_uses_custom_management_port_and_https_for_ipv6() -> None:
    pool = MagicMock()
    pool.request.return_value = MagicMock(status=200, data=b'{"ready":true}')
    params = replace(_params(), coordinator_ip="2001:db8::1", coordinator_api_mgmt_port="2026", with_cert=True)

    assert ras_monitor.query_coordinator_ready(pool, params) is True
    pool.request.assert_called_once_with(
        "GET",
        "https://[2001:db8::1]:2026/readiness",
        timeout=5.0,
        redirect=False,
    )


def test_query_coordinator_ready_reports_network_failure_as_unknown() -> None:
    pool = MagicMock()
    pool.request.side_effect = HTTPError("network down")

    assert ras_monitor.query_coordinator_ready(pool, _params()) is None


@pytest.mark.parametrize(
    ("status", "data", "current_metrics", "probe_first_window", "probe_recovers"),
    [
        pytest.param(200, b'{"ready":true}', (2, 0, 0), False, False, id="healthy-success"),
        pytest.param(200, b'{"ready":true}', (1, 0, 1), False, False, id="healthy-busy"),
        pytest.param(200, b'{"ready":true}', (2, -1, 0), False, False, id="missing-failures-success"),
        pytest.param(200, b'{"ready":true}', (1, -1, 1), False, False, id="missing-failures-busy"),
        pytest.param(200, b'{"ready":true}', (1, -1, 0), True, False, id="missing-failures-idle"),
        pytest.param(200, b'{"ready":false}', (1, -1, 1), True, False, id="missing-failures-unready"),
        pytest.param(200, b'{"ready":true}', (2, 0, -1), False, False, id="success-without-running-metric"),
        pytest.param(200, b'{"ready":false}', (2, 0, 0), True, False, id="unready-success"),
        pytest.param(503, b'{}', (1, 0, 1), True, False, id="unknown-busy"),
        pytest.param(200, b'{"ready":true}', (1, 1, 0), True, False, id="ready-failures"),
        pytest.param(200, b'{"ready":true}', (1, 0, 0), True, False, id="ready-idle"),
        pytest.param(200, b'{"ready":true}', (-1, -1, -1), True, False, id="missing-metrics"),
        pytest.param(200, b'{"ready":false}', (1, 1, 0), True, False, id="both-abnormal"),
        pytest.param(200, b'{"ready":true}', (0, 0, 0), False, False, id="counter-reset"),
        pytest.param(200, b'{"ready":false}', (0, 0, 0), True, False, id="unready-counter-reset"),
        pytest.param(200, b'{"ready":false}', (2, 0, 0), True, True, id="probe-recovery"),
    ],
)
def test_monitor_combines_readiness_and_metrics_at_window_end(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    data: bytes,
    current_metrics: tuple[int, int, int],
    probe_first_window: bool,
    probe_recovers: bool,
) -> None:
    elapsed = 0.0
    query_times = []

    def advance_time(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def readiness_response(*args, **kwargs):
        query_times.append(elapsed)
        return MagicMock(status=status, data=data)

    pool = MagicMock()
    pool.request.side_effect = readiness_response
    monkeypatch.setattr(ras_monitor, "parse_ras_monitor_args", lambda: (Namespace(coordinator_ip="127.0.0.1"), []))
    monkeypatch.setattr(ras_monitor, "resolve_user_config_path", lambda _: "user_config.json")
    monkeypatch.setattr(
        ras_monitor,
        "fetch_user_config",
        lambda _: {
            "motor_engine_prefill_config": {"engine_config": {"served_model_name": "test"}},
            "motor_coordinator_config": {"api_config": {"coordinator_api_mgmt_port": 2026}},
        },
    )
    monkeypatch.setattr(ras_monitor, "load_cert", lambda: None)
    monkeypatch.setattr(ras_monitor.urllib3, "PoolManager", MagicMock(return_value=pool))
    monkeypatch.setattr(ras_monitor.time, "sleep", advance_time)
    monkeypatch.setattr(ras_monitor, "check_service_status", MagicMock(return_value=True))
    metrics = [(1, 0, 0), current_metrics, (2, 0, 0), (2, 1, 0)]
    monkeypatch.setattr(ras_monitor, "get_metrics_values", MagicMock(side_effect=metrics))
    infer = MagicMock(side_effect=[True, False] if probe_recovers else [False])
    monkeypatch.setattr(ras_monitor, "infer_with_retry", infer)

    with pytest.raises(SystemExit) as result:
        ras_monitor.main()

    assert result.value.code == 1
    windows = 1 if probe_first_window and not probe_recovers else 2
    assert elapsed == windows * 300
    assert query_times == [300 * (i + 1) for i in range(windows)]
    pool.request.assert_called_with("GET", "http://127.0.0.1:2026/readiness", timeout=5.0, redirect=False)
    assert infer.call_count == (2 if probe_recovers else 1)
    infer.assert_called_with(pool, ANY, 5, 180)
    assert infer.call_args.args[1].namespace == ""


def test_build_deploy_cmd_appends_supported_no_step_and_skip_check():
    with (
        patch.object(ras_monitor, "deploy_supports_nostep", return_value=True),
        patch.object(ras_monitor, "deploy_supports_skip_check", return_value=True),
    ):
        cmd = ras_monitor.build_deploy_cmd(["--config_dir", "config"])

    assert cmd == ["python3", "deploy.py", "--config_dir", "config", "--nostep", "--skip-check"]


def test_build_deploy_cmd_omits_flags_unsupported_by_older_deploy():
    with (
        patch.object(ras_monitor, "deploy_supports_nostep", return_value=False),
        patch.object(ras_monitor, "deploy_supports_skip_check", return_value=False),
    ):
        cmd = ras_monitor.build_deploy_cmd(["--config_dir", "config"])

    assert cmd == ["python3", "deploy.py", "--config_dir", "config"]


def test_build_deploy_cmd_does_not_duplicate_user_provided_flags():
    with (
        patch.object(ras_monitor, "deploy_supports_nostep", return_value=True),
        patch.object(ras_monitor, "deploy_supports_skip_check", return_value=True),
    ):
        cmd = ras_monitor.build_deploy_cmd(["--config_dir", "config", "--nostep", "--skip-check"])

    assert cmd.count("--nostep") == 1
    assert cmd.count("--skip-check") == 1


def _pod(name, pod_ip, ready=True, deleting=False):
    metadata = {"name": name}
    if deleting:
        metadata["deletionTimestamp"] = "2026-11-28T00:00:00Z"
    return {
        "metadata": metadata,
        "status": {"podIP": pod_ip, "containerStatuses": [{"ready": ready}]},
    }


_PODS = [
    _pod("service1-vllm-0-coordinator-0-aaa", "10.0.0.1"),
    _pod("service2-vllm-0-coordinator-0-bbb", "10.0.0.2"),
    _pod("service10-vllm-0-coordinator-0-ccc", "10.0.0.3"),
    _pod("service3-vllm-0-coordinator-0-ddd", "10.0.0.4", ready=False),
    _pod("service5-vllm-0-coordinator-0-eee", "10.0.0.5", deleting=True),
]


def test_choose_service_name_uses_the_only_service_and_rejects_several():
    assert ras_monitor.choose_service_name("", set()) == ""
    assert ras_monitor.choose_service_name("", {"service2"}) == "service2"
    assert ras_monitor.choose_service_name("service1", {"service1", "service2"}) == "service1"
    try:
        ras_monitor.choose_service_name("", {"service1", "service2"})
    except ValueError as exc:
        assert "pass --service" in str(exc)
    else:
        raise AssertionError("several services must be named explicitly")


def test_coordinator_ip_is_limited_to_the_named_service():
    with patch.object(ras_monitor, "kubectl_get_pods", return_value=_PODS):
        assert ras_monitor.fetch_ip_with_namespace_and_name("mindie-motor", "coordinator", "service1") == "10.0.0.1"
        assert ras_monitor.fetch_ip_with_namespace_and_name("mindie-motor", "coordinator", "service10") == "10.0.0.3"
        assert ras_monitor.fetch_ip_with_namespace_and_name("mindie-motor", "coordinator", "service3") == ""
        assert ras_monitor.fetch_ip_with_namespace_and_name("mindie-motor", "coordinator", "service5") == ""
        assert ras_monitor.is_mindie_service_detected("mindie-motor", "service2") is True
        assert ras_monitor.is_mindie_service_detected("mindie-motor", "service4") is False
        assert ras_monitor.pod_belongs_to_service("service10-vllm-0-coordinator-0-ccc", "service1") is False


def test_kubectl_get_pods_rejects_unstructured_output():
    invalid = MagicMock(returncode=0, stdout="NAMESPACE NAME READY", stderr="")
    with (
        patch.object(ras_monitor.shutil, "which", return_value="kubectl"),
        patch.object(ras_monitor.subprocess, "run", return_value=invalid),
    ):
        try:
            ras_monitor.kubectl_get_pods("mindie-motor")
        except RuntimeError as exc:
            assert "Cannot parse pod list" in str(exc)
        else:
            raise AssertionError("unstructured kubectl output must not be parsed as an empty pod list")


def test_list_service_names_rejects_kubectl_failure():
    failed = MagicMock(returncode=1, stdout="", stderr="forbidden")
    with (
        patch.object(ras_monitor.shutil, "which", return_value="kubectl"),
        patch.object(ras_monitor.subprocess, "run", return_value=failed),
    ):
        try:
            ras_monitor.list_service_names("mindie-motor")
        except RuntimeError as exc:
            assert "forbidden" in str(exc)
        else:
            raise AssertionError("kubectl failure must not look like an unlabeled namespace")


def test_restart_adopts_the_new_service_and_leaves_the_sibling():
    assert ras_monitor.next_service_after_restart({"service1", "service2"}, "service2", {"service1", "service3"}) == (
        "service3"
    )
    assert ras_monitor.next_service_after_restart({"service1"}, "service1", {"service1"}) == "service1"


def test_restart_fails_when_delete_command_fails():
    with (
        patch.object(ras_monitor.os.path, "exists", return_value=True),
        patch.object(ras_monitor, "list_service_names", return_value={"service1", "service2"}),
        patch.object(ras_monitor.shutil, "which", return_value="bash"),
        patch.object(
            ras_monitor.subprocess, "run", side_effect=[MagicMock(returncode=0), MagicMock(returncode=1)]
        ) as run,
    ):
        try:
            ras_monitor.restart_service("mindie-motor", [], "service2")
        except RuntimeError as exc:
            assert "delete.sh failed" in str(exc)
        else:
            raise AssertionError("a failed delete must stop the restart")

    assert run.call_count == 2


def test_restart_retries_service_listing_before_adopting_new_service():
    with (
        patch.object(ras_monitor.os.path, "exists", return_value=True),
        patch.object(
            ras_monitor,
            "list_service_names",
            side_effect=[{"service1", "service2"}, RuntimeError("temporary"), {"service1", "service3"}],
        ),
        patch.object(ras_monitor.shutil, "which", return_value="bash"),
        patch.object(ras_monitor.subprocess, "run", return_value=MagicMock(returncode=0)),
        patch.object(ras_monitor, "build_deploy_cmd", return_value=["deploy"]),
        patch.object(ras_monitor, "is_mindie_service_detected", side_effect=[False, True]),
        patch.object(ras_monitor.time, "monotonic", side_effect=[0, 0, 10]),
        patch.object(ras_monitor.time, "sleep"),
    ):
        assert ras_monitor.restart_service("mindie-motor", [], "service2") == "service3"


def test_restart_times_out_instead_of_returning_deleted_service():
    with (
        patch.object(ras_monitor.os.path, "exists", return_value=True),
        patch.object(
            ras_monitor, "list_service_names", side_effect=[{"service1", "service2"}, {"service1"}, {"service1"}]
        ),
        patch.object(ras_monitor.shutil, "which", return_value="bash"),
        patch.object(ras_monitor.subprocess, "run", return_value=MagicMock(returncode=0)),
        patch.object(ras_monitor, "build_deploy_cmd", return_value=["deploy"]),
        patch.object(ras_monitor, "is_mindie_service_detected", return_value=False),
        patch.object(ras_monitor.time, "monotonic", side_effect=[0, 0, 180]),
        patch.object(ras_monitor.time, "sleep"),
    ):
        try:
            ras_monitor.restart_service("mindie-motor", [], "service2")
        except RuntimeError as exc:
            assert "did not produce a service" in str(exc)
        else:
            raise AssertionError("an adoption timeout must not return the deleted service")


def test_resolve_coordinator_ports_and_namespace() -> None:
    resolve_ports = ras_monitor.resolve_coordinator_ports
    ports = {"coordinator_obs_port": 9027, "coordinator_api_infer_port": " 009025 ", "coordinator_api_mgmt_port": 9026}
    assert resolve_ports({"motor_coordinator_config": None}) == (1027, 1025, 1026)
    assert resolve_ports({"motor_coordinator_config": {"api_config": ports}}) == (9027, 9025, 9026)
    for key, invalid, expected in (
        ("coordinator_obs_port", True, (1027, 9025, 9026)),
        ("coordinator_api_infer_port", "65536", (9027, 1025, 9026)),
        ("coordinator_api_mgmt_port", 0, (9027, 9025, 1026)),
    ):
        assert resolve_ports({"motor_coordinator_config": {"api_config": ports | {key: invalid}}}) == expected
    assert ras_monitor.resolve_namespace({}) is None
    assert ras_monitor.resolve_namespace({"motor_deploy_config": {}}) == "mindie-motor"
    assert ras_monitor.resolve_namespace({"motor_deploy_config": {"job_id": "my-ns-1"}}) == "my-ns-1"
    assert ras_monitor.resolve_namespace({"motor_deploy_config": {"job_id": "a" * 64}}) is None


def test_main_exits_on_invalid_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "user_config.json"
    monkeypatch.setattr(sys, "argv", ["ras_monitor.py", "--config", str(cfg)])
    monkeypatch.setattr(ras_monitor, "load_cert", lambda: None)
    monkeypatch.setattr(ras_monitor, "list_service_names", MagicMock(side_effect=AssertionError))
    for content in (
        "[]",
        '{"motor_deploy_config": {}, "motor_engine_prefill_config": null}',
        '{"motor_deploy_config": {"job_id": "X"}, "motor_engine_union_config": {"model_config": {"model_name": "m"}}}',
    ):
        cfg.write_text(content, encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            ras_monitor.main()
        assert exc.value.code == 1


@pytest.mark.parametrize("key", ["served_model_name", "served-model-name"])
def test_vllm_uses_primary_alias(key):
    section = {"engine_config": {"model": "/weights/model", key: ["glm", "glm-pro"]}}
    assert ras_monitor.resolve_model_name({"motor_engine_prefill_config": section}) == "glm"
