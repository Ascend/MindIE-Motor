# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for inference port selection and reporting by coordinator-only.sh."""

import ast
import errno
import json
import os
import runpy
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")

DEPLOYER_ROOT = Path(__file__).resolve().parents[3] / "examples" / "deployer"
SCRIPT = DEPLOYER_ROOT / "coordinator-only.sh"


def _script_function(name: str) -> str:
    lines = SCRIPT.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{name}()"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].rstrip() == "}")
    return "".join(lines[start : end + 1])


def _embedded_python(assignment):
    script = SCRIPT.read_text(encoding="utf-8")
    return script.split(f"{assignment}=$(python3", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


@pytest.mark.parametrize("location", ["checkout", "wheel", "missing"])
def test_find_infer_listener_for_copied_script(tmp_path, location):
    checkout = tmp_path / "deployer"
    installed = tmp_path / "venv" / "bin"
    local_helper = checkout / "lib" / "motor_infer_listener.py"
    wheel_helper = installed / local_helper.name
    installed.mkdir(parents=True)
    local_helper.parent.mkdir(parents=True)
    if location != "missing":
        wheel_helper.touch()
    if location == "checkout":
        local_helper.touch()
    program = (
        _script_function("find_infer_listener")
        + """
SCRIPT_DIR=$1
scripts_dir_for_test=$2
python3() { printf '%s\n' "$scripts_dir_for_test"; }
PATH=
find_infer_listener
"""
    )
    result = subprocess.run(
        ["bash", "-c", program, "_", checkout.as_posix(), installed.as_posix()],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if location == "missing":
        assert result.returncode != 0
        assert not result.stdout.strip()
    else:
        assert result.returncode == 0
        assert result.stdout.strip() == (local_helper if location == "checkout" else wheel_helper).as_posix()


@pytest.mark.skipif(sys.platform != "linux", reason="runs the Linux deployment script")
def test_config_port_conflict_aborts_without_interactive_confirmation(tmp_path):
    config = tmp_path / "coordinator.json"
    log_dir = tmp_path / "logs"
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        original = json.dumps(
            {
                "api_config": {"coordinator_api_host": "127.0.0.1", "coordinator_api_infer_port": port},
                "render_config": {"enable": False},
                "scheduler_config": {"kv_conductor_config": {"http_server_port": 0}},
            }
        )
        config.write_text(original, encoding="utf-8")
        result = subprocess.run(
            ["bash", str(SCRIPT), "--config", str(config)],
            env={**os.environ, "MOTOR_LOG_PATH": str(log_dir)},
            input="y\n",
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    assert result.returncode != 0
    assert f"Coordinator 推理端口 {port} 已被占用" in result.stderr
    assert "[y/n]" in result.stderr
    assert "已取消部署" in result.stderr
    assert "starting Coordinator" not in result.stdout
    assert "节点 IP" not in result.stdout
    assert config.read_text(encoding="utf-8") == original
    assert not list(log_dir.glob("coordinator-config.*.json"))


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux bind semantics")
def test_conflict_probe_matches_coordinator_address_family(monkeypatch, tmp_path):
    from motor.common.utils.net import detect_family

    block = ast.parse(_embedded_python("CONFIG_VALUES"))
    block.body = [node for node in block.body if isinstance(node, ast.FunctionDef) and node.name == "can_bind"]
    namespace = {"hosts": {"localhost"}, "socket": socket, "errno": errno, "detect_family": detect_family}
    probe = tmp_path / "can_bind.py"
    probe.write_text(ast.unparse(block), encoding="utf-8")
    can_bind = runpy.run_path(str(probe), init_globals=namespace)["can_bind"]
    # A resolver may prefer IPv6, while Motor deliberately binds hostnames with AF_INET.
    original_resolver = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda name, port, **kwargs: original_resolver("::1", port, **kwargs))
    with socket.socket(socket.AF_INET) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        assert not can_bind(listener.getsockname()[1])


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux /proc and SO_REUSEPORT")
@pytest.mark.parametrize("mapped", [False, True], ids=["ipv4", "mapped-ipv6"])
@pytest.mark.parametrize("foreign", [False, True], ids=["retry-transient-refusal", "foreign-listener"])
def test_discovered_endpoint_belongs_to_coordinator(mapped, foreign, monkeypatch):
    from lib.motor_infer_listener import wait_for_listener

    if mapped and not socket.has_dualstack_ipv6():
        pytest.skip("IPv4-mapped IPv6 listener unavailable")
    real_connect = socket.create_connection
    attempts = []

    def connect(address, **kwargs):
        attempts.append(address)
        if len(attempts) == 1:
            raise ConnectionRefusedError
        return real_connect(address, **kwargs)

    monkeypatch.setattr(socket, "create_connection", connect)
    with socket.socket(socket.AF_INET6 if mapped else socket.AF_INET) as owner, socket.socket() as other:
        owner.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        if mapped:
            owner.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        owner.bind(("::ffff:127.0.0.1" if mapped else "127.0.0.1", 0))
        port = owner.getsockname()[1]
        owner.listen()
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, pass_fds=(owner.fileno(),)
        ) as child:
            try:
                owner.close()
                if foreign:
                    other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    other.bind(("127.0.0.1", port))
                    other.listen()
                result = wait_for_listener(child.pid, None, port, 0.1 if foreign else 3)
            finally:
                child.communicate(timeout=5)
    if foreign:
        assert result is None
        assert not attempts
    else:
        assert result == "127.0.0.1"
        assert attempts == [("127.0.0.1", port)] * 2
