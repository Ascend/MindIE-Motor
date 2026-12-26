# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Exercise the actual Linux management CLI across independent shell invocations."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOYER = Path(__file__).resolve().parents[3] / "examples/deployer"
MANAGER = DEPLOYER / "management.py"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux Docker process management")


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path))
    monkeypatch.setenv("CONFIGMAP_PATH", str(tmp_path / "configmap"))

    def run(*args, check=True):
        return subprocess.run(
            [sys.executable, str(MANAGER), *args], check=check, capture_output=True, text=True, timeout=15
        )

    yield run
    run("stop", check=False)


def test_restart_from_new_shell_restores_snapshot_and_logs(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_SNAPSHOT", "original value")
    code = "import os,time; print(os.getenv('TEST_SNAPSHOT'),flush=True); time.sleep(60)"
    cli("_register", "render", sys.executable, "-c", code)
    path = tmp_path / "mgmt/render.json"
    assert path.stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("TEST_SNAPSHOT", "new value")
    cli("_deploy", "render")
    original = json.loads(path.read_text())["pid"]
    cli("start", "render")
    assert json.loads(path.read_text())["pid"] == original
    assert "original value" not in cli("show").stdout
    assert sys.executable in cli("show", "render").stdout
    cli("restart")
    assert json.loads(path.read_text())["pid"] != original
    assert cli("logs", "render", "-n", "2").stdout.splitlines() == ["original value"] * 2
    cli("stop")
    assert "STOPPED" in cli("status").stdout


def test_stale_identity_never_signals_another_process(cli, tmp_path):
    cli("_register", "render", "/bin/false")
    assert cli("start", check=False).returncode != 0
    assert "EXITED" in cli("status").stdout
    path = tmp_path / "mgmt/render.json"
    snapshot = json.loads(path.read_text())
    with subprocess.Popen(["sleep", "20"]) as other:
        try:
            path.write_text(json.dumps(dict(snapshot, pid=other.pid, start_ticks="0")))
            cli("stop", "render")
            assert other.poll() is None
        finally:
            other.terminate()


@pytest.mark.parametrize("mode", ["legacy", "v1"])
def test_management_shell_starts_independent_components_and_skips_external_mooncake(cli, tmp_path, mode):
    # Stand in for Motor without loading accelerators.
    for name in ("motor/coordinator", "motor/controller"):
        directory = tmp_path / name
        directory.mkdir(parents=True)
        (directory / "__init__.py").touch()
        (directory / "main.py").write_text("import time; time.sleep(60)")
    (tmp_path / "motor/__init__.py").touch()
    (tmp_path / "motor/kv_conductor.py").write_text("import time; time.sleep(60)")
    script = """
    set -e
    set_common_env() { :; }
    source "$MOTOR_DEPLOYER_DIR/startup/common.sh"
    set_cann_env() { :; }
    setup_log_paths() { :; }
    set_coordinator_env() { export TEST_ROLE=coord; }
    set_controller_env() { export TEST_ROLE=ctrl; }
    source "$MOTOR_DEPLOYER_DIR/startup/roles/coordinator_controller.sh"
    """
    env = dict(
        os.environ,
        ROLE="coordinator_controller",
        MOTOR_MANAGEMENT_IN_PROCESS="1",
        MOTOR_DEPLOYER_DIR=str(DEPLOYER),
        KV_STORE_BACKEND="mooncake",
        KV_STORE_EXTERNAL="1",
        KV_CONDUCTOR_PORT="13333",
        KV_CONDUCTOR_HOST="::",
        KV_CONDUCTOR_IDENTITY_MODE=mode,
        PYTHONPATH=str(tmp_path),
    )
    subprocess.run(["bash", "-c", script], env=env, cwd=tmp_path, check=True, timeout=15)
    assert cli("status").stdout.count("RUNNING") == 3
    conductor = json.loads((tmp_path / "mgmt/kv-conductor.json").read_text())
    assert conductor["env"]["ROLE"] == "kv_conductor"
    expected = ["--host", "::", "--port", "13333"]
    if mode == "v1":
        expected.extend(["--identity-mode", "v1"])
    assert conductor["command"][3:] == expected
    assert not (tmp_path / "mgmt/kv-store.json").exists()
    for name, value in (("coordinator", "coord"), ("controller", "ctrl")):
        info = json.loads((tmp_path / f"mgmt/{name}.json").read_text())
        assert info["env"]["TEST_ROLE"] == value
        assert info["env"]["ROLE"] == name
    pid = json.loads((tmp_path / "mgmt/coordinator.json").read_text())["pid"]
    cli("stop", "coordinator")
    stat = Path(f"/proc/{pid}/stat")
    try:
        assert stat.read_text(encoding="utf-8").split()[2] == "Z"
    except FileNotFoundError:
        pass
    assert "RUNNING" in cli("status", "controller").stdout
    assert "STOPPED" in cli("status", "coordinator").stdout


@pytest.mark.parametrize("hybrid", [False, True])
def test_single_container_restarts_only_selected_instance(cli, tmp_path, hybrid):
    config = tmp_path / "user_config.json"
    config.write_text(
        json.dumps(
            {"motor_engine_union_config": {}, "hybrid_instances_num": 2}
            if hybrid
            else {"p_instances_num": 2, "d_instances_num": 1},
            indent=2,
        )
    )
    # Exercise the real role script and CLI with CPU-only stand-ins for the services.
    for module in ("motor/coordinator/main", "motor/controller/main", "motor/node_manager/main"):
        path = tmp_path / (module + ".py")
        path.parent.mkdir(parents=True)
        path.write_text("import os,time; print(os.getenv('JOB_NAME'), flush=True); time.sleep(60)")
    (tmp_path / "motor/__init__.py").touch()
    client = tmp_path / "motor/node_manager/api_client/controller_api_client.py"
    client.parent.mkdir()
    client.write_text("""
import json
from pathlib import Path
class ControllerApiClient:
    @staticmethod
    def deregister(name):
        info = json.loads(Path(f'mgmt/{name}.json').read_text())
        assert not Path(f"/proc/{info['pid']}").exists() or Path(f"/proc/{info['pid']}/stat").read_text().split()[2] == 'Z'
        Path(f'{name}.removed').write_text(str(info['pid']))
        return name != 'p1'
""")
    planner = tmp_path / "motor/common/utils/single_container_ports.py"
    planner.parent.mkdir(parents=True)
    planner.write_text(
        "from pathlib import Path; Path('single_container_ports.env').write_text('export MOTOR_PORT_PLAN=original')"
    )
    env = dict(
        os.environ,
        ROLE="SINGLE_CONTAINER",
        MOTOR_SINGLE_MANAGER=str(MANAGER),
        USER_CONFIG_PATH=str(config),
        PYTHONPATH=str(tmp_path),
        POD_IP="127.0.0.1",
        KV_STORE_BACKEND="",
        KV_CONDUCTOR_PORT="",
        RENDER_PORT="",
    )
    script = """
    set -e
    set_cann_env() { :; }; apply_patches() { :; }
    set_coordinator_env() { :; }; set_controller_env() { :; }
    set_prefill_env() { :; }; set_decode_env() { :; }; set_union_env() { :; }
    setup_prometheus_multiproc_dir() { :; }
    is_a5_hardware() { return 1; }
    setup_log_paths() { export MOTOR_LOG_PATH="$CONFIG_PATH/log/${JOB_NAME:-$ROLE}"; }
    source "$1"
    """
    args = ["bash", "-c", script, "_", str(DEPLOYER / "startup/roles/all_combine_in_single_container.sh")]
    subprocess.run(args, env=env, cwd=tmp_path, check=True, timeout=15)

    def snapshot(name):
        return json.loads((tmp_path / f"mgmt/{name}.json").read_text())

    engines = {"u0": "union", "u1": "union"} if hybrid else {"p0": "prefill", "p1": "prefill", "d0": "decode"}
    names = ["coordinator", "controller", *engines]
    assert cli("status").stdout.count("RUNNING") == len(names)
    assert cli("_check_idle", check=False).returncode != 0
    for name, role in engines.items():
        before = {key: snapshot(key)["pid"] for key in names}
        result = cli("restart", name)
        assert (tmp_path / f"{name}.removed").read_text() == str(before[name])
        assert ("注销失败" in result.stderr) == (name == "p1")
        info = snapshot(name)
        assert info["pid"] != before[name]
        assert info["env"]["ROLE"] == role
        assert info["env"]["INDEX"] == name[1:]
        assert info["env"]["MOTOR_PORT_PLAN"] == "original"
        assert info["log"] == str(tmp_path / "log" / name / "console.log")
        assert cli("logs", name).stdout.splitlines() == [name, name]
        assert all(snapshot(key)["pid"] == before[key] for key in names if key != name)
        assert cli("status").stdout.count("RUNNING") == len(names)
    cli("stop")
    cli("_check_idle")


@pytest.mark.parametrize(
    ("role", "backend", "expected"),
    [
        ("coordinator", "", {"coordinator": "motor.coordinator.main"}),
        ("controller", "", {"controller": "motor.controller.main"}),
        (
            "coordinator_controller",
            "",
            {"controller": "motor.controller.main", "coordinator": "motor.coordinator.main"},
        ),
        ("ccae_reporter", "", {"ccae-reporter": "ccae_reporter.run"}),
        ("kv_conductor", "", {"kv-conductor": "motor.kv_conductor"}),
        ("kv_store", "mooncake", {"kv-store": "mooncake_master"}),
        ("kv_store", "memcache", {"kv-store": "memcache_meta_service.py"}),
        ("render", "", {"render": "exec_render_in_place"}),
    ],
)
def test_standalone_docker_roles(cli, tmp_path, monkeypatch, role, backend, expected):
    monkeypatch.syspath_prepend(str(DEPLOYER))
    import docker_deploy

    startup = DEPLOYER / "startup"
    config = tmp_path / "configmap"
    config.mkdir()
    (config / "boot.sh").symlink_to(startup / "boot.sh")
    for path in (startup / "roles").rglob("*.sh"):
        (config / ".".join(path.relative_to(startup / "roles").parts)).symlink_to(path)
    (config / "common.sh").write_text("""
set_common_env() { :; }
source "$MOTOR_DEPLOYER_DIR/startup/common.sh"
SCRIPT_DIR="$CONFIGMAP_PATH"
set_cann_env() { :; }
set_controller_env() { :; }
set_coordinator_env() { :; }
set_kv_store_env() { :; }
set_kv_conductor_env() { :; }
kv_conductor_bind_host() { echo 127.0.0.1; }
setup_log_paths() { export MOTOR_LOG_PATH="$CONFIG_PATH/log/$ROLE"; }
""")
    # Execute the real CLI and role scripts, substituting only the long-running services.
    for binary in ("python", "python3", "mooncake_master"):
        stub = tmp_path / binary
        stub.write_text(
            '#!/bin/bash\nif [ "$1" = "$MOTOR_DOCKER_MANAGER" ]; then exec "$REAL_PYTHON" "$@"; fi\n'
            'echo "started $ROLE"\nexec sleep 60\n'
        )
        stub.chmod(0o700)
    monkeypatch.setenv("REAL_PYTHON", sys.executable)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("MOTOR_DEPLOYER_DIR", str(DEPLOYER))
    monkeypatch.setenv("KV_STORE_BACKEND", backend)
    monkeypatch.setenv("ROLE", role)
    (tmp_path / "start_motor.sh").write_text('set -e\nsource "$CONFIGMAP_PATH/boot.sh"\n')
    from types import SimpleNamespace

    identity = SimpleNamespace(role=role, job_name="")
    assert docker_deploy._start_in_place(str(tmp_path), identity) == 0
    assert cli("status").stdout.count("RUNNING") == len(expected)
    for name, command in expected.items():
        snapshot = json.loads((tmp_path / f"mgmt/{name}.json").read_text())
        assert command in " ".join(snapshot["command"])
        assert os.getsid(snapshot["pid"]) == snapshot["pid"]
        assert "started" in cli("logs", name).stdout
        cli("stop", name)
        assert "STOPPED" in cli("status", name).stdout
        cli("start", name)
        assert "RUNNING" in cli("status", name).stdout


def test_coordinator_controls_only_configured_sidecars(cli, tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/bash\ncase "$1" in stop|restart) echo "$1 ${!#}" >> "$CALLS";; esac\n')
    docker.chmod(0o700)
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("MOTOR_RENDER_SIDECAR_OWNER", "ctrl")
    monkeypatch.setenv("MOTOR_KVC_SIDECAR", "motor-kvc")
    cli("_launch", "controller", "sleep", "60")
    assert not calls.exists()
    cli("_launch", "coordinator", "sleep", "60")
    cli("stop", "coordinator")
    assert calls.read_text().splitlines() == [
        "restart motor-kvc",
        "restart ctrl-vllm-render",
        "stop motor-kvc",
        "stop ctrl-vllm-render",
    ]
    assert "RUNNING" in cli("status", "controller").stdout


def test_docker_engines_share_registry_but_not_processes(cli, tmp_path, monkeypatch, capfd):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(DEPLOYER))
    import docker_deploy

    monkeypatch.chdir(tmp_path)
    module = tmp_path / "motor/node_manager/main.py"
    module.parent.mkdir(parents=True)
    (tmp_path / "motor/__init__.py").touch()
    module.write_text("import time; print('engine output', flush=True); time.sleep(30)")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    for name, devices in (("prefill-1", "0,1"), ("p2", "2,3")):
        cli("_check_idle", name, devices)
        script = f"""
set -e
export CONFIG_PATH="$CONFIG_PATH/{name}" ROLE=prefill JOB_NAME={name} MOTOR_START_DEVICES={devices}
set_cann_env() {{ :; }}; is_a5_hardware() {{ return 1; }}
apply_patches() {{ :; }}; set_mf_store_env() {{ :; }}; set_prefill_env() {{ :; }}
setup_prometheus_multiproc_dir() {{ :; }}; apply_instance_port_env() {{ :; }}
set_container_snapshot_engine_env() {{ :; }}
setup_log_paths() {{ export MOTOR_LOG_PATH="$CONFIG_PATH/motor" SERVICE_ENGINE_LOG_PATH="$CONFIG_PATH/vllm"; }}
source "{DEPLOYER}/startup/roles/engine.sh"
"""
        (tmp_path / "start_motor.sh").write_text(script)
        identity = SimpleNamespace(role="prefill", job_name=name)
        assert docker_deploy._start_in_place(str(tmp_path), identity) == 0
        terminal = capfd.readouterr().out
        assert "engine output" not in terminal
        assert f"{name}/motor/console.log" in terminal and f"{name}/vllm" in terminal
        info = json.loads((tmp_path / f"mgmt/{name}.json").read_text())
        assert os.getsid(info["pid"]) == info["pid"]
        assert "engine output" in cli("logs", name).stdout
    assert cli("_check_idle", "p3", "1,4", check=False).returncode != 0
    assert cli("_check_idle", "p2", "4", check=False).returncode != 0
    assert cli("_check_idle", "p3", "", check=False).returncode != 0
    cli("stop", "prefill-1")
    assert "RUNNING" in cli("status", "p2").stdout


def test_restart_cleans_engine_started_by_worker_thread(cli, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code = """
import subprocess, threading
from pathlib import Path
def worker():
    with subprocess.Popen(["sleep", "30"], start_new_session=True) as engine:
        Path("engine.pid").write_text(str(engine.pid))
        engine.wait()
threading.Thread(target=worker).start()
"""
    cli("_register", "p0", sys.executable, "-c", code)
    cli("_deploy", "p0")
    child = tmp_path / "engine.pid"
    previous = child.read_text()
    cli("restart", "p0")
    assert child.read_text() != previous
    stat = Path(f"/proc/{previous}/stat")
    try:
        assert stat.read_text(encoding="utf-8").split()[2] == "Z"
    except FileNotFoundError:
        pass


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_orphan_engine_blocks_redeploy_and_is_cleaned_by_launch_id(cli, tmp_path, action, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code = """
import subprocess, time
from pathlib import Path
with subprocess.Popen(["sleep", "60"], start_new_session=True) as child:
    Path("engine.pid").write_text(str(child.pid))
    time.sleep(60)
"""
    cli("_register", "p0", sys.executable, "-c", code)
    cli("_register", "d0", "sleep", "60")
    cli("_deploy", "p0", "d0")
    pid = json.loads((tmp_path / "mgmt/p0.json").read_text())["pid"]
    engine = (tmp_path / "engine.pid").read_text()
    os.kill(pid, signal.SIGKILL)
    assert "EXITED" in cli("status", "p0").stdout
    assert "p0" in cli("_check_idle", check=False).stderr
    assert cli("start", "p0", check=False).returncode != 0
    cli(action, "p0")
    assert "RUNNING" in cli("status", "d0").stdout
    try:
        assert Path(f"/proc/{engine}/stat").read_text(encoding="utf-8").split()[2] == "Z"
    except FileNotFoundError:
        pass
    if action == "restart":
        assert "RUNNING" in cli("status", "p0").stdout
        assert (tmp_path / "engine.pid").read_text() != engine
