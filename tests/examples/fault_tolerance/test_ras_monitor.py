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
from pathlib import Path
from unittest.mock import MagicMock, patch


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


def _params(api_key: str = ""):
    return ras_monitor.CheckParams(
        with_cert=False,
        model_name="test",
        input_content="test",
        coordinator_port="1025",
        coordinator_obs_port="1027",
        namespace="test",
        coordinator_ip="127.0.0.1",
        management_api_key=api_key,
    )


def test_instances_are_all_unhealthy_requires_non_empty_strict_booleans():
    assert ras_monitor.instances_are_all_unhealthy({"instances": [{"healthy": False}]}) is True
    assert ras_monitor.instances_are_all_unhealthy({"instances": []}) is False
    assert ras_monitor.instances_are_all_unhealthy({"instances": [{"healthy": True}]}) is False
    assert ras_monitor.instances_are_all_unhealthy({"instances": [{"id": 1}]}) is False
    assert ras_monitor.instances_are_all_unhealthy({"instances": [{"healthy": 0}]}) is False


def test_query_all_instances_unhealthy_uses_observability_port_and_api_key():
    response = MagicMock(status=200, data=b'{"instances":[{"healthy":false}]}')
    pool = MagicMock()
    pool.request.return_value = response

    assert ras_monitor.query_all_instances_unhealthy(pool, _params("secret")) is True
    pool.request.assert_called_once_with(
        "GET",
        "http://127.0.0.1:1027/instances",
        headers={"X-Motor-Management-Key": "secret"},
    )


def test_query_failure_does_not_trigger_restart():
    pool = MagicMock()
    pool.request.side_effect = RuntimeError("network down")

    assert ras_monitor.query_all_instances_unhealthy(pool, _params()) is False


def test_two_consecutive_all_unhealthy_results_trigger_restart():
    with (
        patch.object(ras_monitor, "query_all_instances_unhealthy", return_value=True) as query,
        patch.object(ras_monitor.time, "sleep") as sleep,
    ):
        assert ras_monitor.wait_for_all_instances_unhealthy(MagicMock(), _params(), 300) is True

    assert query.call_count == 2
    sleep.assert_called_once_with(ras_monitor.INSTANCE_STATUS_POLL_INTERVAL)


def test_single_all_unhealthy_result_does_not_trigger_restart():
    with (
        patch.object(ras_monitor, "query_all_instances_unhealthy", side_effect=[True, False]) as query,
        patch.object(ras_monitor.time, "monotonic", side_effect=[0, 0, 10]),
        patch.object(ras_monitor.time, "sleep") as sleep,
    ):
        assert ras_monitor.wait_for_all_instances_unhealthy(MagicMock(), _params(), 10) is False

    assert query.call_count == 2
    sleep.assert_called_once_with(ras_monitor.INSTANCE_STATUS_POLL_INTERVAL)


def test_healthy_result_resets_consecutive_all_unhealthy_count():
    with (
        patch.object(ras_monitor, "query_all_instances_unhealthy", side_effect=[True, False, True, True]) as query,
        patch.object(ras_monitor.time, "monotonic", side_effect=[0, 0, 10, 20]),
        patch.object(ras_monitor.time, "sleep") as sleep,
    ):
        assert ras_monitor.wait_for_all_instances_unhealthy(MagicMock(), _params(), 40) is True

    assert query.call_count == 4
    assert sleep.call_count == 3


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
