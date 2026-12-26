# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Control detached Docker components from any shell in the container."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from lib.log_mount import print_log_tail

NAMES = ("coordinator", "controller", "kv-store", "kv-conductor", "render", "ccae-reporter")
# --devices isolates CONFIG_PATH per engine. All shells share one process registry.
CONFIG_ROOT = os.getenv("MOTOR_MANAGEMENT_CONFIG_PATH") or os.getenv("CONFIG_PATH", "/usr/local/Ascend/Motor/conf")
ROOT = Path(CONFIG_ROOT) / "mgmt"


def _is_engine(name: str) -> bool:
    return name not in NAMES and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name))


def _children(pid: int, tid: int | None = None) -> list[int]:
    try:
        text = Path(f"/proc/{pid}/task/{tid or pid}/children").read_text(encoding="utf-8")
    except OSError:
        return []
    return [int(x) for x in text.split() if x.isdigit()]


def _expand_tree(roots: set[int], *, all_threads: bool = False) -> set[int]:
    found = set(roots)
    stack = list(roots)
    while stack:
        pid = stack.pop()
        children = _children(pid)
        if all_threads:
            # Linux attributes children to the thread that launched them. An engine
            # may have been started by a NodeManager worker in a separate session.
            for task in Path(f"/proc/{pid}/task").glob("[0-9]*"):
                if task.name != str(pid):
                    children.extend(_children(pid, int(task.name)))
        for child in children:
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def _identity(pid: int) -> str | None:
    """Linux start ticks distinguish a reused PID. The comm field may contain spaces and ')'."""
    if pid <= 1:
        return None
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    if fields[0] in (b"Z", b"X"):
        return None
    return fields[19].decode()


def _running(info: dict[str, Any]) -> bool:
    return bool(info.get("start_ticks") and _identity(info["pid"]) == info["start_ticks"])


def _marked_processes(info: dict[str, Any]) -> dict[int, str]:
    """Find detached children even after Linux reparents them to PID 1."""
    marker = info.get("launch_id")
    if not marker:
        return {}
    entry = f"MOTOR_LAUNCH_ID={marker}".encode()
    found = {}
    for directory in Path("/proc").glob("[0-9]*"):
        pid = int(directory.name)
        try:
            ticks = _identity(pid)
            if ticks and entry in (directory / "environ").read_bytes().split(b"\0"):
                found[pid] = ticks
        except OSError:
            continue  # Unrelated processes may be inaccessible or already gone.
    return found


def _busy(info: dict[str, Any]) -> bool:
    return _running(info) or bool(_marked_processes(info))


def _save(name: str, info: dict[str, Any]) -> None:
    # The environment may contain credentials. Publish a complete owner-only file atomically.
    with tempfile.NamedTemporaryFile("w", dir=ROOT, delete=False, encoding="utf-8") as tmp:
        try:
            json.dump(info, tmp)
            tmp.close()
            os.replace(tmp.name, ROOT / f"{name}.json")
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _load(name: str) -> dict[str, Any]:
    return json.loads((ROOT / f"{name}.json").read_text(encoding="utf-8"))


def _register(name: str, command: list[str]) -> None:
    """Called once from each role's subshell, after its environment has been initialized."""
    if not (name in NAMES or _is_engine(name)) or not command:
        raise ValueError("Invalid component or empty command")
    if (ROOT / f"{name}.json").exists() and _busy(_load(name)):
        print(f"{name} 已在运行，保留原启动参数")
        return
    workspace = Path(os.environ["CONFIGMAP_PATH"]).resolve().parent
    if workspace.name == "ctrl":
        workspace = workspace.parent
    log_dir = workspace / "log" / name
    if (os.getenv("MOTOR_SINGLE_MANAGER") or os.getenv("MOTOR_DOCKER_MANAGER")) and os.getenv("MOTOR_LOG_PATH"):
        log_dir = Path(os.environ["MOTOR_LOG_PATH"])
    env = dict(os.environ, MOTOR_LOG_PATH=str(log_dir))
    _save(
        name,
        dict(
            command=command,
            env=env,
            cwd=os.getcwd(),
            log=str(log_dir / "console.log"),
            pid=None,
        ),
    )


def _check_engine(name: str, devices: str) -> None:
    if not _is_engine(name):
        raise ValueError(f"无效或保留的实例名：{name}")
    for path in ROOT.glob("*.json"):
        if not _is_engine(path.stem):
            continue
        other = _load(path.stem)
        cards = other["env"].get("MOTOR_START_DEVICES")
        if name != path.stem and devices and cards and set(devices.split(",")).isdisjoint(cards.split(",")):
            continue
        if _busy(other):
            raise ValueError(f"实例名或设备已占用，请先执行 python3 management.py stop {path.stem}")


def _coordinator_sidecars(env: dict[str, str], *, start: bool) -> None:
    owner = env.get("MOTOR_RENDER_SIDECAR_OWNER")
    conductor = env.get("MOTOR_KVC_SIDECAR")
    if not (owner or conductor):
        return
    from lib import docker_utils as docker

    if start:
        if conductor:
            docker.restart_docker_kv_conductor_sidecar()
        if owner:
            docker.restart_docker_render_sidecar(owner)
    else:
        if conductor:
            docker.stop_docker_kv_conductor_sidecar()
        if owner:
            docker.stop_docker_render_sidecar(owner)


def _start(name: str, info: dict[str, Any]) -> None:
    if _running(info):
        return
    env = info["env"].copy()
    if _marked_processes(info):
        raise RuntimeError(f"存在残留进程，请执行 python3 management.py restart {name}")
    if _is_engine(name) and env.get("MOTOR_DOCKER_MANAGER") and not env.get("MOTOR_SINGLE_MANAGER"):
        _check_engine(name, env.get("MOTOR_START_DEVICES", ""))
    if name == "coordinator":
        _coordinator_sidecars(env, start=True)
    info["launch_id"] = uuid.uuid4().hex
    env["MOTOR_LAUNCH_ID"] = info["launch_id"]
    path = Path(info["log"])
    path.parent.mkdir(parents=True, exist_ok=True)
    command = info["command"]
    with path.open("ab") as log:
        log_start = log.tell()
        # A Popen context would wait for the detached service when this CLI returns.
        # pylint: disable-next=consider-using-with
        proc = subprocess.Popen(  # nosec B603
            command,
            cwd=info["cwd"],
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        info.update(pid=proc.pid, start_ticks=_identity(proc.pid))
        _save(name, info)
        try:
            code = proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            return
        print_log_tail(path, log_start)
        raise RuntimeError(f"{name} 启动时退出 (code={code})，请查看 {path}")
    except OSError:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        raise


def _deregister(name: str, info: dict[str, Any]) -> None:
    # Motor clients read configuration at import time. Restore this NM's environment
    # in a short-lived process without modifying the calling shell or other components.
    try:
        subprocess.run(  # nosec B603
            [sys.executable, str(Path(__file__).resolve()), "_deregister"],
            env=info["env"],
            cwd=info["cwd"],
            timeout=10,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        print(f"{name} 注销失败，可能需要等待 Controller 心跳超时后才能重新注册", file=sys.stderr)


def _stop(name: str, info: dict[str, Any]) -> None:
    targets = _marked_processes(info)
    if _running(info):
        tree = _expand_tree({info["pid"]}, all_threads=_is_engine(name))
        for pid in tree:
            if ticks := _identity(pid):
                targets.setdefault(pid, ticks)
    if targets:
        for sig, timeout in ((signal.SIGTERM, 5), (signal.SIGKILL, 1)):
            for pid, ticks in targets.items():
                if ticks and _identity(pid) == ticks:
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                targets = {pid: t for pid, t in targets.items() if t and _identity(pid) == t}
                if not targets:
                    break
                time.sleep(0.05)
            targets.update(_marked_processes(info))
            if not targets:
                break
        if targets:
            raise RuntimeError(f"{name} 未完全退出，残留 PID {list(targets)}")
    if name == "coordinator" and info.get("pid"):
        _coordinator_sidecars(info["env"], start=False)
    if _is_engine(name) and info.get("pid") and info["env"].get("MOTOR_SINGLE_MANAGER"):
        _deregister(name, info)
    info.pop("launch_id", None)
    info.update(pid=None, start_ticks=None)
    _save(name, info)


def _display(name: str, info: dict[str, Any], details: bool) -> None:
    state = "RUNNING" if _running(info) else "EXITED" if info["pid"] else "STOPPED"
    print(f"{name:16} {info['pid'] or '-':>8}  {state:8}  {info['log']}")
    if _is_engine(name) and info["env"].get("SERVICE_ENGINE_LOG_PATH"):
        print(f"  引擎日志目录：{info['env']['SERVICE_ENGINE_LOG_PATH']}")
    if name == "coordinator":
        if owner := info["env"].get("MOTOR_RENDER_SIDECAR_OWNER"):
            from lib.generator.render import docker_render_container_name

            print(f"  Render 日志（宿主机）：docker logs -f {shlex.quote(docker_render_container_name(owner))}")
        if conductor := info["env"].get("MOTOR_KVC_SIDECAR"):
            print(f"  KV Conductor 容器：{conductor}，请在该容器内执行 management.py logs kv-conductor -f")
    if details:
        print(f"  工作目录：{info['cwd']}\n  启动命令：{shlex.join(info['command'])}")


def _manage(action: str, names: list[str]) -> int:
    failed = False
    for name in names:
        try:
            info = _load(name)
            if action in ("stop", "restart"):
                _stop(name, info)
            if action in ("start", "restart"):
                _start(name, info)
            _display(name, info, action == "show")
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            failed = True
    return int(failed)


def main(argv: list[str]) -> int:
    """Role scripts register commands at deployment. Public commands reuse saved state."""
    if argv and argv[0] in ("_register", "_launch", "_deploy", "start", "stop", "restart"):
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (ROOT / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return _run(argv)
    return _run(argv)


def _run(argv: list[str]) -> int:
    if argv == ["_deregister"]:
        from motor.node_manager.api_client.controller_api_client import ControllerApiClient

        return int(not ControllerApiClient.deregister(os.environ["JOB_NAME"]))
    if argv and argv[0] in ("_register", "_launch"):
        if len(argv) < 3:
            raise ValueError("Missing component name or command")
        _register(argv[1], argv[2:])
        return _manage("start", [argv[1]]) if argv[0] == "_launch" else 0
    available = [name for name in NAMES if (ROOT / f"{name}.json").is_file()]
    available.extend(sorted(p.stem for p in ROOT.glob("*.json") if _is_engine(p.stem)))
    if len(argv) == 3 and argv[0] == "_check_idle":
        _check_engine(argv[1], argv[2])
        return 0
    if argv == ["_check_idle"]:
        # Replanning ports under live engines would invalidate their shared port map.
        running = [name for name in available if _busy(_load(name))]
        if running:
            raise ValueError(f"重新部署前请先执行 python3 management.py stop，仍有进程的组件 {running}")
        return 0
    if argv and argv[0] == "_deploy":
        if not argv[1:] or not set(argv[1:]).issubset(available):
            raise ValueError("Missing component configuration")
        for name in available:
            if name not in argv[1:]:
                if _busy(_load(name)):
                    raise ValueError(f"请先停止已从配置移除的组件 {name}")
                (ROOT / f"{name}.json").unlink()
        return _manage("start", argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "show", "start", "stop", "restart", "logs"))
    parser.add_argument("name", nargs="?", help="组件名或实例名，例如 p0、d0、u0")
    parser.add_argument("-f", "--follow", action="store_true")
    parser.add_argument("-n", "--lines", type=int, default=100)
    args = parser.parse_args(argv)
    names = [args.name] if args.name else available
    if args.action == "stop" and not args.name:
        # Stop engines while Controller is still available for deregistration.
        names = sorted(available, key=lambda name: not _is_engine(name))
    if not names or args.name and args.name not in available:
        parser.error("未找到组件，请先在容器中完成部署")
    if args.action == "logs":
        if args.lines < 0:
            parser.error("-n must be non-negative")
        paths = [_load(name)["log"] for name in names]
        os.execv(
            "/usr/bin/tail",
            [
                "tail",
                "-n",
                str(args.lines),
                *(["-F"] if args.follow else []),
                "--",
                *paths,
            ],
        )
    if args.action in ("status", "show"):
        print(f"{'Component':16} {'PID':>8}  {'Status':8}  Log")
    result = _manage(args.action, names)
    if args.action == "status":
        cli = shlex.quote(str(Path(__file__).resolve()))
        print(f"查看日志：python3 {cli} logs {names[0]} -f")
        print(f"启停组件：python3 {cli} stop {names[0]} 或 python3 {cli} start {names[0]}")
    return result


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, KeyError) as error:
        sys.exit(str(error))
