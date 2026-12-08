# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Tests for coordinator-only.sh config rendering, endpoint expansion and PD registration retry."""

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
from lib.config_render import RenderError, render_file, render_text
from lib.endpoint_expand import EndpointSpecError, expand_spec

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


def test_render_text_replaces_placeholders_and_keeps_json_numbers():
    text = '{"block_size": "${BLOCK_SIZE}", "model": "${MODEL_PATH}"}'
    rendered = render_text(text, {"BLOCK_SIZE": "32", "MODEL_PATH": "/models/demo"})
    assert json.loads(rendered) == {"block_size": 32, "model": "/models/demo"}


def test_render_text_rejects_missing_or_empty_variable():
    with pytest.raises(RenderError, match="BLOCK_SIZE"):
        render_text('{"block_size": "${BLOCK_SIZE}"}', {})
    with pytest.raises(RenderError, match="BLOCK_SIZE"):
        render_text('{"block_size": "${BLOCK_SIZE}"}', {"BLOCK_SIZE": ""})


def test_render_file_writes_0600_and_rejects_symlink(tmp_path):
    source = tmp_path / "config.template"
    source.write_text('{"model": "${MODEL_PATH}"}', encoding="utf-8")
    destination = tmp_path / "config.json"

    render_file(source, destination, {"MODEL_PATH": "/models/demo"})

    assert json.loads(destination.read_text(encoding="utf-8")) == {"model": "/models/demo"}
    assert destination.stat().st_mode & 0o777 == 0o600

    link = tmp_path / "link.json"
    link.symlink_to(destination)
    with pytest.raises(RenderError, match="symlink"):
        render_file(source, link, {"MODEL_PATH": "/models/demo"})


def test_render_file_rejects_invalid_json(tmp_path):
    source = tmp_path / "config.template"
    source.write_text('{"model": "${MODEL_PATH}"', encoding="utf-8")
    with pytest.raises(RenderError, match="valid JSON"):
        render_file(source, tmp_path / "config.json", {"MODEL_PATH": "/models/demo"})


def test_render_file_reads_process_environment(tmp_path, monkeypatch):
    source = tmp_path / "config.template"
    source.write_text(
        '{"model": "${MODEL_PATH}", "name": "${MODEL_NAME}", "port": "${INFER_PORT}",'
        ' "endpoint": "${NPU_ENDPOINT}", "block": "${BLOCK_SIZE}"}',
        encoding="utf-8",
    )
    for name, value in {
        "MODEL_NAME": "demo",
        "MODEL_PATH": "/models/demo",
        "INFER_PORT": "1025",
        "NPU_ENDPOINT": "tcp://*:5557",
        "BLOCK_SIZE": "32",
    }.items():
        monkeypatch.setenv(name, value)
    destination = tmp_path / "config.json"

    render_file(source, destination)

    assert json.loads(destination.read_text(encoding="utf-8")) == {
        "model": "/models/demo",
        "name": "demo",
        "port": 1025,
        "endpoint": "tcp://*:5557",
        "block": 32,
    }


def test_template_keeps_block_size_and_kv_events_consistent(tmp_path):
    destination = tmp_path / "config.json"
    render_file(
        DEPLOYER_ROOT / "coordinator-only.json.template",
        destination,
        {
            "MODEL_NAME": "demo",
            "MODEL_PATH": "/models/demo",
            "INFER_PORT": "1025",
            "NPU_ENDPOINT": "tcp://*:5557",
            "BLOCK_SIZE": "32",
        },
    )
    config = json.loads(destination.read_text(encoding="utf-8"))
    prefill = config["motor_engine_prefill_config"]["engine_config"]
    decode = config["motor_engine_decode_config"]["engine_config"]
    conductor = config["motor_coordinator_config"]["scheduler_config"]["kv_conductor_config"]
    assert prefill["block-size"] == 32
    assert decode["block-size"] == 32
    assert conductor["block_size"] == 32
    assert prefill["kv-events-config"]["endpoint"] == "tcp://*:5557"
    assert prefill["kv-events-config"]["endpoint"] == conductor["npu_endpoint"]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (
            "10.0.0.1:7100-7103;10.0.0.2:7100,7101,7102,7103",
            [
                "10.0.0.1:7100,10.0.0.1:7101,10.0.0.1:7102,10.0.0.1:7103",
                "10.0.0.2:7100,10.0.0.2:7101,10.0.0.2:7102,10.0.0.2:7103",
            ],
        ),
        (
            "10.0.0.3:7100-7107",
            [",".join(f"10.0.0.3:{port}" for port in range(7100, 7108))],
        ),
        ("10.0.0.4:7100-7102,7200", ["10.0.0.4:7100,10.0.0.4:7101,10.0.0.4:7102,10.0.0.4:7200"]),
        ("[::1]:7100-7101", ["[::1]:7100,[::1]:7101"]),
        ("10.0.0.1:8000,10.0.0.2:8000", ["10.0.0.1:8000,10.0.0.2:8000"]),
    ],
)
def test_expand_spec(spec, expected):
    assert expand_spec(spec) == expected


@pytest.mark.parametrize(
    "spec",
    ["10.0.0.1:0", "10.0.0.1:70000", "10.0.0.1:7102-7100", "10.0.0.1:abc", "10.0.0.1:", "", ";"],
)
def test_expand_spec_rejects_invalid_input(spec):
    with pytest.raises(EndpointSpecError):
        expand_spec(spec)


def test_reject_invalid_dispatch_mode_before_startup():
    result = subprocess.run(
        ["bash", str(SCRIPT), "--dispatch-capability", "unknown"], capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert "Invalid --dispatch-capability" in result.stderr


def test_help_documents_new_options():
    result = subprocess.run(
        ["bash", str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    for option in ("--substitute-env", "--env-file", "--prefill", "--decode", "--dispatch-capability", "--no-register"):
        assert option in result.stdout


def _run_check_substitute_vars(tmp_path: Path, values: dict[str, str]) -> tuple[int, str]:
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        "die() { printf 'ERROR: %s\\n' \"$*\"; exit 1; }\n"
        "REQUIRED_SUBSTITUTE_VARS=(MODEL_NAME MODEL_PATH INFER_PORT NPU_ENDPOINT BLOCK_SIZE)\n"
        + _script_function("check_substitute_vars")
        + "\ncheck_substitute_vars\n",
        encoding="utf-8",
    )
    env = {"PATH": os.environ.get("PATH", "")} | values
    result = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
        env=env,
    )
    return result.returncode, result.stdout + result.stderr


def test_check_substitute_vars_accepts_all_five(tmp_path):
    code, output = _run_check_substitute_vars(
        tmp_path,
        {
            "MODEL_NAME": "demo",
            "MODEL_PATH": "/models/demo",
            "INFER_PORT": "1025",
            "NPU_ENDPOINT": "tcp://*:5557",
            "BLOCK_SIZE": "32",
        },
    )
    assert code == 0
    assert output == ""


def test_check_substitute_vars_lists_missing(tmp_path):
    code, output = _run_check_substitute_vars(tmp_path, {"MODEL_NAME": "demo", "BLOCK_SIZE": "32"})
    assert code == 1
    for name in ("MODEL_PATH", "INFER_PORT", "NPU_ENDPOINT"):
        assert name in output


def test_script_expands_cli_endpoint_specs(tmp_path):
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        f'SCRIPT_DIR="{DEPLOYER_ROOT}"\n'
        + _script_function("expand_endpoint_specs")
        + '\nexpand_endpoint_specs prefill "10.0.0.1:7100-7101;10.0.0.2:7100,7102"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "10.0.0.1:7100,10.0.0.1:7101",
        "10.0.0.2:7100,10.0.0.2:7102",
    ]


@pytest.mark.parametrize("capability", ["", "concurrent_engine_sync", "prefill_handoff_decode"])
def test_script_forwards_only_explicit_dispatch_capability(capability):
    script = (
        _script_function("build_registration_command")
        + r"""
set -eu
probe_host=127.0.0.1
COORDINATOR_MGMT_PORT=1026
REGISTER_LIVENESS_TIMEOUT=10
MGMT_API_KEY_FILE=
MODEL_NAME=
DISPATCH_CAPABILITY=$1
PREFILL_GROUPS=(10.0.0.1:7100)
DECODE_GROUPS=(10.0.0.2:7200)
build_registration_command
printf '%s\n' "${REGISTER_CMD[@]}"
"""
    )
    result = subprocess.run(
        ["bash", "-c", script, "_", capability], capture_output=True, text=True, check=True, timeout=10
    )
    expected_option = ["--dispatch-capability", capability] if capability else []
    assert result.stdout.splitlines() == [
        "python3",
        "-m",
        "motor.coordinator.register",
        "set",
        *expected_option,
        "--prefill",
        "10.0.0.1:7100",
        "--decode",
        "10.0.0.2:7200",
        "--coordinator",
        "http://127.0.0.1",
        "--mgmt-port",
        "1026",
        "--timeout",
        "10",
    ]


def _run_retry(
    tmp_path: Path, max_retries: int | str, succeed_on: int | None, interval: int | str = 1, error_code: int = 1
) -> tuple[int, int, str]:
    """Source the retry function and run a fake register command."""
    counter = tmp_path / "counter"
    register = tmp_path / "register.sh"
    register.write_text(
        "#!/bin/bash\n"
        f"count=$(( $(cat '{counter}' 2>/dev/null || echo 0) + 1 ))\n"
        f"echo $count > '{counter}'\n"
        f"if [[ $count -eq {succeed_on or 0} ]]; then exit 0; fi\n"
        f"exit {error_code}\n",
        encoding="utf-8",
    )
    register.chmod(0o755)
    log = tmp_path / "register.log"
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "die() { printf 'ERROR: %s\\n' \"$*\"; exit 1; }\n"
        "sleep() { :; }\n"
        + _script_function("register_instances_with_retry")
        + f'\nregister_instances_with_retry {max_retries} {interval} "{log}" bash "{register}"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    attempts = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
    return result.returncode, attempts, result.stdout + result.stderr


def test_register_retry_stops_on_first_success(tmp_path):
    code, attempts, output = _run_retry(tmp_path, max_retries=5, succeed_on=3)
    assert code == 0
    assert attempts == 3
    assert "succeeded on attempt 3" in output


def test_register_retry_stops_on_argument_error(tmp_path):
    code, attempts, output = _run_retry(tmp_path, max_retries=5, succeed_on=None, error_code=2)
    assert code == 2
    assert attempts == 1
    assert "argument error" in output


def test_register_retry_returns_failure_after_max_attempts(tmp_path):
    code, attempts, output = _run_retry(tmp_path, max_retries=3, succeed_on=None)
    assert code == 1
    assert attempts == 3
    assert "failed after 3 attempts" in output


@pytest.mark.parametrize("max_retries", ["0", "abc"])
def test_register_retry_rejects_invalid_max_retries(tmp_path, max_retries):
    code, attempts, output = _run_retry(tmp_path, max_retries=str(max_retries), succeed_on=1)
    assert code == 1
    assert attempts == 0
    assert "REGISTER_MAX_RETRIES" in output


@pytest.mark.parametrize("interval", ["0", "abc"])
def test_register_retry_rejects_invalid_interval(tmp_path, interval):
    code, attempts, output = _run_retry(tmp_path, max_retries=2, succeed_on=1, interval=interval)
    assert code == 1
    assert attempts == 0
    assert "REGISTER_RETRY_INTERVAL" in output
