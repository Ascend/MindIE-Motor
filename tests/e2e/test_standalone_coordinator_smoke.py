# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.

"""Opt-in smoke for standalone Coordinator membership events and restart replay.

Required environment:
* MOTOR_RUN_STANDALONE_COORDINATOR_SMOKE=1
* MOTOR_STANDALONE_PREFILL_URL=http://host:port
* MOTOR_STANDALONE_DECODE_URL=http://host:port
* MOTOR_STANDALONE_MODEL=<served model>
"""

import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlparse

import pytest


pytestmark = pytest.mark.integration


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _required_url(name: str) -> tuple[str, int]:
    value = os.getenv(name, "")
    parsed = urlparse(value)
    if parsed.scheme != "http" or not parsed.hostname or parsed.port is None:
        pytest.fail(f"{name} must be an http://host:port URL")
    return parsed.hostname, parsed.port


def _json_request(url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            # 服务端返回 JSON 错误体时，本场景保留结构化诊断信息。
            return error.code, json.loads(error.read())
        except (json.JSONDecodeError, ValueError):
            # 网关等组件返回纯文本错误体时，本场景降级为空字典，避免掩盖真实 HTTP 状态码。
            return error.code, {}


def _wait_for_readiness(url: str, expected: bool, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body = _json_request(url)
            if status == 200 and body.get("ready") is expected:
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    pytest.fail(f"readiness did not become {expected}")


def _start_coordinator(config_path: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["USER_CONFIG_PATH"] = str(config_path)
    log_path = config_path.with_name("coordinator-smoke.log")
    # 日志持续写入文件，本场景不会因无人消费 stdout PIPE 而填满管道并卡住子进程。
    with log_path.open("a", encoding="utf-8") as log_stream:
        return subprocess.Popen(
            [sys.executable, "-m", "motor.coordinator.main"],
            env=env,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            text=True,
        )


def _stop_coordinator(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


@pytest.mark.skipif(
    os.getenv("MOTOR_RUN_STANDALONE_COORDINATOR_SMOKE") != "1",
    reason="set MOTOR_RUN_STANDALONE_COORDINATOR_SMOKE=1 to run",
)
def test_standalone_membership_events_inference_and_restart_replay(tmp_path):
    prefill_host, prefill_port = _required_url("MOTOR_STANDALONE_PREFILL_URL")
    decode_host, decode_port = _required_url("MOTOR_STANDALONE_DECODE_URL")
    model = os.getenv("MOTOR_STANDALONE_MODEL", "").strip()
    if not model:
        pytest.fail("MOTOR_STANDALONE_MODEL is required")

    infer_port, mgmt_port, obs_port = _free_port(), _free_port(), _free_port()
    config = {
        "motor_coordinator_config": {
            "aigw": {
                "id": model,
                "p_max_seqlen": 32768,
                "d_max_seqlen": 32768,
            },
            "api_config": {
                "coordinator_api_host": "127.0.0.1",
                "coordinator_api_infer_port": infer_port,
                "coordinator_api_mgmt_port": mgmt_port,
                "coordinator_obs_port": obs_port,
            },
            "inference_workers_config": {
                "num_workers": 1,
                "worker_metaserver_base_port": _free_port(),
            },
        }
    }
    config_path = tmp_path / "coordinator.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    topology = {
        "event": "set",
        "model_name": model,
        "dispatch_capabilities": "concurrent_engine_sync",
        "engine_type": "vllm",
        "instances": [
            {
                "id": 1,
                "role": "prefill",
                "endpoints": [{"id": 0, "address": f"{prefill_host}:{prefill_port}"}],
            },
            {
                "id": 2,
                "role": "decode",
                "endpoints": [{"id": 0, "address": f"{decode_host}:{decode_port}"}],
            },
        ],
    }
    readiness_url = f"http://127.0.0.1:{mgmt_port}/readiness"
    refresh_url = f"http://127.0.0.1:{mgmt_port}/instances/refresh"

    process = _start_coordinator(config_path)
    try:
        # Coordinator 刚启动且尚未纳管完整 P+D 拓扑，本场景会进入未就绪分支。
        _wait_for_readiness(readiness_url, False)

        # SET 只纳管 Prefill 实例：P-only 拓扑可服务（InstanceReadiness.is_run 含
        # ONLY_PREFILL），readiness 应进入就绪分支。
        prefill_only = {**topology, "instances": [topology["instances"][0]]}
        assert _json_request(refresh_url, prefill_only)[0] == 200
        _wait_for_readiness(readiness_url, True)

        # ADD 仅把已在线的 Decode 实例加入 Coordinator 纳管，本场景不会启动 Decode 进程。
        add_decode = {**topology, "event": "add", "instances": [topology["instances"][1]]}
        assert _json_request(refresh_url, add_decode)[0] == 200

        # P+D 均已纳管，本场景会进入就绪分支。
        _wait_for_readiness(readiness_url, True)
        infer_status, _ = _json_request(
            f"http://127.0.0.1:{infer_port}/v1/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 8,
            },
        )
        assert infer_status == 200

        # DEL 仅将 Decode 实例踢出 Coordinator 纳管，本场景不会停止或销毁 Decode 进程。
        delete_decode = {**topology, "event": "del", "instances": [topology["instances"][1]]}
        assert _json_request(refresh_url, delete_decode)[0] == 200

        # 缺少受纳管的 Decode 实例，本场景会重新进入未就绪分支。
        _wait_for_readiness(readiness_url, False)

        # 再次 ADD 同一个 Decode 实例，本场景复用仍在线的外部进程并恢复调度。
        assert _json_request(refresh_url, add_decode)[0] == 200
        _wait_for_readiness(readiness_url, True)

        # 删除后重新加入仍可完成推理，证明 DEL 没有真实下线外部 Decode 实例。
        infer_status, _ = _json_request(
            f"http://127.0.0.1:{infer_port}/v1/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 8,
            },
        )
        assert infer_status == 200
    finally:
        _stop_coordinator(process)

    process = _start_coordinator(config_path)
    try:
        _wait_for_readiness(readiness_url, False)
        assert _json_request(refresh_url, topology)[0] == 200
        _wait_for_readiness(readiness_url, True)
    finally:
        _stop_coordinator(process)


@pytest.mark.skipif(
    os.getenv("MOTOR_RUN_COORD_CLI_SMOKE") != "1",
    reason="requires local listeners and the native workload-shm library",
)
@pytest.mark.parametrize("kill_mgmt", [False, True])
def test_one_command_registration_and_shutdown(tmp_path, monkeypatch, kill_mgmt):
    """Run the real standalone launcher against two CPU-only HTTP engine stubs."""

    class ModelHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/v1/models":
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"test-model"}]}')

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            kv = body["kv_transfer_params"]
            if self.server.role == "decode":
                code, reply = _json_request(
                    kv["metaserver"],
                    {
                        "request_id": body["request_id"],
                        "do_remote_decode": True,
                        "remote_block_ids": [9],
                        "remote_host": "127.0.0.1",
                        "remote_port": 15555,
                    },
                )
                callbacks.append((code, reply))
            else:
                assert kv["remote_block_ids"] == [9]
            response = {
                "id": body["request_id"],
                "object": "text_completion",
                "created": 1,
                "model": "test-model",
                "choices": [{"index": 0, "text": "OK", "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                "kv_transfer_params": {"do_remote_prefill": True},
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    callbacks = []
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(name, "127.0.0.1,127.0.0.2")
    monkeypatch.delenv("POD_IP", raising=False)
    config_path = tmp_path / "coord.json"
    mgmt_port, infer_port = _free_port(), _free_port()
    config_path.write_text(
        json.dumps(
            {
                "motor_coordinator_config": {
                    "api_config": {"coordinator_api_mgmt_port": mgmt_port, "coordinator_obs_port": _free_port()},
                    "inference_workers_config": {"num_workers": 1, "worker_metaserver_base_port": _free_port()},
                }
            }
        )
    )
    env = dict(os.environ, USER_CONFIG_PATH="/invalid/ignored.json", MOTOR_LOG_PATH=str(tmp_path), TMPDIR=str(tmp_path))
    with ExitStack() as stack:
        command = [
            sys.executable,
            "-m",
            "motor.coord",
            "--config",
            str(config_path),
            "--host",
            "127.0.0.2",
            "--port",
            str(infer_port),
            "--dispatch-mode",
            "cdp",
        ]
        for role in ("prefill", "decode"):
            server = stack.enter_context(HTTPServer(("127.0.0.1", 0), ModelHandler))
            server.role = role
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(server.shutdown)
            command.extend([f"--{role}", f"127.0.0.1:{server.server_port}"])
        log_path = tmp_path / "cli.log"
        with log_path.open("w") as log:
            proc = stack.enter_context(subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT))
            try:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline and proc.poll() is None:
                    if "Coordinator ready with 2 registered instances" in log_path.read_text():
                        break
                    time.sleep(0.25)
                else:
                    pytest.fail(log_path.read_text()[-5000:])
                status, models = _json_request(f"http://127.0.0.2:{infer_port}/v1/models")
                assert status == 200
                model = models["data"][0]
                assert (model["id"], model["p_instances_num"], model["d_instances_num"]) == ("test-model", 1, 1)
                status, topology = _json_request(f"http://127.0.0.1:{mgmt_port}/instances")
                assert status == 200
                assert sorted(item["role"] for item in topology["instances"]) == ["decode", "prefill"]
                with socket.socket() as probe:
                    assert probe.connect_ex(("127.0.0.2", mgmt_port)) != 0
                status, result = _json_request(
                    f"http://127.0.0.2:{infer_port}/v1/completions",
                    {
                        "model": "test-model",
                        "prompt": "Say OK",
                        "max_tokens": 2,
                    },
                )
                assert status == 200, result
                assert result["choices"][0]["text"] == "OK"
                assert callbacks[0][0] == 200
                assert callbacks[0][1]["kv_transfer_params"]["do_remote_prefill"]
                if kill_mgmt:
                    mgmt = re.search(r"Started MgmtServer process 0 \(PID: (\d+)\)", log_path.read_text())
                    assert mgmt
                    os.kill(int(mgmt[1]), signal.SIGKILL)
                    assert proc.wait(timeout=30) != 0
                else:
                    proc.terminate()
                    time.sleep(0.1)
                    proc.send_signal(signal.SIGINT)
                    assert proc.wait(timeout=30) == 0
            finally:
                _stop_coordinator(proc)
        for host, port in (("127.0.0.2", infer_port), ("127.0.0.1", mgmt_port)):
            with socket.socket() as probe:
                assert probe.connect_ex((host, port)) != 0


@pytest.mark.skipif(os.getenv("MOTOR_RUN_COORD_CLI_SMOKE") != "1", reason="requires a local listener")
def test_https_models_probe_rejects_plain_http(tmp_path, monkeypatch):
    from motor.coord.bootstrap import model_ids

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    client = ssl.create_default_context(cafile=str(cert))
    tls_server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_server.load_cert_chain(cert, key)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/models"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"test-model"}]}')

    for use_tls in (False, True):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            if use_tls:
                server.socket = tls_server.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                if use_tls:
                    assert model_ids(f"127.0.0.1:{server.server_port}", client)
                else:
                    with pytest.raises(OSError):
                        model_ids(f"127.0.0.1:{server.server_port}", client)
            finally:
                server.shutdown()
                thread.join()
