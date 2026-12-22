# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
"""ModelArts role discovery for the in-container Motor deploy path.

Each ModelArts unit runs this process before ``docker_deploy.py --start``. It
reads the platform RankTable, asks every peer which role it runs, publishes
``/etc/hosts`` aliases for the discovered roles, and finally launches the
unmodified ``docker_deploy.py``.

The roles named in ``--required`` are passed to ``docker_deploy.py`` under
their ``/etc/hosts`` alias, not their Pod IP. This process keeps re-discovering
the peers while Motor runs, so when a peer unit is restarted with a new Pod IP
only the managed hosts block changes and the other units reach it again under
the same name.

``--role`` takes a comma-separated list, because one unit may run several Motor
roles in the same Pod and they all share that Pod IP. The discovery process
answers with the whole list, so a peer asking for ``controller`` finds the unit
that also runs ``coordinator``.

The command line is written as for ``docker_deploy.py``. This process handles
``--required`` and ``--start`` itself and passes every other argument through
unchanged; the role of this unit is read from ``--role``.

Exit semantics follow K8s: when the supervised ``docker_deploy.py`` exits, this
process exits with the same code and does not restart it. The platform owns
restarts.

ModelArts 多角色分离场景下的角色发现进程，用于容器内的 Motor 部署流程。

每个 ModelArts 推理单元在执行 ``docker_deploy.py --start`` 之前先运行本进程。
本进程读取平台注入的 RankTable，逐个询问对端所承担的角色，为已发现的角色
维护 ``/etc/hosts`` 别名，最后拉起未做任何修改的 ``docker_deploy.py``。

``--required`` 中列出的角色以 ``/etc/hosts`` 别名而不是 Pod IP 传给
``docker_deploy.py``。Motor 运行期间本进程持续重新发现对端，因此某个对端单元重启
换了一个 Pod IP 后，只有托管的 hosts 块发生变化，其它单元用同一个名字就能重新找到它。

``--role`` 允许用逗号分隔填写多个角色，因为一个单元可能在同一 Pod 内运行多个 Motor
角色，它们共用该 Pod 的 IP。本进程在应答时返回整个角色列表，因此询问 ``controller``
的单元也能找到同时运行 ``coordinator`` 的那个单元。

命令行按 ``docker_deploy.py`` 的写法给出。本进程自行处理 ``--required`` 和
``--start``，其余参数原样透传；本单元自身的角色从 ``--role`` 读取。

退出语义与 K8s 保持一致：被监管的 ``docker_deploy.py`` 退出后，本进程以相同的
退出码退出，且不会重新拉起它；重启由平台负责。
"""

from __future__ import annotations

import argparse
import http.server
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEPLOYER_DIR = Path(__file__).resolve().parent.parent
HOSTS_PATH = Path("/etc/hosts")

DISCOVERY_PORT_ENV = "MOTOR_DISCOVERY_PORT"
DEFAULT_DISCOVERY_PORT = 18000
RANK_TABLE_ENV = "GLOBAL_RANK_TABLE_FILE_PATH"
DEFAULT_RANK_TABLE_PATH = "/user/global/config/global_rank_table.json"
POD_IP_ENV = "POD_IP"
HOSTS_ALIAS_ENV = "MOTOR_DISCOVERY_HOSTS_ALIAS"
REFRESH_INTERVAL_ENV = "MOTOR_DISCOVERY_REFRESH_INTERVAL"
DEFAULT_REFRESH_INTERVAL = 10.0
WAIT_TIMEOUT_ENV = "MOTOR_DISCOVERY_WAIT_TIMEOUT"
DEFAULT_WAIT_TIMEOUT = 1800.0
POLL_INTERVAL = 10.0

MANAGED_MARK = "# managed-by-ma-discover"
MANAGED_BEGIN = f"{MANAGED_MARK}:begin"
MANAGED_END = f"{MANAGED_MARK}:end"
DEFAULT_HOSTS_ALIAS = {
    "coordinator": "motor-coordinator",
    "controller": "motor-controller",
    "kv_conductor": "motor-kvc",
    "kv_store": "motor-kvs",
    "render": "motor-render",
}

ENGINE_ROLES = ("prefill", "decode", "union")
CONTROL_ROLES = ("coordinator", "controller")
VALID_MOTOR_ROLES = CONTROL_ROLES + ENGINE_ROLES + ("kv_store", "kv_conductor", "render")
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")

logger = logging.getLogger("ma-discover")


def normalize_role(value: str) -> str:
    """Normalise one role spelling. Every token is one Motor role."""
    role = value.strip().lower()
    if role not in VALID_MOTOR_ROLES:
        raise argparse.ArgumentTypeError(f"unknown role {value!r}. Valid: {', '.join(VALID_MOTOR_ROLES)}.")
    return role


def parse_roles(value: str) -> list[str]:
    """Comma-separated roles of one unit, in the order given, without duplicates.

    ``--role`` and ``--required`` share this parser: a unit either runs several
    roles itself or waits for several roles to appear. A unit that runs several
    roles shares one Pod IP, so every role it lists maps to that IP.
    """
    roles: list[str] = []
    for item in value.split(","):
        role = normalize_role(item) if item.strip() else None
        if role and role not in roles:
            roles.append(role)
    return roles


def configure_logging() -> None:
    """Log to stderr with timestamps, interleaved with docker_deploy.py output."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )


def rank_table_path() -> str:
    return (os.environ.get(RANK_TABLE_ENV) or "").strip() or DEFAULT_RANK_TABLE_PATH


def read_rank_table(path: str) -> dict[str, str]:
    """Map the Pod IP of every server entry to its ``group_id``. Empty while the table is not ready.

    ``server_ip`` is the Pod IP. ``server_id`` is the host IP and must not be used.
    A Pod IP that appears in several groups keeps the first ``group_id``.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("status") != "completed":
        return {}
    groups: dict[str, str] = {}
    for group in data.get("server_group_list") or []:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id", "")).strip()
        for server in group.get("server_list") or []:
            if not isinstance(server, dict):
                continue
            ip = str(server.get("server_ip") or "").strip()
            if ip and ip not in groups:
                groups[ip] = group_id
    return groups


def current_pod_ip() -> str:
    ip = (os.environ.get(POD_IP_ENV) or "").strip()
    if not ip:
        raise SystemExit(f"{POD_IP_ENV} is not set; ModelArts injects it into every unit container.")
    try:
        return socket.inet_ntoa(socket.inet_aton(ip))
    except OSError as exc:
        raise SystemExit(f"{POD_IP_ENV}={ip!r} is not a valid IPv4 address.") from exc


def resolve_nic(pod_ip: str) -> str:
    """Return the NIC that owns ``pod_ip``, using the same lookup as docker_deploy.py."""
    sys.path.insert(0, str(DEPLOYER_DIR))
    import lib.docker_utils as D  # noqa: E402  pylint: disable=import-outside-toplevel

    for _index, name in socket.if_nameindex():
        if name == "lo":
            continue
        try:
            if D.ip_from_nic(name) == pod_ip:
                return name
        except ValueError:
            continue
    raise SystemExit(f"No NIC owns {POD_IP_ENV}={pod_ip}. docker_deploy.py requires --nic-name to be that NIC.")


def query_peer(ip: str, port: int, timeout: float = 1.5) -> list[str] | None:
    """Ask the discovery process on ``ip`` which roles it runs. None means not reachable yet.

    The reply carries every role of that unit, because one unit may run several
    roles in the same Pod under the same IP.
    """
    try:
        with urllib.request.urlopen(f"http://{ip}:{port}/", timeout=timeout) as response:
            body = response.read(4096)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    reported = payload.get("roles")
    if not isinstance(reported, list):
        return None
    roles = [role for role in reported if isinstance(role, str) and role in VALID_MOTOR_ROLES]
    return roles or None


def discover_peers(
    ips: list[str], self_ip: str, self_roles: list[str], port: int, known: dict[str, str] | None = None
) -> dict[str, str]:
    """Map every role of the RankTable to the Pod IP that runs it, by asking each discovery process.

    ``ips`` is the current RankTable membership, so a role that is no longer in it
    is dropped. A unit that is in the RankTable but has not answered yet, for
    example one that is restarting, keeps the roles recorded in ``known``.

    Every role a unit reports is registered against that unit's Pod IP, so a unit
    running ``coordinator`` and ``controller`` fills both names with one address.
    """
    peers: dict[str, str] = {}
    known_ips_of: dict[str, list[str]] = {}
    for role, ip in (known or {}).items():
        known_ips_of.setdefault(ip, []).append(role)
    for ip in ips:
        if ip == self_ip:
            for role in self_roles:
                peers[role] = self_ip
            continue
        reported = query_peer(ip, port) or known_ips_of.get(ip, [])
        for peer_role in reported:
            if peer_role in VALID_MOTOR_ROLES:
                peers[peer_role] = ip
    return peers


def role_address(role: str, peers: dict[str, str]) -> str:
    """Pod IP that serves ``role``, or an empty string when the role has not been found."""
    return peers.get(role, "")


def missing_roles(required: list[str], peers: dict[str, str]) -> list[str]:
    """Required roles that have not answered yet."""
    return [role for role in required if not role_address(role, peers)]


def load_alias_map() -> dict[str, str]:
    """Hosts aliases: defaults, overridden by MOTOR_DISCOVERY_HOSTS_ALIAS='role=alias,role=alias'."""
    aliases = dict(DEFAULT_HOSTS_ALIAS)
    for item in (os.environ.get(HOSTS_ALIAS_ENV) or "").split(","):
        item = item.strip()
        if not item:
            continue
        role, sep, alias = item.partition("=")
        role, alias = role.strip(), alias.strip()
        if not sep or role not in aliases or not NAME_PATTERN.fullmatch(alias):
            raise SystemExit(f"{HOSTS_ALIAS_ENV} entry {item!r} must be 'role=alias' with a known role.")
        aliases[role] = alias
    return aliases


def render_hosts_block(peers: dict[str, str], aliases: dict[str, str]) -> str:
    lines = [MANAGED_BEGIN]
    lines += [f"{ip}\t{aliases[role]}" for role, ip in sorted(peers.items()) if role in aliases]
    lines.append(MANAGED_END)
    return "\n".join(lines) + "\n"


def write_hosts_file(path: Path, content: str) -> None:
    """Rewrite the hosts file in place.

    A container's ``/etc/hosts`` is a bind mount, and a mount point cannot be
    replaced by rename: ``os.replace`` would fail with ``EBUSY``. Writing into
    the existing file keeps the mount point and its inode intact, which is what
    the rest of the container resolves through, so that is what this does.
    """
    with path.open("w", encoding="utf-8") as handle:
        handle.write(content)


def split_managed_block(lines: list[str]) -> tuple[list[str], bool]:
    """Split hosts lines into ``(lines outside the managed block, block was well formed)``.

    A lone begin marker with no matching end marker must not swallow the rest of
    the file: that would delete the platform's own entries (the Pod's hostname,
    for one). So the whole file is scanned first, and the managed range is only
    dropped when a matching end marker is found; otherwise every line is kept and
    a fresh block is appended after them.
    """
    begin = next((i for i, line in enumerate(lines) if line.strip() == MANAGED_BEGIN), None)
    if begin is None:
        return lines, True
    end = next((i for i, line in enumerate(lines) if i > begin and line.strip() == MANAGED_END), None)
    if end is None:
        return lines, False
    return lines[:begin] + lines[end + 1 :], True


def update_hosts(path: Path, block: str) -> bool:
    """Replace the managed block in the hosts file. Return True when the file content changed.

    Lines outside the managed block are kept as they are.
    """
    try:
        current = path.read_text(encoding="utf-8")
    except OSError:
        current = ""
    kept, well_formed = split_managed_block(current.splitlines(keepends=True))
    if not well_formed:
        logger.warning(
            "%s has a %s marker without a matching %s marker; keeping every line and appending a new block",
            path,
            MANAGED_BEGIN,
            MANAGED_END,
        )
    body = "".join(kept).rstrip("\n")
    updated = (body + "\n\n" + block) if body else block
    if updated == current:
        return False
    write_hosts_file(path, updated)
    return True


def write_hosts(peers: dict[str, str], aliases: dict[str, str]) -> None:
    """Publish the current peers to /etc/hosts. Best effort: a read-only hosts file is not fatal."""
    block = render_hosts_block(peers, aliases)
    try:
        if update_hosts(HOSTS_PATH, block):
            logger.info("hosts updated:\n%s", block.rstrip())
    except OSError as exc:
        logger.warning("cannot update %s: %s", HOSTS_PATH, exc)


class WhoamiHandler(http.server.BaseHTTPRequestHandler):
    """GET / answers with this unit's roles and Pod IP as JSON."""

    server_version = "ma-discover/1.0"

    def do_GET(self) -> None:  # noqa: N802  pylint: disable=invalid-name
        payload = json.dumps(self.server.whoami).encode("utf-8")  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002,ANN401  pylint: disable=arguments-differ
        logger.debug("http %s", fmt % args)


def start_http_server(roles: list[str], pod_ip: str, port: int) -> http.server.ThreadingHTTPServer:
    """Bind before any peer lookup so that peers can already identify this unit.

    ``roles`` is the whole list, because one unit may run several Motor roles in
    the same Pod: a peer asking for ``controller`` must be able to find this unit
    even though it also runs ``coordinator``.
    """
    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", port), WhoamiHandler)
    except OSError as exc:
        raise SystemExit(f"cannot listen on discovery port {port}: {exc}") from exc
    server.whoami = {"roles": list(roles), "pod_ip": pod_ip}  # type: ignore[attr-defined]
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="whoami-http", daemon=True).start()
    logger.info("who-am-I listening on 0.0.0.0:%s as roles=%s pod_ip=%s", port, ",".join(roles), pod_ip)
    return server


# Flags docker_deploy.py defines for the address of each role.
# Every one of them accepts a host name: docker_deploy.py only checks that the
# value is not empty and Motor resolves it through /etc/hosts.
ROLE_ADDRESS_FLAG = {
    "coordinator": "--coordinator-ip",
    "controller": "--controller-ip",
    "kv_store": "--kv-store-ip",
    "kv_conductor": "--kv-conductor-ip",
    "render": "--render-ip",
}
# Flags this process computes itself. A value on the command line is rejected instead of ignored.
RESERVED_FLAGS = ("--pod-ip", "--nic-name")
# Flag this process generates for engine roles. A hand-written value would be overridden silently.
GENERATED_FLAGS = ("--instance-name",)
USAGE = "Usage: ma_discover.py <docker_deploy.py arguments> [--required ROLES]"


def usage(message: str) -> str:
    return f"{message}\n{USAGE}"


def flag_value(argv: list[str], flag: str) -> str | None:
    """Value of the first ``flag value`` pair in ``argv``, or None when ``flag`` is absent."""
    for index, item in enumerate(argv[:-1]):
        if item == flag:
            return argv[index + 1]
    return None


def take_flag(argv: list[str], flag: str) -> tuple[list[str], str | None]:
    """Remove every ``flag value`` pair from ``argv``. Return the remaining arguments and the last value."""
    rest: list[str] = []
    value: str | None = None
    index = 0
    while index < len(argv):
        if argv[index] == flag and index + 1 < len(argv):
            value = argv[index + 1]
            index += 2
        else:
            rest.append(argv[index])
            index += 1
    return rest, value


def check_arguments(argv: list[str]) -> list[str]:
    """Refuse the flags this process owns and return the roles of this unit.

    ``--role`` is needed to answer other units and may list several roles, since
    one unit can run more than one Motor role in the same Pod.

    Which combinations are legal is decided by ``docker_deploy.py``, not here:
    this process only reports what the unit runs and passes ``--role`` on
    unchanged, so the two never disagree about the rule.

    ``--pod-ip`` and ``--nic-name`` are derived from POD_IP and the host NICs,
    and an engine unit gets its ``--instance-name`` from the RankTable, so none
    of them may be given by hand.
    """
    role_value = flag_value(argv, "--role")
    if role_value is None:
        raise SystemExit(usage("--role is required: this unit must tell peers which roles it runs."))
    try:
        roles = parse_roles(role_value)
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(usage(str(exc))) from exc
    for flag in RESERVED_FLAGS:
        if flag in argv:
            raise SystemExit(usage(f"{flag} is not accepted; this process derives it from {POD_IP_ENV}."))
    if any(role in ENGINE_ROLES for role in roles):
        for flag in GENERATED_FLAGS:
            if flag in argv:
                raise SystemExit(usage(f"{flag} is not accepted for an engine role; this process generates it."))
    return roles


def split_arguments(argv: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Sort the command line into the roles of this unit, the roles to wait for, and the arguments to pass on.

    Nothing is inferred: every argument that this process does not handle itself
    is passed to docker_deploy.py unchanged.
    """
    roles = check_arguments(argv)
    rest, required_value = take_flag(argv, "--required")
    rest = [item for item in rest if item != "--start"]
    try:
        required = parse_roles(required_value or "")
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(usage(str(exc))) from exc
    return roles, required, rest


def build_command(
    roles: list[str],
    instance: str | None,
    required: list[str],
    pod_ip: str,
    nic: str,
    peers: dict[str, str],
    aliases: dict[str, str],
    passthrough: list[str],
) -> list[str]:
    """Full ``docker_deploy.py`` command line.

    Order: ``--start``, the arguments given on the command line, then what this
    process derives. A role in ``required`` is added under its hosts alias when
    the role has been discovered and the command line does not already contain
    its address flag; a hand-written address flag is left as it is.

    A unit that runs several roles needs no address for its own roles: they live
    on its own Pod IP, which is passed as ``--pod-ip``.
    """
    argv = [sys.executable, str(DEPLOYER_DIR / "docker_deploy.py"), "--start"]
    argv += passthrough
    if instance is not None:
        argv += ["--instance-name", instance]
    argv += ["--pod-ip", pod_ip, "--nic-name", nic]
    for peer_role in required:
        flag = ROLE_ADDRESS_FLAG.get(peer_role)
        if peer_role in roles or flag is None or flag in passthrough:
            continue
        if role_address(peer_role, peers):
            argv += [flag, aliases[peer_role]]
    return argv


def run(roles: list[str], required: list[str], passthrough: list[str]) -> int:
    pod_ip = current_pod_ip()
    port = int(os.environ.get(DISCOVERY_PORT_ENV) or DEFAULT_DISCOVERY_PORT)
    nic = resolve_nic(pod_ip)
    table = rank_table_path()
    aliases = load_alias_map()
    server = start_http_server(roles, pod_ip, port)
    lock = threading.Lock()
    peers: dict[str, str] = {role: pod_ip for role in roles}
    stop = threading.Event()
    is_engine = any(role in ENGINE_ROLES for role in roles)

    def hosts_loop() -> None:
        """Ask every RankTable IP who it is, then sync the managed /etc/hosts block."""
        interval = float(os.environ.get(REFRESH_INTERVAL_ENV) or DEFAULT_REFRESH_INTERVAL)
        while not stop.wait(interval):
            # Pass the last known peers in so that a restarting unit keeps its
            # entries until it answers again, then replace the peers with the result.
            with lock:
                known = dict(peers)
            found = discover_peers(list(read_rank_table(table)), pod_ip, roles, port, known)
            with lock:
                peers.clear()
                peers.update(found)
                snapshot = dict(peers)
            write_hosts(snapshot, aliases)

    try:
        logger.info("waiting for roles %s from RankTable %s", required or "none", table)
        deadline = time.monotonic() + float(os.environ.get(WAIT_TIMEOUT_ENV) or DEFAULT_WAIT_TIMEOUT)
        while True:
            groups = read_rank_table(table)
            with lock:
                known = dict(peers)
            found = discover_peers(list(groups), pod_ip, roles, port, known)
            with lock:
                peers.clear()
                peers.update(found)
                snapshot = dict(peers)
            missing = missing_roles(required, snapshot)
            # An engine unit must also find its own group_id before it can be started.
            group_id = groups.get(pod_ip, "")
            if is_engine and not group_id:
                missing.append(f"{POD_IP_ENV}={pod_ip} in the RankTable")
            if not missing:
                break
            if time.monotonic() >= deadline:
                logger.error("timeout waiting for %s; discovered %s", missing, sorted(snapshot))
                return 1
            logger.info("still waiting for %s; discovered %s", missing, sorted(snapshot))
            time.sleep(POLL_INTERVAL)
        instance = f"role-{group_id}" if is_engine else None
        logger.info("required roles are ready: %s", sorted(snapshot))
        write_hosts(snapshot, aliases)
        threading.Thread(target=hosts_loop, name="hosts-refresh", daemon=True).start()

        argv = build_command(roles, instance, required, pod_ip, nic, snapshot, aliases, passthrough)
        logger.info("starting: %s", " ".join(argv))
        try:
            child = subprocess.Popen(argv)  # pylint: disable=consider-using-with
        except OSError as exc:
            logger.error("cannot start docker_deploy.py: %s", exc)
            return 1

        def forward_signal(signum, _frame) -> None:  # noqa: ANN001
            """Hand the signal to docker_deploy.py, which stops the Motor services itself."""
            try:
                child.send_signal(signum)
            except OSError:
                pass

        previous = {sig: signal.signal(sig, forward_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            code = child.wait()
        finally:
            stop.set()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        logger.info("docker_deploy.py exited with code %s; exiting with the same code", code)
        return code
    finally:
        stop.set()
        server.shutdown()
        server.server_close()


HELP = (
    """ModelArts role discovery and launcher for docker_deploy.py.

Arguments are written exactly as for docker_deploy.py. This process handles the
flags listed below and passes every other argument to `docker_deploy.py --start`
unchanged.

Handled by this process:
  --required ROLES     comma-separated roles that must be discovered before this
                       unit starts; each is passed to docker_deploy.py under its
                       /etc/hosts alias (MOTOR_DISCOVERY_HOSTS_ALIAS) unless the
                       command line already has its address flag
  --role ROLE          comma-separated roles this unit runs. One unit may run
                       several roles in the same Pod and they share its Pod IP;
                       peers see every role in GET / (the who-am-I reply)
  --start              added by this process

Not accepted:
  --pod-ip, --nic-name           derived from POD_IP and the host NICs
  --instance-name                generated for --role prefill/decode/union

``--role coordinator,controller`` is the two roles on one Pod IP. That is the only
spelling: each token is one Motor role, and every role of this unit is reported to
peers under its own name.

docker_deploy.py is taken from the parent directory of this script:
  """
    + str(DEPLOYER_DIR)
    + """
"""
)


def main() -> None:
    argv = sys.argv[1:]
    if not argv or "-h" in argv or "--help" in argv:
        raise SystemExit(HELP)
    roles, required, passthrough = split_arguments(argv)
    configure_logging()
    raise SystemExit(run(roles, required, passthrough))


if __name__ == "__main__":
    main()
