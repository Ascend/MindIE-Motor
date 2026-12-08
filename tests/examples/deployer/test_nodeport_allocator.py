# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from lib.nodeport_allocator import (
    ClusterNodePort,
    PlannedNodePort,
    _purpose_for,
    allocate_free_ports,
    collect_cluster_nodeports,
    collect_planned_nodeports,
    find_conflicts,
    rewrite_yaml_nodeports,
    resolve_and_rewrite_nodeports,
    set_conflict_prompt_reader,
    write_nodeport_conflict_files,
)
from lib.generator import k8s_utils
from lib.utils import is_observability_service_name
import lib.constant as C


@pytest.fixture(autouse=True)
def _clear_conflict_prompt_reader():
    """The TUI installs a global prompt reader — never leak it across tests."""
    yield
    set_conflict_prompt_reader(None)


def _write_svc_yaml(path: Path, name: str, namespace: str, node_port: int, port: int = 1025) -> None:
    path.write_text(
        f"""apiVersion: v1
kind: Service
metadata:
  name: {name}
  namespace: {namespace}
spec:
  type: NodePort
  ports:
  - nodePort: {node_port}
    port: {port}
    targetPort: {port}
""",
        encoding="utf-8",
    )


def _write_infer_service_set_yaml(path: Path, namespace: str = "mindie") -> None:
    path.write_text(
        f"""apiVersion: mindcluster.huawei.com/v1
kind: InferServiceSet
metadata:
  name: vllm
  namespace: {namespace}
spec:
  replicas: 1
  template:
    roles:
    - name: coordinator
      services:
      - name: mindie-motor-coordinator-infer
        spec:
          type: NodePort
          ports:
          - nodePort: 31015
            port: 1025
            targetPort: 1025
      - name: mindie-motor-coordinator-obs
        spec:
          type: NodePort
          ports:
          - nodePort: 31017
            port: 1027
            targetPort: 1027
    - name: controller
      services:
      - name: mindie-motor-observability
        spec:
          type: NodePort
          ports:
          - nodePort: 31027
            port: 1027
            targetPort: 1027
""",
        encoding="utf-8",
    )


def test_collect_planned_nodeports(tmp_path: Path):
    yaml_path = tmp_path / "coord.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "mindie-a", 31015, 1025)
    planned = collect_planned_nodeports([str(yaml_path)])
    assert len(planned) == 1
    assert planned[0].port == 31015
    assert planned[0].purpose == "Coordinator infer"


def test_collect_planned_infer_service_set_nested(tmp_path: Path):
    yaml_path = tmp_path / "infer.yaml"
    _write_infer_service_set_yaml(yaml_path, "mindie-b")
    planned = collect_planned_nodeports([str(yaml_path)])
    ports = sorted(p.port for p in planned)
    assert ports == [31015, 31017, 31027]
    assert all(p.service_namespace == "mindie-b" for p in planned)
    purposes = {p.port: p.purpose for p in planned}
    assert purposes[31015] == "Coordinator infer"
    assert purposes[31017] == "Coordinator metrics"
    assert purposes[31027] == "Controller observability"


def test_collect_infer_service_set_null_roles_safe(tmp_path: Path):
    yaml_path = tmp_path / "infer_null.yaml"
    yaml_path.write_text(
        """apiVersion: mindcluster.huawei.com/v1
kind: InferServiceSet
metadata:
  name: vllm
  namespace: mindie
spec:
  template:
    roles: null
""",
        encoding="utf-8",
    )
    assert collect_planned_nodeports([str(yaml_path)]) == []


def test_find_conflicts_ignores_self_owned():
    planned = [
        PlannedNodePort(31015, "a.yaml", "mindie-motor-coordinator-infer", "ns1", "Coordinator infer", 1025),
    ]
    cluster = {
        31015: ClusterNodePort(
            31015, "ns1", "mindie-motor-coordinator-infer", service_ports=frozenset({(1025, "TCP")})
        ),
    }
    assert find_conflicts(planned, cluster, "ns1") == []


def test_find_conflicts_detects_other_namespace():
    planned = [
        PlannedNodePort(31015, "a.yaml", "mindie-motor-coordinator-infer", "ns2", "Coordinator infer", 1025),
    ]
    cluster = {
        31015: ClusterNodePort(31015, "ns1", "mindie-motor-coordinator-infer"),
    }
    conflicts = find_conflicts(planned, cluster, "ns2")
    assert len(conflicts) == 1
    assert conflicts[0][0].port == 31015


def test_find_conflicts_self_owned_first_does_not_hide_real_conflict():
    planned = [
        PlannedNodePort(31015, "a.yaml", "other", "ns1", "Coordinator infer", 1025),
        PlannedNodePort(31015, "b.yaml", "other-svc", "ns2", "Coordinator infer", 1025),
    ]
    cluster = {
        31015: ClusterNodePort(31015, "ns1", "other", service_ports=frozenset({(1025, "TCP")})),
    }
    conflicts = find_conflicts(planned, cluster, "ns1")
    assert len(conflicts) == 1
    assert conflicts[0][0].service_name == "other-svc"


def test_allocate_free_ports_skips_used():
    planned = [
        PlannedNodePort(31015, "a.yaml", "infer", "ns2", "Coordinator infer", 1025),
        PlannedNodePort(31017, "a.yaml", "obs", "ns2", "Coordinator metrics", 1027),
    ]
    cluster = {
        31015: ClusterNodePort(31015, "ns1", "other"),
        31016: ClusterNodePort(31016, "ns1", "other2"),
    }
    conflicts = find_conflicts(planned, cluster, "ns2")
    remapping = allocate_free_ports(conflicts, cluster, planned)
    assert remapping[31015] == 31018


def test_rewrite_yaml_nodeports(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    rewrite_yaml_nodeports([str(yaml_path)], {31015: 31016})
    text = yaml_path.read_text(encoding="utf-8")
    assert "nodePort: 31016" in text
    assert "nodePort: 31015" not in text


def test_rewrite_infer_service_set_nested(tmp_path: Path):
    yaml_path = tmp_path / "infer.yaml"
    _write_infer_service_set_yaml(yaml_path)
    rewrite_yaml_nodeports([str(yaml_path)], {31015: 31115, 31017: 31117, 31027: 31127})
    text = yaml_path.read_text(encoding="utf-8")
    assert "nodePort: 31115" in text
    assert "nodePort: 31117" in text
    assert "nodePort: 31127" in text
    assert "nodePort: 31015" not in text


def test_collect_planned_skips_malformed_yaml(tmp_path: Path):
    yaml_path = tmp_path / "bad.yaml"
    yaml_path.write_text(":\n  - broken: [", encoding="utf-8")
    assert collect_planned_nodeports([str(yaml_path)]) == []


def test_collect_planned_skips_non_integer_nodeport(tmp_path: Path):
    yaml_path = tmp_path / "bad_port.yaml"
    yaml_path.write_text(
        """apiVersion: v1
kind: Service
metadata:
  name: mindie-motor-coordinator-infer
  namespace: mindie
spec:
  type: NodePort
  ports:
  - nodePort: not-a-port
    port: 1025
""",
        encoding="utf-8",
    )
    assert collect_planned_nodeports([str(yaml_path)]) == []


def test_rewrite_skips_malformed_yaml(tmp_path: Path):
    yaml_path = tmp_path / "bad.yaml"
    yaml_path.write_text(":\n  - broken: [", encoding="utf-8")
    rewrite_yaml_nodeports([str(yaml_path)], {31015: 31016})
    assert yaml_path.read_text(encoding="utf-8") == ":\n  - broken: ["


def test_collect_cluster_invalid_json_raises():
    class _Result:
        returncode = 0
        stdout = "{not-json"
        stderr = ""

    with (
        patch("lib.nodeport_allocator.subprocess.run", return_value=_Result()),
        pytest.raises(RuntimeError, match="invalid kubectl json"),
    ):
        collect_cluster_nodeports()


def test_resolve_skips_when_kubectl_missing(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)

    with patch(
        "lib.nodeport_allocator.collect_cluster_nodeports",
        side_effect=RuntimeError("[NodePort] failed to query cluster services: no kubectl"),
    ):
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")
    assert remapping == {}
    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")


def test_resolve_and_rewrite_with_y(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    cluster_json = {
        "items": [
            {
                "metadata": {"namespace": "ns1", "name": "other"},
                "spec": {"ports": [{"nodePort": 31015, "port": 1025}]},
            }
        ]
    }

    class _Result:
        returncode = 0
        stdout = json.dumps(cluster_json)
        stderr = ""

    with (
        patch("lib.nodeport_allocator.subprocess.run", return_value=_Result()),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", return_value="y"),
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")
    assert remapping[31015] == 31016
    assert "nodePort: 31016" in yaml_path.read_text(encoding="utf-8")


def test_observability_resolve_with_user_port(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", return_value="31520"),
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")
    assert remapping[31015] == 31520
    assert "nodePort: 31520" in yaml_path.read_text(encoding="utf-8")


def test_observability_resolve_n_keeps_port_and_writes_showlog_file(tmp_path: Path, monkeypatch):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    out_dir = tmp_path / "output_yamls"
    out_dir.mkdir()
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(out_dir))
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", return_value="N"),
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")

    assert remapping == {}
    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")
    warn = (out_dir / C.NODEPORT_CONFLICT_COORDINATOR_FILE).read_text(encoding="utf-8")
    assert "already allocated" in warn
    assert "coordinator_obs_node_port" in warn
    assert "Suggested NodePort range: 30000-32767" in warn


def test_resolve_dry_run_no_rewrite_no_prompt(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("builtins.input") as prompt,
    ):
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2", dry_run=True)
    assert remapping == {}
    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")
    prompt.assert_not_called()


def test_resolve_dry_run_does_not_clear_existing_warning_files(tmp_path: Path, monkeypatch):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    out_dir = tmp_path / "output_yamls"
    out_dir.mkdir()
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(out_dir))
    warn_path = out_dir / C.NODEPORT_CONFLICT_COORDINATOR_FILE
    warn_path.write_text("keep-me\n", encoding="utf-8")
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster):
        resolve_and_rewrite_nodeports([str(yaml_path)], "ns2", dry_run=True)
    assert warn_path.read_text(encoding="utf-8") == "keep-me\n"


def test_resolve_scaling_keeps_ports_owned_by_own_crd_services(tmp_path: Path):
    """Scaling an existing InferServiceSet deploy: CRD-renamed Services are ours, not conflicts."""
    yaml_path = tmp_path / "infer.yaml"
    _write_infer_service_set_yaml(yaml_path, "mindie-b")
    cluster = {
        31015: ClusterNodePort(
            31015,
            "mindie-b",
            "mindie-motor-coordinator-infer-vllm-0-coordinator",
            service_ports=frozenset({(1025, "TCP")}),
        ),
        31017: ClusterNodePort(
            31017,
            "mindie-b",
            "mindie-motor-coordinator-obs-vllm-0-coordinator",
            service_ports=frozenset({(1027, "TCP")}),
        ),
        # Non-zero index: InferServiceSet replicas > 1 must still be recognised as ours.
        31027: ClusterNodePort(
            31027, "mindie-b", "mindie-motor-observability-vllm-1-controller", service_ports=frozenset({(1027, "TCP")})
        ),
    }

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", return_value="N") as prompt,
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "mindie-b")

    assert remapping == {}
    prompt.assert_not_called()
    text = yaml_path.read_text(encoding="utf-8")
    assert "nodePort: 31015" in text
    assert "nodePort: 31017" in text
    assert "nodePort: 31027" in text


def test_is_observability_service_name_avoids_robust_false_positive():
    assert is_observability_service_name("mindie-motor-coordinator-obs")
    assert is_observability_service_name("mindie-motor-observability")
    assert is_observability_service_name("mindie-motor-coordinator-obs-service")
    assert not is_observability_service_name("robust-service")
    assert not is_observability_service_name("mindie-motor-coordinator-infer")


def test_purpose_for_accepts_non_string_service_name():
    assert _purpose_for(None, 1025) == "Coordinator infer"
    assert "Service" in _purpose_for(12345, None)


def test_observability_resolve_non_tty_treats_as_n(tmp_path: Path, monkeypatch):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    out_dir = tmp_path / "output_yamls"
    out_dir.mkdir()
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(out_dir))
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
    ):
        stdin.isatty.return_value = False
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")
    assert remapping == {}
    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")
    warn = (out_dir / C.NODEPORT_CONFLICT_COORDINATOR_FILE).read_text(encoding="utf-8")
    assert "Suggested NodePort range" in warn


def test_collect_cluster_skips_non_integer_nodeport():
    cluster_json = {
        "items": [
            {
                "metadata": {"namespace": "ns1", "name": "bad"},
                "spec": {"ports": [{"nodePort": "x", "port": 1025}]},
            },
            {
                "metadata": {"namespace": "ns1", "name": "ok"},
                "spec": {"ports": [{"nodePort": 31015, "port": 1025}]},
            },
        ]
    }

    class _Result:
        returncode = 0
        stdout = json.dumps(cluster_json)
        stderr = ""

    with patch("lib.nodeport_allocator.subprocess.run", return_value=_Result()):
        used = collect_cluster_nodeports()
    assert list(used) == [31015]


def test_resolve_nodeports_for_yaml_files_y(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", return_value="y"),
    ):
        stdin.isatty.return_value = True
        k8s_utils.resolve_nodeports_for_yaml_files(
            {C.CONFIG_JOB_ID: "ns2"},
            [str(yaml_path)],
        )
    assert "nodePort: 31016" in yaml_path.read_text(encoding="utf-8")


def test_resolve_nodeports_for_yaml_files_dry_run_no_rewrite(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("builtins.input") as prompt,
    ):
        k8s_utils.resolve_nodeports_for_yaml_files(
            {C.CONFIG_JOB_ID: "ns2"},
            [str(yaml_path)],
            dry_run=True,
        )
    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")
    prompt.assert_not_called()


def test_write_controller_conflict_file(tmp_path: Path, monkeypatch):
    out_dir = tmp_path / "output_yamls"
    out_dir.mkdir()
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(out_dir))
    item = PlannedNodePort(31027, "a.yaml", "mindie-motor-observability", "ns2", "Controller observability", 1027)
    owner = ClusterNodePort(31027, "ns1", "other")
    write_nodeport_conflict_files([(item, owner)])
    text = (out_dir / C.NODEPORT_CONFLICT_CONTROLLER_FILE).read_text(encoding="utf-8")
    assert "controller_observability_node_port" in text
    assert (out_dir / C.NODEPORT_CONFLICT_COORDINATOR_FILE).read_text(encoding="utf-8") == ""


def test_observability_invalid_user_port_reprompts_then_y(tmp_path: Path):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", side_effect=["29999", "y"]),
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")
    assert remapping[31015] == 31016


def test_observability_user_port_rejects_other_planned_service_port(tmp_path: Path):
    yaml_a = tmp_path / "coord-obs.yaml"
    yaml_b = tmp_path / "obs.yaml"
    _write_svc_yaml(yaml_a, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    _write_svc_yaml(yaml_b, "mindie-motor-controller-observability", "ns2", 31017, 1027)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", side_effect=["31017", "32000"]),
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_a), str(yaml_b)], "ns2")
    assert remapping[31015] == 32000


def test_observability_same_port_multiple_services_prompts_once(tmp_path: Path):
    yaml_a = tmp_path / "a.yaml"
    yaml_b = tmp_path / "b.yaml"
    _write_svc_yaml(yaml_a, "svc-a", "ns2", 31015, 1027)
    _write_svc_yaml(yaml_b, "svc-b", "ns2", 31015, 1027)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}
    answers = ["N"]

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", side_effect=answers) as prompt,
    ):
        stdin.isatty.return_value = True
        remapping = resolve_and_rewrite_nodeports([str(yaml_a), str(yaml_b)], "ns2")
    assert remapping == {}
    assert prompt.call_count == 1


def test_tui_reader_replaces_builtin_input(tmp_path: Path):
    """The TUI reader must answer instead of input(), which hangs in raw mode."""
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}
    prompts: list[str] = []

    def _reader(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", side_effect=AssertionError("input() must not run under the TUI")),
    ):
        # The reader implies an attached UI, so the non-TTY fallback must not fire.
        stdin.isatty.return_value = False
        set_conflict_prompt_reader(_reader)
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")

    assert remapping[31015] == 31016
    assert prompts == [
        "Coordinator 推理端口 31015 已被占用，是否使用新端口 31016？输入 y 确认，其他输入将取消部署 [y/n]："
    ]
    assert "nodePort: 31016" in yaml_path.read_text(encoding="utf-8")


def test_observability_tui_reader_cancel_keeps_conflicting_port(tmp_path: Path, monkeypatch):
    """Esc / empty Enter from the TUI means N: keep the port and warn."""
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    out_dir = tmp_path / "output_yamls"
    out_dir.mkdir()
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(out_dir))
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("builtins.input", side_effect=AssertionError("input() must not run under the TUI")),
    ):
        set_conflict_prompt_reader(lambda _prompt: None)
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")

    assert remapping == {}
    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")
    warn = (out_dir / C.NODEPORT_CONFLICT_COORDINATOR_FILE).read_text(encoding="utf-8")
    assert "already allocated" in warn


def test_tui_reader_exception_aborts_without_remap(tmp_path: Path):
    """A reader that aborts (Ctrl-C) must propagate, not degrade into N."""

    class _Aborted(Exception):
        pass

    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}

    def _reader(_prompt: str) -> str:
        raise _Aborted("deploy aborted by user")

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("builtins.input", side_effect=AssertionError("input() must not run under the TUI")),
    ):
        set_conflict_prompt_reader(_reader)
        with pytest.raises(_Aborted):
            resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")

    assert "nodePort: 31015" in yaml_path.read_text(encoding="utf-8")


def test_observability_tui_reader_reprompts_after_invalid_answer(tmp_path: Path):
    """An unusable answer must re-prompt through the same reader."""
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-obs", "ns2", 31015, 1027)
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}
    answers = iter(["maybe", "31520"])
    calls: list[str] = []

    def _reader(prompt: str) -> str:
        calls.append(prompt)
        return next(answers)

    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("builtins.input", side_effect=AssertionError("input() must not run under the TUI")),
    ):
        set_conflict_prompt_reader(_reader)
        remapping = resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")

    assert remapping[31015] == 31520
    assert len(calls) == 2


@pytest.mark.parametrize("answer", ["N", "", "31520", "maybe", "yes", None, EOFError(), "detached"])
def test_infer_nodeport_requires_y_before_yaml_rewrite(tmp_path, monkeypatch, answer):
    yaml_path = tmp_path / "svc.yaml"
    _write_svc_yaml(yaml_path, "mindie-motor-coordinator-infer", "ns2", 31015, 1025)
    out_dir = tmp_path / "warnings"
    out_dir.mkdir()
    monkeypatch.setattr(C, "OUTPUT_ROOT_PATH", str(out_dir))
    before = yaml_path.read_bytes()
    cluster = {31015: ClusterNodePort(31015, "ns1", "other")}
    with (
        patch("lib.nodeport_allocator.collect_cluster_nodeports", return_value=cluster),
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input") as prompt,
    ):
        stdin.isatty.return_value = answer != "detached"
        if answer is None:
            set_conflict_prompt_reader(lambda _: None)
        elif isinstance(answer, EOFError):
            prompt.side_effect = answer
        else:
            prompt.return_value = answer
        with pytest.raises(RuntimeError, match="取消"):
            resolve_and_rewrite_nodeports([str(yaml_path)], "ns2")
    assert yaml_path.read_bytes() == before
    assert all(not file.read_text().strip() for file in out_dir.iterdir())
    if answer not in (None, "detached"):
        prompt.assert_called_once_with(
            "Coordinator 推理端口 31015 已被占用，是否使用新端口 31016？输入 y 确认，其他输入将取消部署 [y/n]："
        )
    else:
        prompt.assert_not_called()


@pytest.mark.parametrize(
    ("role", "port", "answer", "new_port"),
    [
        (C.COORDINATOR, 1025, "y", 31016),
        (C.COORDINATOR, 1025, "N", None),
        (C.COORDINATOR, 1025, "31520", None),
        (C.COORDINATOR, 1027, "y", None),
        (C.CONTROLLER, 1027, "y", None),
    ],
)
def test_rbg_nodeport_preflight_only_offers_inference(role, port, answer, new_port):
    from lib.nodeport_allocator import check_rbg_nodeports

    service = {
        "metadata": {"namespace": "ns2", "name": "test", "labels": {C.RBG_ROLE_LABEL: role}},
        "spec": {"ports": [{"port": port, "nodePort": 31015}]},
    }
    online = {
        "metadata": {"namespace": "ns1", "name": "foreign"},
        "spec": {"ports": [{"port": port, "nodePort": 31015}]},
    }
    with (
        patch("lib.nodeport_allocator.subprocess.run") as query,
        patch("lib.nodeport_allocator.sys.stdin") as stdin,
        patch("builtins.input", return_value=answer) as prompt,
    ):
        query.return_value.returncode = 0
        query.return_value.stdout = json.dumps({"items": [online]})
        stdin.isatty.return_value = True
        if new_port is not None:
            check_rbg_nodeports([service], current={}, resolve_inference=True)
        else:
            with pytest.raises(RuntimeError):
                check_rbg_nodeports([service], current={}, resolve_inference=True)
    assert service["spec"]["ports"][0]["nodePort"] == (new_port or 31015)
    if port == 1025:
        prompt.assert_called_once_with(
            "Coordinator 推理端口 31015 已被占用，是否使用新端口 31016？输入 y 确认，其他输入将取消部署 [y/n]："
        )
    else:
        prompt.assert_not_called()


def test_health_check_nodeport_is_reserved_even_for_same_service_name():
    live = {
        "metadata": {"namespace": "ns", "name": "infer"},
        "spec": {"healthCheckNodePort": 31015, "ports": [{"port": 80, "nodePort": 31016}]},
    }
    with patch("lib.nodeport_allocator.subprocess.run") as query:
        query.return_value.returncode = 0
        query.return_value.stdout = json.dumps({"items": [live]})
        cluster = collect_cluster_nodeports()
    planned = [PlannedNodePort(31015, "svc.yaml", "infer", "ns", "Coordinator infer", 1025)]
    conflicts = find_conflicts(planned, cluster, "ns")
    assert allocate_free_ports(conflicts, cluster, planned) == {31015: 31017}


def test_inference_identification_with_udp_declared_before_tcp(tmp_path):
    from lib.nodeport_allocator import rendered_inference_nodeport

    path = tmp_path / "svc.yaml"
    path.write_text(
        "kind: Service\nmetadata: {name: infer, namespace: ns}\nspec:\n  ports:\n"
        "    - {port: 1025, nodePort: 31015, protocol: UDP}\n"
        "    - {port: 1025, nodePort: 31016, protocol: TCP}\n",
        encoding="utf-8",
    )
    assert rendered_inference_nodeport(str(path), "infer") == 31016
    path.write_text(path.read_text(encoding="utf-8").replace("31016", "31015"), encoding="utf-8")
    planned = collect_planned_nodeports([str(path)])
    conflicts = find_conflicts(planned, {31015: ClusterNodePort(31015, "other", "busy")}, "ns")
    assert [item.purpose for item, _ in conflicts] == ["Coordinator infer"]


def test_rbg_moves_shared_udp_tcp_allocation_and_skips_health_port():
    from lib.nodeport_allocator import check_rbg_nodeports

    service = {
        "metadata": {"namespace": "ns", "name": "infer", "labels": {C.RBG_ROLE_LABEL: C.COORDINATOR}},
        "spec": {
            "ports": [
                {"port": 53, "protocol": "UDP", "nodePort": 31015},
                {"port": 1025, "protocol": "TCP", "nodePort": 31015},
            ]
        },
    }
    foreign = {
        "metadata": {"namespace": "other", "name": "busy"},
        "spec": {"healthCheckNodePort": 31015, "ports": [{"port": 80, "nodePort": 31016}]},
    }
    with patch("lib.nodeport_allocator.subprocess.run") as query:
        query.return_value.returncode = 0
        query.return_value.stdout = json.dumps({"items": [foreign]})
        prompts = []
        set_conflict_prompt_reader(lambda prompt: prompts.append(prompt) or "y")
        check_rbg_nodeports([service], current={}, resolve_inference=True)
    assert len(prompts) == 1 and "31017" in prompts[0]
    assert [p["nodePort"] for p in service["spec"]["ports"]] == [31017, 31017]


@pytest.mark.parametrize("live_name", ["infer", "infer-vllm-0-coordinator"])
@pytest.mark.parametrize(
    "online_port,protocol,expected", [(1027, "TCP", True), (1025, "UDP", True), (1025, "TCP", False)]
)
def test_service_owns_only_its_matching_port_and_protocol(live_name, online_port, protocol, expected):
    live = {
        "metadata": {"namespace": "ns", "name": live_name},
        "spec": {
            "ports": [
                {"port": online_port, "protocol": protocol, "nodePort": 31015},
                {"port": 80, "nodePort": 31016},
            ]
        },
    }
    with patch("lib.nodeport_allocator.subprocess.run") as query:
        query.return_value.returncode = 0
        query.return_value.stdout = json.dumps({"items": [live]})
        cluster = collect_cluster_nodeports()
    item = PlannedNodePort(31015, "svc.yaml", "infer", "ns", "Coordinator infer", 1025, "vllm", "coordinator")
    conflicts = find_conflicts([item], cluster, "ns")
    assert bool(conflicts) is expected
    if expected:
        assert allocate_free_ports(conflicts, cluster, [item]) == {31015: 31017}


@pytest.mark.parametrize("udp_port,expected_port", [(53, 31015), (5353, 31016)])
def test_both_allocators_match_companion_protocol_and_offer_inference_port(udp_port, expected_port):
    from lib.nodeport_allocator import check_rbg_nodeports

    meta = {
        "namespace": "ns",
        "name": "infer",
        "uid": "1",
        "resourceVersion": "2",
        "labels": {C.RBG_ROLE_LABEL: C.COORDINATOR},
    }
    service = {
        "metadata": meta,
        "spec": {"ports": [{"port": 1025, "nodePort": 31015}, {"port": 53, "protocol": "UDP", "nodePort": 31015}]},
    }
    live = {
        "metadata": meta,
        "spec": {
            "ports": [{"port": 1025, "nodePort": 31015}, {"port": udp_port, "protocol": "UDP", "nodePort": 31015}]
        },
    }
    planned = [
        PlannedNodePort(31015, "svc.yaml", "infer", "ns", "Coordinator infer", 1025),
        PlannedNodePort(31015, "svc.yaml", "infer", "ns", "Service infer", 53, protocol="UDP"),
    ]
    with patch("lib.nodeport_allocator.subprocess.run") as query:
        query.return_value.returncode = 0
        query.return_value.stdout = json.dumps({"items": [live]})
        conflicts = find_conflicts(planned, collect_cluster_nodeports(), "ns")
        prompts = []
        set_conflict_prompt_reader(lambda line: prompts.append(line) or "y")
        check_rbg_nodeports([service], current={"infer": live}, resolve_inference=True)
    if expected_port == 31015:
        assert not conflicts and not prompts
    else:
        assert [item.purpose for item, _ in conflicts] == ["Coordinator infer"]
        assert len(prompts) == 1 and str(expected_port) in prompts[0]
    assert {entry["nodePort"] for entry in service["spec"]["ports"]} == {expected_port}
