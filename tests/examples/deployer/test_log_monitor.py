# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You can obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import importlib.util


def _load_log_monitor():
    spec = importlib.util.spec_from_file_location("log_monitor", "examples/deployer/log_collect/log_monitor.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_failed_reconnect_keeps_existing_log(tmp_path):
    """A stream failure must not remove history collected before the failure."""
    module = _load_log_monitor()
    monitor = module.LogMonitor()
    monitor.exit_flag.set()
    module.g_target_log = str(tmp_path)
    log_file = tmp_path / "pod.log"
    log_file.write_text("history\n", encoding="utf-8")
    monitor._remove_failed_empty_log(str(log_file), existed_before_pull=True)

    assert log_file.read_text(encoding="utf-8") == "history\n"


def test_failed_new_empty_log_is_removed(tmp_path):
    """An empty file from a failed first pull should not consume a log slot."""
    module = _load_log_monitor()
    log_file = tmp_path / "pod.log"
    log_file.touch()
    module.LogMonitor._remove_failed_empty_log(str(log_file), existed_before_pull=False)
    assert not log_file.exists()


def test_pod_list_without_service_is_the_whole_namespace():
    module = _load_log_monitor()
    assert module.pod_list_command("kubectl", "mindie-motor") == [
        "kubectl",
        "get",
        "pods",
        "-n",
        "mindie-motor",
        "-o",
        "wide",
    ]


def test_pod_list_with_service_selects_that_service_only():
    module = _load_log_monitor()
    command = module.pod_list_command("kubectl", "mindie-motor", "service2")
    assert command[command.index("-l") + 1] == "motor.mindie.io/service=service2"
    assert "-n" in command and "mindie-motor" in command


def test_monitor_title_and_stop_file_keep_services_apart():
    module = _load_log_monitor()
    assert module.monitor_process_title("mindie-motor") == "log_monitor:mindie-motor"
    assert module.monitor_process_title("mindie-motor", "service1") == "log_monitor:mindie-motor:service1"
    assert module.stop_file_name("mindie-motor", "service1") == "stop_log_mindie-motor_service1"
    assert module.stop_file_name("mindie-motor", "service2") != module.stop_file_name("mindie-motor", "service1")
