# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from __future__ import annotations

import argparse
import copy
import os
import re
import shlex
import stat
import sys
from itertools import chain
from collections.abc import Callable
from datetime import datetime, timezone

import lib.constant as C
import lib.docker_utils as D
from lib.docker_utils import (
    logger,
    read_json,
    resolve_config_paths,
    validate_pod_layouts,
    validate_instance_nums,
    validate_pd_hybrid_config,
)
from lib.in_place_run import run_in_place
from lib.container_ipc import host_ipc_enabled
from lib.runtime_env import needs_memcache_provider_lock
from lib.log_mount import common_log_root, DEFAULT_LOG_ROOT
from lib.docker_commands import emit as emit_commands
from lib.port_conflict import offer_engine_port_remap
from lib.inference_endpoint import confirm_inference_port


# Set on containers created by the host deploy path. In-container --start manages
# Render and KV Conductor only when this variable is present.
SIDECAR_MANAGE_ENV = "MOTOR_MANAGE_SIDECARS"


def _write_file(path: str, content: str, executable: bool = False) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    if executable:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IXUSR)


def _examples_root(deployer_dir: str) -> str:
    return os.path.dirname(os.path.abspath(deployer_dir))


def _in_place_workspace_slot(role: str | None, job_name: str | None) -> str:
    if not role:
        return "single"
    if D.engine_role_of(role) or role in ("kv_store", D.ROLE_KV_CONDUCTOR, D.ROLE_RENDER):
        named = (job_name or "").strip()
        if named:
            return named
        if role == "kv_store":
            return "kvs"
        if role == D.ROLE_KV_CONDUCTOR:
            return "kvc"
        if role == D.ROLE_RENDER:
            return "render"
        return D.engine_role_of(role)
    return "ctrl"


def _workspace_namespace(container_name: str | None) -> str | None:
    raw = (container_name or os.environ.get("NAME") or "").strip()
    if not raw or raw in {".", ".."} or "/" in raw or "\\" in raw:
        return None
    return raw


def default_in_place_workspace(
    deployer_dir: str,
    role: str | None,
    job_name: str | None,
    container_name: str | None = None,
) -> str:
    parts = [_examples_root(deployer_dir), "motor_workspace"]
    namespace = _workspace_namespace(container_name)
    if namespace:
        parts.append(namespace)
    parts.append(_in_place_workspace_slot(role, job_name))
    return os.path.join(*parts)


def _ensure_workspace(workspace: str) -> bool:
    if os.path.exists(workspace) and not os.path.isdir(workspace):
        logger.error("workspace exists but is not a directory: %s", workspace)
        return False
    try:
        os.makedirs(workspace, exist_ok=True)
    except OSError as exc:
        logger.error("Failed to create workspace %s: %s", workspace, exc)
        return False
    if not os.path.isdir(workspace):
        logger.error("workspace is not a directory: %s", workspace)
        return False
    return True


def _validate_topology(user_config: dict) -> bool:
    deploy_config = user_config.get(C.MOTOR_DEPLOY_CONFIG, {})
    if not isinstance(deploy_config, dict):
        logger.error("motor_deploy_config is required.")
        return False
    if C.HYBRID_INSTANCES_NUM in deploy_config:
        try:
            validate_pd_hybrid_config(user_config)
        except ValueError as exc:
            logger.error("%s", exc)
            return False
    try:
        validate_instance_nums(user_config)
        validate_pod_layouts(user_config)
        D.validate_docker_kv_conductor(user_config)
    except (KeyError, ValueError) as exc:
        logger.error("%s", exc)
        return False
    return True


def _controller_ports(user_config: dict):
    ctrl, obs = D.docker_controller_ports(user_config)
    return [("controller", ctrl), ("controller-obs", obs)]


def _coordinator_ports(user_config: dict, params: D.DockerDeployParams, *, in_place: bool):
    api = (user_config.get(C.MOTOR_COORDINATOR_CONFIG) or {}).get("api_config") or {}
    if in_place:
        infer = int(api.get("coordinator_api_infer_port", D.DEFAULT_COORD_INFER_PORT))
        obs = int(api.get("coordinator_obs_port", D.DEFAULT_COORD_OBS_PORT))
    else:
        infer = params.infer_host_port
        obs = params.obs_host_port
    return [
        ("infer", infer),
        ("mgmt", int(api.get("coordinator_api_mgmt_port", D.DEFAULT_COORD_MGMT_PORT))),
        ("obs", obs),
    ]


def _ports_to_check(
    user_config: dict,
    params: D.DockerDeployParams,
    identity: D.DockerRuntimeIdentity | None,
    in_place: bool = False,
):
    if identity is None:
        ports = _coordinator_ports(user_config, params, in_place=in_place)
        if in_place:
            ports.extend(_controller_ports(user_config))
        if params.kv_conductor_enabled:
            ports.append(("kv-conductor", params.kv_conductor_port))
        if params.render_enabled:
            ports.append(("render", params.render_port))
    else:
        control = D.control_role_of(identity.role)
        ports = []
        if control in ("coordinator", D.ROLE_COORDINATOR_CONTROLLER):
            ports.extend(_coordinator_ports(user_config, params, in_place=True))
        if control in ("controller", D.ROLE_COORDINATOR_CONTROLLER):
            ports.extend(_controller_ports(user_config))
        if D.engine_role_of(identity.role):
            ports.extend(D.collect_engine_listen_ports(user_config, identity.role))
        if identity.role == D.ROLE_KV_CONDUCTOR:
            ports.append(("kv-conductor", params.kv_conductor_port))
        if identity.role == D.ROLE_RENDER and params.render_enabled:
            ports.append(("render", params.render_port))
    return ports


def _select_infer_port(config: dict, configured: int, reserved: set[int], args) -> int | None:
    if not 1 <= configured <= 65535:
        logger.error("Coordinator 推理端口必须在 1 到 65535 之间：%s", configured)
        return None
    workers = (config.get(C.MOTOR_COORDINATOR_CONFIG) or {}).get("inference_workers_config") or {}
    base = int(workers.get("worker_metaserver_base_port", 12000))
    count = int(workers.get("num_workers", 4))
    worker_ports = range(base, base + count) if base > 0 else ()

    def available(port):
        return port not in reserved and port not in worker_ports and not D.port_in_use(port)

    # One-click startup runs preflight again inside the host-network container.
    # A confirmed port must survive both checks, even if the original port becomes free.
    inherited = os.environ.get("MOTOR_CONFIRMED_INFER_PORT") if getattr(args, "start", False) else None
    if inherited is not None:
        if not re.fullmatch(r"[0-9]{1,5}", inherited) or not 1 <= int(inherited) <= 65535:
            logger.error("MOTOR_CONFIRMED_INFER_PORT 必须是 1 到 65535 之间的整数。")
            return None
        port = int(inherited)
        if not available(port):
            logger.error("已确认的 Coordinator 推理端口 %s 已被占用，请重新部署。", port)
            return None
        return port
    if available(configured):
        return configured

    candidates = chain(range(configured + 1, 65536), range(1024, configured))
    candidate = next((p for p in candidates if available(p)), None)
    if candidate is None:
        logger.error("Coordinator 推理端口 %s 已被占用，未找到可用端口。", configured)
        return None
    try:
        confirm_inference_port(configured, candidate)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return None
    if D.port_in_use(candidate):
        logger.error("已确认的 Coordinator 推理端口 %s 已被占用，请重新部署。", candidate)
        return None
    return candidate


def preflight(
    user_config: dict,
    params: D.DockerDeployParams,
    identity: D.DockerRuntimeIdentity | None,
    *,
    in_place: bool = True,
    engine_ports: D.EnginePortOverrides | None = None,
    devices_arg: str | None = None,
    check_devices: bool = True,
    template_fallback: bool = False,
    check_ports: bool = True,
    args=None,
) -> bool:
    ok = True

    if identity is None:
        if params.deploy_mode != C.DEPLOY_MODE_SINGLE_CONTAINER:
            logger.error(
                "motor_deploy_config.deploy_mode is '%s', expected '%s'. "
                "For multi-container PD pass --role, or use deploy.py for Kubernetes.",
                params.deploy_mode,
                C.DEPLOY_MODE_SINGLE_CONTAINER,
            )
            ok = False
    elif params.deploy_mode == C.DEPLOY_MODE_SINGLE_CONTAINER:
        if identity.role != D.ROLE_RENDER:
            logger.error(
                "motor_deploy_config.deploy_mode is '%s'; omit --role for single-container, "
                "or set deploy_mode to a multi-container value (for example infer_service_set).",
                params.deploy_mode,
            )
            ok = False

    config_for_ports = user_config
    if identity is not None and engine_ports and engine_ports.specified():
        config_for_ports = copy.deepcopy(user_config)
        D.apply_engine_port_overrides(config_for_ports, identity.role, engine_ports)

    if check_devices and (identity is None or D.engine_role_of(identity.role)):
        try:
            D.validate_attached_npu_count(
                config_for_ports,
                identity.role if identity else None,
                devices_arg=devices_arg,
                hardware_type=params.hardware_type,
                template_fallback=template_fallback,
            )
        except ValueError as exc:
            logger.error("%s", exc)
            ok = False

    if check_ports and ok and identity is not None and engine_ports is not None and D.engine_role_of(identity.role):
        offer_engine_port_remap(user_config, identity.role, engine_ports, args)
        if engine_ports.specified():
            config_for_ports = copy.deepcopy(user_config)
            D.apply_engine_port_overrides(config_for_ports, identity.role, engine_ports)

    if check_ports:
        # The single-container planner can resolve conflicts for internal services.
        defer_conflicts = identity is None and params.deploy_mode == C.DEPLOY_MODE_SINGLE_CONTAINER
        ports = _ports_to_check(config_for_ports, params, identity, in_place=in_place)
        for label, port in ports:
            if label == "infer":
                reserved = {p for name, p in ports if name != "infer"}
                if identity is not None:
                    # Host one-click creates the sidecars locally. A manual
                    # --start can instead point to sidecars on another node.
                    local_ips = {"127.0.0.1", identity.pod_ip}
                    on_host = not getattr(args, "start", False)
                    if params.render_enabled and (on_host or getattr(args, "render_ip", None) in local_ips):
                        reserved.add(params.render_port)
                    if params.kv_conductor_enabled and (on_host or identity.kv_conductor_ip in local_ips):
                        reserved.add(params.kv_conductor_port)
                selected = _select_infer_port(config_for_ports, port, reserved, args)
                if selected is None:
                    return False
                params.infer_container_port = selected
                if selected != port and args is not None:
                    args.confirmed_infer_port = selected
                continue
            if not D.port_in_use(port):
                continue
            holder = D.describe_port_holder(port)
            held_by = f" by: {holder}" if holder else ""
            if defer_conflicts:
                logger.warning(
                    "Host %s port %s is already in use%s. "
                    "Single-container startup will choose the next free port before any process binds.",
                    label,
                    port,
                    held_by,
                )
                continue
            logger.error(
                "Host %s port %s is already in use%s. "
                "Another process (not this workspace's Motor container) is holding it.",
                label,
                port,
                held_by,
            )
            ok = False

    return ok


def _resolve_probe_inputs(args, user_config: dict) -> tuple[dict, dict[str, list[str]]]:
    return D.resolve_probe_inputs(
        user_config,
        controller_ip=getattr(args, "controller_ip", None),
        coordinator_ip=getattr(args, "coordinator_ip", None),
        controller_probe_ips=getattr(args, "controller_probe_ips", None),
        coordinator_probe_ips=getattr(args, "coordinator_probe_ips", None),
    )


def _prepare_and_render(args, deployer_dir: str):
    user_config_path, env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    user_config = read_json(user_config_path)
    if not _validate_topology(user_config):
        logger.error("Preflight checks failed. Aborting.")
        sys.exit(1)

    try:
        user_config, probe_ips = _resolve_probe_inputs(args, user_config)
        params = D.derive_params(user_config, probe_ips=probe_ips)
    except (KeyError, TypeError, ValueError) as exc:
        logger.error("Failed to derive deploy params: %s", exc)
        sys.exit(1)

    workspace = default_in_place_workspace(
        deployer_dir,
        args.role,
        args.job_name,
        container_name=_container_name_from_args_or_env(args),
    )
    if not _ensure_workspace(workspace):
        logger.error("Preflight checks failed. Aborting.")
        sys.exit(1)
    configmap_path = os.path.join(workspace, "configmap")

    try:
        identity = D.resolve_runtime_identity(
            probe_ips,
            role=args.role,
            job_name=args.job_name,
            pod_ip=args.pod_ip,
            coordinator_ip=args.coordinator_ip,
            controller_ip=args.controller_ip,
            kv_store_ip=args.kv_store_ip,
            kv_store_enabled=params.kv_store_enabled,
            nic_name=getattr(args, "nic_name", None),
            kv_conductor_ip=getattr(args, "kv_conductor_ip", None),
            kv_conductor_enabled=params.kv_conductor_enabled,
            infer_sidecar_ips=False,
        )
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    engine_ports = D.engine_port_overrides_from_args(args)
    try:
        D.validate_engine_port_overrides(identity, engine_ports)
        render_host = _require_render_ip(args, user_config, identity.role if identity else None)
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    if not preflight(
        user_config,
        params,
        identity,
        in_place=True,
        engine_ports=engine_ports,
        devices_arg=getattr(args, "devices", None),
        args=args,
    ):
        logger.error("Preflight checks failed. Aborting.")
        sys.exit(1)

    try:
        D.prepare_configmap(
            deployer_dir,
            configmap_path,
            user_config_path,
            env_config_path,
            role=identity.role if identity else None,
            engine_ports=engine_ports,
            render_host=render_host,
            infer_port=getattr(args, "confirmed_infer_port", None),
            container_name=_container_name_from_args_or_env(args),
            discovery_config=user_config[C.MOTOR_DEPLOY_CONFIG].get("service_discovery_config"),
        )
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    start_motor_path = os.path.join(workspace, "start_motor.sh")
    try:
        script = D.render_start_motor_sh(
            params,
            configmap_path,
            identity=identity,
            nic_name=getattr(args, "nic_name", None),
            pod_ip=getattr(args, "pod_ip", None),
            deployer_dir=deployer_dir,
            container_name=_container_name_from_args_or_env(args),
            devices=getattr(args, "devices", None),
        )
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    _write_file(start_motor_path, script, executable=True)
    logger.info("Artifacts written to %s (start_motor.sh).", workspace)
    return params, workspace, identity


def format_restart_command(argv: list[str] | None = None) -> str:
    raw = list(argv if argv is not None else sys.argv)
    if not raw:
        return "python3 docker_deploy.py --start"
    script = os.path.abspath(raw[0])
    return " ".join(shlex.quote(part) for part in ["python3", script, *raw[1:]])


def _log_role_slug(identity: D.DockerRuntimeIdentity | None) -> str:
    if identity is None:
        return "single"
    role = (identity.role or "unknown").replace("+", "-")
    role = re.sub(r"[^A-Za-z0-9._-]+", "-", role).strip("-._") or "unknown"
    job = (identity.job_name or "").strip()
    if job and re.fullmatch(r"[A-Za-z0-9._-]+", job):
        return f"{role}-{job}"
    return role


def _new_run_log_path(workspace: str, identity: D.DockerRuntimeIdentity | None = None) -> str | None:
    log_dir = os.path.join(workspace, "log")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError as exc:
        logger.error("Failed to create log directory %s: %s", log_dir, exc)
        return None
    slug = _log_role_slug(identity)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    n = 0
    while True:
        name = f"docker-{slug}-{stamp}.log" if n == 0 else f"docker-{slug}-{stamp}-{n}.log"
        path = os.path.join(log_dir, name)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            n += 1
            continue
        except OSError as exc:
            logger.error("Failed to create log file %s: %s", path, exc)
            return None
        os.close(fd)
        return path


def _new_render_log_path(workspace: str) -> str | None:
    log_dir = os.path.join(workspace, "log")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError as exc:
        logger.error("Failed to create log directory %s: %s", log_dir, exc)
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    n = 0
    while True:
        name = f"docker-render-{stamp}.log" if n == 0 else f"docker-render-{stamp}-{n}.log"
        path = os.path.join(log_dir, name)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            n += 1
            continue
        except OSError as exc:
            logger.error("Failed to create Render log file %s: %s", path, exc)
            return None
        os.close(fd)
        return path


def _docker_render_stop_hook(args) -> Callable[[], None] | None:
    from lib.generator.render import is_render_enabled, role_needs_docker_render

    role = getattr(args, "role", None)
    user_config_path, _env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    user_config = read_json(user_config_path)
    stop_render = role_needs_docker_render(role) and is_render_enabled(user_config)
    stop_kvc = D.role_needs_docker_kv_conductor(role) and D.kv_conductor_enabled(user_config)
    if not stop_render and not stop_kvc:
        return None
    main_name = _container_name_from_args_or_env(args)
    if stop_render and not main_name:
        logger.warning("Render lifecycle skipped: --container-name / NAME is empty")
        stop_render = False
    if not stop_render and not stop_kvc:
        return None

    def stop() -> None:
        if stop_kvc:
            D.stop_docker_kv_conductor_sidecar()
        if stop_render:
            D.stop_docker_render_sidecar(main_name)

    return stop


def _restart_docker_render_with_coordinator(args) -> tuple[int, str | None, str | None]:
    """Restart Render. Returns ``(rc, since_unix, render_container_name)``."""
    from lib.generator.render import is_render_enabled, role_needs_docker_render

    if not role_needs_docker_render(getattr(args, "role", None)):
        return 0, None, None
    user_config_path, _env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    if not is_render_enabled(read_json(user_config_path)):
        return 0, None, None
    main_name = _container_name_from_args_or_env(args)
    if not main_name:
        logger.error("Render is enabled but --container-name / NAME is empty")
        return 1, None, None
    since = str(int(datetime.now(timezone.utc).timestamp()))
    try:
        render_name = D.restart_docker_render_sidecar(main_name)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1, None, None
    return 0, since, render_name


def _kv_conductor_sidecar_args(args, probe_ips: dict[str, list[str]]):
    sidecar = copy.copy(args)
    sidecar.role = D.ROLE_KV_CONDUCTOR
    sidecar.container_name = D.docker_kv_conductor_container_name()
    sidecar.job_name = None
    sidecar.devices = None
    sidecar.start = True
    for service in ("coordinator", "controller"):
        direct_ip = None if service in probe_ips else getattr(args, f"{service}_ip", None) or args.pod_ip
        setattr(sidecar, f"{service}_ip", direct_ip)
    sidecar.kv_conductor_ip = None
    return sidecar


def _build_kv_conductor_run_argv(args, deployer_dir: str) -> list[str]:
    _, probe_ips = _resolve_probe_inputs(args, _user_config_for_host_create(args))
    sidecar_args = _kv_conductor_sidecar_args(args, probe_ips)
    env = resolve_enter_env(sidecar_args, deployer_dir)
    image = env["IMAGE"]
    examples = env["EXAMPLES"]
    weight = (env.get("WEIGHT") or "").strip()
    extra = extra_create_bind_paths(sidecar_args, examples)
    inner = build_in_place_inner_command(sidecar_args, deployer_dir)
    argv = [
        "docker",
        "run",
        "-d",
        "--name",
        env["NAME"],
        "-u",
        "root",
        "--net=host",
        "-e",
        f"NAME={env['NAME']}",
    ]
    if weight:
        argv.extend(["-e", f"WEIGHT={weight}"])
    for spec in (
        "/root/ascend/log:/root/ascend/log",
        "/root/.cache:/root/.cache",
        "/var/coredump:/var/coredump",
        "/data:/data",
        f"{examples}:{examples}",
    ):
        argv.extend(["-v", spec])
    if weight:
        argv.extend(["-v", f"{weight}:{weight}:ro"])
    for path in extra:
        argv.extend(["-v", f"{path}:{path}"])
    argv.extend([image, "bash", "-c", inner])
    return argv


def _ensure_kv_conductor_sidecar_on_host(args, deployer_dir: str) -> tuple[int, str | None]:
    role = getattr(args, "role", None)
    if not D.role_needs_docker_kv_conductor(role):
        return 0, None
    try:
        user_config_path, _env_config_path = resolve_config_paths(
            args.config_dir, args.user_config_path, args.env_config_path
        )
        user_config = read_json(user_config_path)
    except (KeyError, TypeError, ValueError) as exc:
        logger.error("%s", exc)
        return 1, None
    if not D.kv_conductor_enabled(user_config):
        return 0, None
    name = D.docker_kv_conductor_container_name()
    if D.container_exists(name):
        logger.info("KV Conductor container %s already exists; leaving it as-is.", name)
        return 0, name
    if not D.docker_available():
        logger.error("docker is not available; cannot create KV Conductor sidecar %s", name)
        return 1, None
    try:
        D.require_pod_ip_and_nic(getattr(args, "pod_ip", None), getattr(args, "nic_name", None))
        argv = _build_kv_conductor_run_argv(args, deployer_dir)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1, None
    logger.info("Creating KV Conductor sidecar %s", name)
    result = D._docker(*argv[1:])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        logger.error("Failed to create KV Conductor container '%s': %s", name, detail)
        return 1, None
    logger.info("KV Conductor sidecar ready as %s (host network; co-located with Coordinator).", name)
    return 0, name


def _restart_docker_kv_conductor_with_coordinator(args, deployer_dir: str) -> int:
    if not D.role_needs_docker_kv_conductor(getattr(args, "role", None)):
        return 0
    user_config_path, _env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    if not D.kv_conductor_enabled(read_json(user_config_path)):
        return 0
    name = D.docker_kv_conductor_container_name()
    if D.container_exists(name):
        try:
            D.restart_docker_kv_conductor_sidecar()
        except ValueError as exc:
            logger.error("%s", exc)
            return 1
        return 0
    create_rc, created = _ensure_kv_conductor_sidecar_on_host(args, deployer_dir)
    if create_rc != 0 or not created:
        logger.error("KV Conductor container '%s' not found; create the management container first.", name)
        return 1
    return 0


def _kv_conductor_log_line(args, deployer_dir: str) -> str | None:
    if not D.role_needs_docker_kv_conductor(getattr(args, "role", None)):
        return None
    user_config_path, _env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    if not D.kv_conductor_enabled(read_json(user_config_path)):
        return None
    workspace = default_in_place_workspace(
        deployer_dir,
        D.ROLE_KV_CONDUCTOR,
        None,
        D.docker_kv_conductor_container_name(),
    )
    log_dir = os.path.join(workspace, "log")
    latest = None
    if os.path.isdir(log_dir):
        candidates = [
            os.path.join(log_dir, name)
            for name in os.listdir(log_dir)
            if name.startswith("docker-kv_conductor-") and name.endswith(".log")
        ]
        if candidates:
            latest = max(candidates, key=os.path.getmtime)
    if latest:
        return f"KV Conductor 日志：{latest}"
    return f"KV Conductor 日志：docker logs {D.docker_kv_conductor_container_name()}"


def _open_render_log_follow(workspace: str, render_name: str, since: str) -> D.RenderLogFollow | None:
    log_path = _new_render_log_path(workspace)
    if log_path is None:
        return None
    follow = D.RenderLogFollow(render_name, log_path, since)
    try:
        follow.start()
    except OSError as exc:
        logger.warning("Failed to follow Render logs: %s", exc)
        follow.stop()
        return None
    print(f"Render 日志：{log_path}", flush=True)
    logger.info("following Render logs for %s into %s since %s", render_name, log_path, since)
    return follow


def _start_in_place(
    workspace: str,
    identity: D.DockerRuntimeIdentity | None = None,
    on_stop: Callable[[], None] | None = None,
    extra_lines: list[str] | None = None,
    only_devices: str | None = None,
) -> int:
    start_motor_path = os.path.join(workspace, "start_motor.sh")
    if not os.path.isfile(start_motor_path):
        logger.error("start_motor.sh not found: %s", start_motor_path)
        return 1
    log_path = _new_run_log_path(workspace, identity)
    if log_path is None:
        return 1
    logger.info("starting Motor in this environment via %s", start_motor_path)
    return run_in_place(
        start_motor_path,
        log_path,
        format_restart_command(),
        on_stop=on_stop,
        extra_lines=extra_lines,
        only_devices=only_devices,
    )


def _print_in_place_banner(
    workspace: str, identity: D.DockerRuntimeIdentity | None, params: D.DockerDeployParams
) -> None:
    print(f"工作目录：{workspace}", flush=True)
    if identity is None or identity.role in ("coordinator", D.ROLE_COORDINATOR_CONTROLLER):
        print(
            f"Coordinator 推理端口默认为 {D.DEFAULT_COORD_INFER_PORT}，本次使用 {params.infer_container_port}。",
            flush=True,
        )
    if identity is None:
        print("正在本环境拉起服务", flush=True)
        return
    print(f"角色：{identity.role}", flush=True)
    print(f"本机 IP：{identity.pod_ip}", flush=True)
    for service, address in (("coordinator", identity.coordinator_ip), ("controller", identity.controller_ip)):
        targets = params.probe_ips.get(service)
        target_text = "后台探测候选 " + ", ".join(targets) if targets else address
        print(f"{service.capitalize()}：{target_text}", flush=True)
    endpoint = D.infer_endpoint(params, identity)
    print(f"推理地址：{endpoint or '无固定入口，外部调用方需自行选择可用 Coordinator'}", flush=True)
    print("正在本环境拉起服务", flush=True)


def run(args, deployer_dir: str) -> int:
    if not getattr(args, "start", False):
        logger.error(
            "Host path is one-click (omit --create / --start) or --create. Pass --start only inside a container."
        )
        return 1
    params, workspace, identity = _prepare_and_render(args, deployer_dir)
    _print_in_place_banner(workspace, identity, params)
    manage_sidecars = _sidecar_management_enabled()
    since = None
    render_name = None
    if manage_sidecars:
        if _restart_docker_kv_conductor_with_coordinator(args, deployer_dir) != 0:
            return 1
        restart_rc, since, render_name = _restart_docker_render_with_coordinator(args)
        if restart_rc != 0:
            return 1
    follow = _open_render_log_follow(workspace, render_name, since) if render_name and since else None

    def on_stop() -> None:
        if manage_sidecars:
            stop_sidecars = _docker_render_stop_hook(args)
            if stop_sidecars is not None:
                stop_sidecars()
        if follow is not None:
            follow.stop()

    extra_lines: list[str] = []
    if follow is not None:
        extra_lines.append(f"Render 日志：{follow.log_path}")
    if manage_sidecars:
        kvc_line = _kv_conductor_log_line(args, deployer_dir)
        if kvc_line:
            extra_lines.append(kvc_line)
            print(kvc_line, flush=True)
    only_devices = (
        D.isolate_start_devices(
            identity.role if identity else None,
            getattr(args, "devices", None),
        )
        or None
    )
    try:
        return _start_in_place(
            workspace,
            identity=identity,
            on_stop=on_stop,
            extra_lines=extra_lines,
            only_devices=only_devices,
        )
    finally:
        if follow is not None:
            follow.stop()


def _parse_role(value: str) -> str:
    try:
        role = D.normalize_docker_role(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if not D.is_supported_docker_role(role):
        raise argparse.ArgumentTypeError(
            f"unknown role {value!r}. Valid: {', '.join(D.DOCKER_MULTI_ROLES)}. "
            "coordinator,controller is an alias for coordinator_controller."
        )
    return role


def _config_dir_from_args(args) -> str:
    return (getattr(args, "config_dir", None) or "").strip()


def _container_name_from_args_or_env(args) -> str:
    return (getattr(args, "container_name", None) or os.environ.get("NAME") or "").strip()


def resolve_enter_env(args, deployer_dir: str) -> dict[str, str]:
    name = (getattr(args, "container_name", None) or "").strip()
    if not name:
        raise ValueError("--container-name is required when creating a container.")
    user_config_path, _env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    env = D.create_env_from_config(user_config_path, deployer_dir)
    env["NAME"] = name
    if getattr(args, "role", None) == D.ROLE_RENDER:
        from lib.generator.render import resolve_render_image

        image, _use_cpu = resolve_render_image(read_json(user_config_path))
        env["IMAGE"] = image
    return env


def _host_bind_source(stripped: str) -> str | None:
    if not stripped.startswith("-v "):
        return None
    spec = stripped[3:].strip().strip('"').strip("'")
    if not spec:
        return None
    if spec.startswith("$"):
        return spec.split(":", 1)[0].strip() or None
    if len(spec) >= 2 and spec[0].isalpha() and spec[1] == ":":
        rest = spec[2:]
        sep = rest.find(":")
        if sep < 0:
            return spec
        return spec[: 2 + sep]
    return spec.split(":", 1)[0].strip() or None


def _resolve_bind_host_path(raw: str, env: dict[str, str]) -> str:
    if not raw.startswith("$"):
        return raw
    name = raw[1:].strip("{}")
    return (env.get(name) or os.environ.get(name) or "").strip()


_AUTO_CREATE_HOST_BIND_PATHS = frozenset(
    {
        "/root/ascend/log",
        "/root/.cache",
        "/var/coredump",
        C.A5_MEMCACHE_PROVIDER_DIR,
        "/var/log",
    }
)


def apply_driver_bind_fallback(template: str) -> str:
    """Use the standard Ascend driver when the compatibility directory is absent."""
    marker = "-v /driver:/driver"
    lines = template.splitlines(keepends=True)
    if not any(line.strip().rstrip("\\").strip() == marker for line in lines):
        return template
    if os.path.isdir("/driver") or not os.path.isdir("/usr/local/Ascend/driver"):
        return template
    logger.info("Host /driver is absent; using /usr/local/Ascend/driver for the KV Store container.")
    return "".join(line for line in lines if line.strip().rstrip("\\").strip() != marker)


def _require_host_binds(template: str, env: dict[str, str] | None = None) -> None:
    missing: list[str] = []
    seen: set[str] = set()
    for line in template.splitlines():
        raw = _host_bind_source(line.strip().rstrip("\\").strip())
        if not raw:
            continue
        host_path = _resolve_bind_host_path(raw, env or {})
        label = host_path or raw
        if label in seen:
            continue
        seen.add(label)
        if host_path and os.path.normpath(host_path) in _AUTO_CREATE_HOST_BIND_PATHS:
            try:
                os.makedirs(host_path, exist_ok=True)
            except OSError as exc:
                raise ValueError(f"Failed to create host bind directory {host_path}: {exc}") from exc
        if not host_path or not os.path.exists(host_path):
            missing.append(label)
    if missing:
        raise ValueError(
            "Host bind path(s) do not exist: %s. "
            "Create them, or remove the corresponding -v lines from "
            "ENTER_DOCKER_RUN_A2 / ENTER_DOCKER_RUN_A3 / ENTER_DOCKER_RUN_A5 / "
            "ENTER_DOCKER_RUN_CTRL / ENTER_DOCKER_RUN_KVS." % ", ".join(missing)
        )


def _require_a5_host_devices(template: str) -> None:
    """Check selected A5 device mappings before replacing any containers."""
    missing: list[str] = []
    for line in template.splitlines():
        entry = line.strip().rstrip("\\").strip()
        if not entry.startswith(("--device ", "--device=")):
            continue
        path = entry[len("--device") + 1 :].strip().split(":", 1)[0]
        try:
            mode = os.stat(path).st_mode
        except OSError:
            mode = 0
        if not (stat.S_ISCHR(mode) or stat.S_ISDIR(mode)):
            missing.append(path)
    if missing:
        raise ValueError(
            "A5 Docker device path(s) unavailable: %s. Check the host driver and --devices." % ", ".join(missing)
        )


def _enter_line_is_weight(line: str) -> bool:
    stripped = line.strip().rstrip("\\").strip()
    return stripped.startswith("-e WEIGHT=") or (stripped.startswith("-v ") and "$WEIGHT" in stripped)


def apply_enter_weight(template: str, weight: str | None) -> str:
    if (weight or "").strip():
        return template
    return "".join(line for line in template.splitlines(keepends=True) if not _enter_line_is_weight(line))


def drop_duplicate_bind_mounts(template: str, env: dict[str, str] | None = None) -> str:
    """Drop a later ``-v`` whose container path is already mounted.

    Docker rejects the create when two binds use the same destination, which
    happens when ``weight_mount_path`` is ``/data`` (or another path the
    template already mounts). The earlier mount still exposes that path.
    """
    seen: set[str] = set()
    kept: list[str] = []
    dropped: list[str] = []
    for line in template.splitlines(keepends=True):
        stripped = line.strip().rstrip("\\").strip()
        if stripped.startswith("-v "):
            spec = stripped[3:].strip()
            if not D.bind_mount_is_new(spec, seen, env):
                dest = D.bind_mount_destination(spec, env)
                if dest:
                    dropped.append(dest)
                continue
        kept.append(line)
    if dropped:
        logger.info(
            "Skipped duplicate bind mount(s) already present in the docker run template: %s",
            ", ".join(dropped),
        )
    return "".join(kept)


def apply_log_root_bind(template: str, log_root: str, env: dict[str, str]) -> str:
    if log_root == DEFAULT_LOG_ROOT:
        return template
    covering: dict[str, bool] = {}
    for line in template.splitlines():
        stripped = line.strip().rstrip("\\").strip()
        if stripped.startswith("-v "):
            spec = stripped[3:].strip().strip('"').strip("'")
            destination = D.bind_mount_destination(spec, env)
            if destination:
                destination = destination.replace("\\", "/")
            if destination and (log_root == destination or log_root.startswith(destination.rstrip("/") + "/")):
                # Duplicate destinations keep their first bind, as in drop_duplicate_bind_mounts.
                covering.setdefault(destination, "ro" in spec.rsplit(":", 1)[-1].split(","))
    if covering:
        # A nested mount determines access even when its parent appears first.
        if covering[max(covering, key=len)]:
            raise ValueError(f"Log root {log_root} is covered by a read-only bind")
        return template
    if ":" in log_root or _IMAGE_BASH not in template:
        raise ValueError(f"Cannot add Docker log bind for {log_root}")
    try:
        os.makedirs(log_root, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"Failed to create log bind directory {log_root}: {exc}") from exc
    bind = shlex.quote(f"{log_root}:{log_root}")
    return template.replace(_IMAGE_BASH, f"-v {bind} \\\n  {_IMAGE_BASH}", 1)


def apply_enter_shm(template: str, dshm_size: str | None, *, ipc_host: bool = False) -> str:
    if not ipc_host and not (dshm_size or "").strip():
        return template
    shm_option = "--ipc=host" if ipc_host else f"--shm-size={D.k8s_quantity_to_docker_shm(dshm_size)}"
    kept: list[str] = []
    replaced = False
    for line in template.splitlines(keepends=True):
        stripped = line.strip().rstrip("\\").strip()
        if stripped.startswith("--shm-size="):
            indent = line[: len(line) - len(line.lstrip())]
            cont = " \\\n" if line.rstrip().endswith("\\") else "\n"
            kept.append(f"{indent}{shm_option}{cont}")
            replaced = True
            continue
        kept.append(line)
    if not replaced:
        return template
    return "".join(kept)


def _enter_template_attaches_npu(template: str) -> bool:
    return template is not C.ENTER_DOCKER_RUN_CTRL and template is not C.ENTER_DOCKER_RUN_KVS


def enter_docker_run_template(role: str | None, hardware_type: str | None = None) -> str:
    control, engine = D.split_docker_role(role)
    if not hardware_type:
        raise ValueError("motor_deploy_config.hardware_type is required to select A2/A5 vs A3 docker-run template.")
    if control and not engine:
        D.npu_docker_card_count(hardware_type)
        return C.ENTER_DOCKER_RUN_CTRL
    if engine == "kv_store":
        D.npu_docker_card_count(hardware_type)
        return C.ENTER_DOCKER_RUN_KVS
    if engine == D.ROLE_KV_CONDUCTOR:
        D.npu_docker_card_count(hardware_type)
        return C.ENTER_DOCKER_RUN_CTRL
    if engine == D.ROLE_RENDER:
        D.npu_docker_card_count(hardware_type)
        return C.ENTER_DOCKER_RUN_CTRL
    # Must check A5-Pod16 before the generic "16 cards => A3" branch.
    # Ascend950-Pod16: same-host UBG (davinci0-15). UBOE uses Ascend950 (8 cards).
    if hardware_type in C.HARDWARE_TYPE_A5_POD16:
        return C.ENTER_DOCKER_RUN_A5_POD16
    if D.npu_docker_card_count(hardware_type) == 16:
        return C.ENTER_DOCKER_RUN_A3
    if hardware_type in C.HARDWARE_TYPE_A5:
        return C.ENTER_DOCKER_RUN_A5
    return C.ENTER_DOCKER_RUN_A2


def _enter_davinci_id(stripped: str) -> int | None:
    for prefix in ("--device /dev/davinci", "--device=/dev/davinci"):
        if stripped.startswith(prefix):
            rest = stripped[len(prefix) :]
            if rest.isdigit():
                return int(rest)
    return None


def apply_enter_devices(template: str, devices_arg: str | None, *, attach_npu: bool) -> str:
    raw = (devices_arg or "").strip()
    if not attach_npu:
        if raw:
            logger.info("Ignoring --devices; this docker-run template does not attach NPU.")
        return template
    if not raw:
        return template
    wanted = D.parse_visible_device_ids(raw)
    wanted_set = set(wanted)
    present: set[int] = set()
    for line in template.splitlines():
        device_id = _enter_davinci_id(line.strip().rstrip("\\").strip())
        if device_id is not None:
            present.add(device_id)
    missing = [device_id for device_id in wanted if device_id not in present]
    if missing:
        raise ValueError(
            f"--devices {raw} includes card(s) {missing} not in the NPU docker-run template. "
            "A2/A5 templates list davinci0-7; A3 lists davinci0-15. Pick listed cards."
        )
    visible = ",".join(str(device_id) for device_id in wanted)
    kept: list[str] = []
    inserted_env = False
    for line in template.splitlines(keepends=True):
        stripped = line.strip().rstrip("\\").strip()
        device_id = _enter_davinci_id(stripped)
        if device_id is not None and device_id not in wanted_set:
            continue
        if not inserted_env and stripped.startswith("--device"):
            indent = line[: len(line) - len(line.lstrip())]
            kept.append(f"{indent}-e ASCEND_VISIBLE_DEVICES={visible} \\\n")
            inserted_env = True
        kept.append(line)
    if not inserted_env:
        raise ValueError("NPU docker-run template has no --device /dev/davinciN matching --devices.")
    return "".join(kept)


def _path_under(path: str, prefix: str) -> bool:
    path_abs = os.path.abspath(path)
    prefix_abs = os.path.abspath(prefix)
    return path_abs == prefix_abs or path_abs.startswith(prefix_abs + os.sep)


def _deploy_config_from_args(args) -> dict:
    user_config_path = (getattr(args, "user_config_path", None) or "").strip()
    if not user_config_path:
        config_dir = _config_dir_from_args(args)
        user_config_path = os.path.join(config_dir, "user_config.json")
    user_config = read_json(user_config_path)
    deploy = user_config.get(C.MOTOR_DEPLOY_CONFIG)
    if not isinstance(deploy, dict):
        raise ValueError("motor_deploy_config is required.")
    return deploy


def _hardware_type_from_args(args) -> str:
    deploy = _deploy_config_from_args(args)
    hardware_type = deploy.get(C.HARDWARE_TYPE)
    if not hardware_type:
        raise ValueError("motor_deploy_config.hardware_type is required.")
    D.npu_docker_card_count(hardware_type)
    return hardware_type


def _dshm_size_from_args(args) -> str | None:
    return D._derive_dshm_size(_deploy_config_from_args(args))


def extra_create_bind_paths(args, examples_dir: str) -> list[str]:
    from lib.generator.render import role_needs_docker_render

    paths: list[str] = []
    config_dir = _config_dir_from_args(args)
    if config_dir:
        paths.append(os.path.abspath(config_dir))
    for attr in ("user_config_path", "env_config_path"):
        value = (getattr(args, attr, None) or "").strip()
        if value:
            paths.append(os.path.dirname(os.path.abspath(value)))
    if role_needs_docker_render(getattr(args, "role", None)) or D.role_needs_docker_kv_conductor(
        getattr(args, "role", None)
    ):
        paths.append(D.DOCKER_SOCK)
    extra: list[str] = []
    seen: set[str] = set()
    for path in paths:
        if _path_under(path, examples_dir) or path in seen:
            continue
        seen.add(path)
        extra.append(path)
    return extra


def _insert_before_image(template: str, lines: list[str]) -> str:
    if not lines:
        return template
    kept: list[str] = []
    inserted = False
    for line in template.splitlines(keepends=True):
        if not inserted and '"$IMAGE"' in line:
            kept.extend(lines)
            inserted = True
        kept.append(line)
    return "".join(kept)


def insert_create_binds(template: str, host_paths: list[str]) -> str:
    return _insert_before_image(template, [f"  -v {shlex.quote(path)}:{shlex.quote(path)} \\\n" for path in host_paths])


def insert_docker_env(template: str, name: str, value: str) -> str:
    return _insert_before_image(template, [f"  -e {name}={shlex.quote(value)} \\\n"])


def _host_deploy_manages_sidecars(role: str | None) -> bool:
    """Host-created management / single-container processes own the sidecars."""
    from lib.generator.render import role_needs_docker_render

    return role_needs_docker_render(role) or D.role_needs_docker_kv_conductor(role)


def _sidecar_management_enabled() -> bool:
    return os.environ.get(SIDECAR_MANAGE_ENV) == "1"


def _require_render_ip(args, user_config: dict, role: str | None) -> str | None:
    """Management --start must be told where the user created Render."""
    from lib.generator.render import is_render_enabled, role_needs_docker_render

    render_ip = (getattr(args, "render_ip", None) or "").strip()
    enabled = is_render_enabled(user_config)
    if render_ip and not enabled:
        raise ValueError("--render-ip was set but render_config.enable is false.")
    needs = role_needs_docker_render(role)
    if render_ip and not needs:
        raise ValueError("--render-ip is only valid on the management role that calls Render.")
    if enabled and needs and not render_ip:
        raise ValueError(
            "--render-ip is required when Render is enabled. "
            "Container deploy does not assume where the user created the Render container."
        )
    return render_ip or None


def _append_host_sidecar_ips(args, argv: list[str]) -> None:
    """Host one-click already placed the sidecars. Write that decision into the inner --start."""
    from lib.generator.render import is_render_enabled, role_needs_docker_render

    user_config_path, _env_config_path = resolve_config_paths(
        getattr(args, "config_dir", None),
        getattr(args, "user_config_path", None),
        getattr(args, "env_config_path", None),
    )
    user_config = read_json(user_config_path)
    user_config, probe_ips = _resolve_probe_inputs(args, user_config)
    params = D.derive_params(user_config, probe_ips=probe_ips)
    if params.kv_conductor_enabled and not (getattr(args, "kv_conductor_ip", None) or "").strip():
        identity = D.resolve_runtime_identity(
            probe_ips,
            role=getattr(args, "role", None),
            job_name=getattr(args, "job_name", None),
            pod_ip=getattr(args, "pod_ip", None),
            coordinator_ip=getattr(args, "coordinator_ip", None),
            controller_ip=getattr(args, "controller_ip", None),
            kv_store_ip=getattr(args, "kv_store_ip", None),
            kv_store_enabled=params.kv_store_enabled,
            nic_name=getattr(args, "nic_name", None),
            kv_conductor_enabled=True,
        )
        if identity is not None and identity.role != D.ROLE_KV_CONDUCTOR and identity.kv_conductor_ip:
            argv += ["--kv-conductor-ip", identity.kv_conductor_ip]
    role = getattr(args, "role", None)
    if (
        is_render_enabled(user_config)
        and role_needs_docker_render(role)
        and not (getattr(args, "render_ip", None) or "").strip()
    ):
        argv += ["--render-ip", "127.0.0.1"]


def build_in_place_inner_command(args, deployer_dir: str) -> str:
    script = os.path.join(os.path.abspath(deployer_dir), "docker_deploy.py")
    argv = ["python3", script, "--start"]
    config_dir = _config_dir_from_args(args)
    if config_dir:
        argv += ["--config_dir", os.path.abspath(config_dir)]
    else:
        argv += [
            "--user_config_path",
            os.path.abspath((getattr(args, "user_config_path", None) or "").strip()),
            "--env_config_path",
            os.path.abspath((getattr(args, "env_config_path", None) or "").strip()),
        ]
    name = _container_name_from_args_or_env(args)
    if name:
        argv += ["--container-name", name]
    role = getattr(args, "role", None)
    if role:
        argv += ["--role", role]
    job_name = getattr(args, "job_name", None)
    if job_name:
        argv += ["--instance-name", job_name]
    for flag, attr in (
        ("--pod-ip", "pod_ip"),
        ("--nic-name", "nic_name"),
        ("--coordinator-ip", "coordinator_ip"),
        ("--controller-ip", "controller_ip"),
        ("--kv-store-ip", "kv_store_ip"),
        ("--kv-conductor-ip", "kv_conductor_ip"),
        ("--render-ip", "render_ip"),
    ):
        value = getattr(args, attr, None)
        if value:
            argv += [flag, str(value)]
    _append_host_sidecar_ips(args, argv)
    for flag, attr in (
        ("--controller-probe-ips", "controller_probe_ips"),
        ("--coordinator-probe-ips", "coordinator_probe_ips"),
        ("--node-manager-port", "node_manager_port"),
        ("--data-parallel-rpc-port", "data_parallel_rpc_port"),
        ("--kv-port", "kv_port"),
        ("--base-port", "base_port"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            argv += [flag, str(value)]
    command = " ".join(shlex.quote(part) for part in argv)
    if getattr(args, "confirmed_infer_port", None) is not None:
        command = f"MOTOR_CONFIRMED_INFER_PORT={int(args.confirmed_infer_port)} " + command
    return command


_IMAGE_BASH = C.ENTER_DOCKER_RUN_IMAGE_BASH


def attach_one_click_command(template: str, inner: str) -> str:
    body = template.rstrip()
    if not body.endswith(_IMAGE_BASH):
        raise ValueError('docker run template must end with "$IMAGE" bash')
    script = inner + "; exec bash"
    return body[: -len(_IMAGE_BASH)] + f'"$IMAGE" bash -c {shlex.quote(script)}\n'


def attach_render_create_rollback(command: str, main_name: str, *sidecar_names: str) -> str:
    """Remove sidecars if ``docker run`` fails before the main container exists."""
    names = [name for name in sidecar_names if name]
    if not names:
        return command
    main_q = shlex.quote(main_name)
    rms = "\n".join(f"    docker rm -f {shlex.quote(name)} >/dev/null 2>&1 || true" for name in names)
    return (
        f"{command.rstrip()}\n"
        "docker_run_status=$?\n"
        'if [ "$docker_run_status" -ne 0 ]; then\n'
        f"  if ! docker inspect {main_q} >/dev/null 2>&1; then\n"
        f"{rms}\n"
        "  fi\n"
        '  exit "$docker_run_status"\n'
        "fi\n"
    )


def _validate_one_click_identity(args, deployer_dir: str, *, check_ports: bool = True) -> None:
    user_config_path, _env_config_path = resolve_config_paths(
        args.config_dir, args.user_config_path, args.env_config_path
    )
    user_config = read_json(user_config_path)
    if not _validate_topology(user_config):
        raise ValueError("Preflight checks failed.")
    user_config, probe_ips = _resolve_probe_inputs(args, user_config)
    params = D.derive_params(user_config, probe_ips=probe_ips)
    identity = D.resolve_runtime_identity(
        probe_ips,
        role=args.role,
        job_name=args.job_name,
        pod_ip=args.pod_ip,
        coordinator_ip=args.coordinator_ip,
        controller_ip=args.controller_ip,
        kv_store_ip=args.kv_store_ip,
        kv_store_enabled=params.kv_store_enabled,
        nic_name=getattr(args, "nic_name", None),
        kv_conductor_ip=getattr(args, "kv_conductor_ip", None),
        kv_conductor_enabled=params.kv_conductor_enabled,
    )
    engine_ports = D.engine_port_overrides_from_args(args)
    D.validate_engine_port_overrides(identity, engine_ports)
    D.validate_attached_npu_count(
        user_config,
        identity.role if identity else None,
        devices_arg=getattr(args, "devices", None),
        hardware_type=params.hardware_type,
        template_fallback=True,
    )
    if not preflight(
        user_config,
        params,
        identity,
        in_place=True,
        engine_ports=engine_ports,
        check_devices=False,
        check_ports=check_ports,
        args=args,
    ):
        raise ValueError("Preflight checks failed.")


def _validate_host_create(name: str, image: str) -> None:
    if not D.docker_available():
        raise ValueError("docker is not available on this host.")
    if not D.image_exists(image):
        raise ValueError(f"Image not found locally: {image} (docker image inspect failed).")


def _user_config_for_host_create(args) -> dict:
    user_config_path, _env_config_path = resolve_config_paths(
        getattr(args, "config_dir", None),
        getattr(args, "user_config_path", None),
        getattr(args, "env_config_path", None),
    )
    try:
        return read_json(user_config_path)
    except OSError as exc:
        raise ValueError(f"Cannot read user config to check the Render container: {exc}") from exc


def _occupied_host_containers(args, main_name: str) -> list[str]:
    """Containers this host create would replace: the named one, plus Render when it owns that sibling.

    Management and single-container deploys own ``<name>-vllm-render`` when Render is enabled.
    Engine roles do not. Returns only names that already exist, in delete order.
    """
    from lib.generator.render import (
        docker_render_container_name,
        is_render_enabled,
        resolve_render_image,
        role_needs_docker_render,
    )

    role = getattr(args, "role", None) if args is not None else None
    sibling = None
    if args is not None and role_needs_docker_render(role):
        sibling = docker_render_container_name(main_name)
        if sibling == main_name:
            sibling = None
    kvc_name = (
        D.docker_kv_conductor_container_name() if args is not None and D.role_needs_docker_kv_conductor(role) else None
    )
    main_exists = D.container_exists(main_name)
    sibling_exists = sibling is not None and D.container_exists(sibling)
    kvc_exists = kvc_name is not None and D.container_exists(kvc_name)
    if not main_exists and not sibling_exists and not kvc_exists:
        return []

    owned = [main_name]
    user_config = None
    if sibling is not None or kvc_name is not None:
        user_config = _user_config_for_host_create(args)
    if sibling is not None:
        if is_render_enabled(user_config):
            image, _use_cpu = resolve_render_image(user_config)
            if not D.image_exists(image):
                raise ValueError(f"Render image not found locally: {image} (docker image inspect failed).")
            owned.append(sibling)
    if kvc_name is not None and D.kv_conductor_enabled(user_config):
        owned.append(kvc_name)
    return [name for name in owned if D.container_exists(name)]


def _offer_replace_existing_containers(
    names: list[str],
    *,
    remove_fn: Callable[[str], None] | None = None,
    input_fn: Callable[[str], str] | None = None,
    isatty_fn: Callable[[], bool] | None = None,
) -> None:
    """Ask before ``docker rm -f`` on containers this host create would replace.

    ``y`` / ``yes`` removes every name. ``N``, empty input, EOF, or a non-TTY stdin
    aborts and leaves the containers in place.
    """
    if not names:
        return
    remove = remove_fn or D.remove_container
    ask = input_fn or input
    tty = isatty_fn or sys.stdin.isatty
    shown = ", ".join(names)
    if not tty():
        raise ValueError(
            f"Container already exists: {shown}. stdin is not a TTY, so nothing was removed. "
            "Re-run in a terminal and answer y to delete and continue, "
            f"or docker rm -f {shown}."
        )
    for name in names:
        logger.error("[Container] %s already exists.", name)
    logger.error("[Container] Enter y=delete and continue, N=abort.")
    while True:
        try:
            answer = ask(f"[Container] {shown} -> y / N: ").strip().lower()
        except EOFError as exc:
            raise ValueError(f"Container already exists: {shown}. No interactive input; nothing was removed.") from exc
        if answer in ("", "n", "no"):
            raise ValueError(
                f"Container already exists: {shown}. Left in place. "
                f"Answer y to delete and continue, or docker exec -it {names[0]} bash and pass --start."
            )
        if answer in ("y", "yes"):
            for name in names:
                remove(name)
            return
        logger.error("[Container] invalid input %r. Enter y or N.", answer)


def _replace_occupied_host_containers(args, main_name: str) -> None:
    _offer_replace_existing_containers(_occupied_host_containers(args, main_name))


def _ensure_render_sidecar_on_host(args, deployer_dir: str, main_name: str) -> tuple[int, str | None]:
    """Create Docker Render sibling after main-container checks pass.

    Failure aborts main-container create. Returns ``(0, name)`` when a sibling
    exists, ``(0, None)`` when Render is not needed, or ``(1, None)`` on error.
    """
    from lib.generator.render import is_render_enabled, role_needs_docker_render

    try:
        user_config_path, _env_config_path = resolve_config_paths(
            args.config_dir, args.user_config_path, args.env_config_path
        )
        user_config = read_json(user_config_path)
        render_name = D.ensure_docker_render_sidecar(
            main_name,
            user_config,
            getattr(args, "role", None),
        )
    except (KeyError, TypeError, ValueError) as exc:
        logger.error("%s", exc)
        return 1, None
    if render_name:
        logger.info(
            "Docker Render sidecar ready as %s (host network; Coordinator uses 127.0.0.1).",
            render_name,
        )
        return 0, render_name
    role = getattr(args, "role", None)
    if role_needs_docker_render(role) and is_render_enabled(user_config):
        logger.error("Render sidecar was not created; skip main container %s", main_name)
        return 1, None
    return 0, None


def _run_enter(args, deployer_dir: str, *, start_service: bool = False) -> int:
    try:
        env = resolve_enter_env(args, deployer_dir)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    if start_service:
        try:
            if getattr(args, "role", None) != D.ROLE_RENDER:
                D.require_pod_ip_and_nic(getattr(args, "pod_ip", None), getattr(args, "nic_name", None))
            # Ports are checked after an existing container is removed. A leftover
            # container on the host network is the usual reason those ports look busy.
            _validate_one_click_identity(args, deployer_dir, check_ports=False)
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("%s", exc)
            return 1
    try:
        _validate_host_create(env["NAME"], env["IMAGE"])
        hardware_type = _hardware_type_from_args(args)
        template = enter_docker_run_template(getattr(args, "role", None), hardware_type)
        dshm_size = _dshm_size_from_args(args)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    attach_npu = _enter_template_attaches_npu(template)
    devices_arg = getattr(args, "devices", None)
    env_config_path = None
    ipc_host = False
    try:
        command = apply_enter_devices(template, devices_arg, attach_npu=attach_npu)
        if attach_npu:
            user_config_path, env_config_path = resolve_config_paths(
                args.config_dir, args.user_config_path, args.env_config_path
            )
            env_config = read_json(env_config_path)
            user_config = read_json(user_config_path)
            role = getattr(args, "role", None)
            ipc_host = host_ipc_enabled(env_config)
            D.validate_attached_npu_count(
                user_config,
                role,
                devices_arg=devices_arg,
                hardware_type=hardware_type,
                template_fallback=True,
            )
            if hardware_type in C.HARDWARE_TYPE_A5:
                if needs_memcache_provider_lock(user_config, env_config, D.engine_role_of(role)):
                    command = insert_create_binds(command, [C.A5_MEMCACHE_PROVIDER_DIR])
                _require_a5_host_devices(command)
                physical_ids = sorted(
                    card
                    for line in command.splitlines()
                    if (card := _enter_davinci_id(line.strip().rstrip("\\").strip())) is not None
                )
                command = insert_docker_env(
                    command, C.A5_DOCKER_PHYSICAL_IDS_ENV, ",".join(str(card) for card in physical_ids)
                )
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    command = insert_create_binds(command, extra_create_bind_paths(args, env["EXAMPLES"]))
    command = apply_enter_weight(command, env.get("WEIGHT"))
    try:
        config_dir = getattr(args, "config_dir", None)
        env_path = getattr(args, "env_config_path", None)
        user_path = getattr(args, "user_config_path", None)
        if env_config_path is None and (config_dir or env_path or user_path):
            _, env_config_path = resolve_config_paths(config_dir, user_path, env_path)
        log_root = common_log_root(read_json(env_config_path)) if env_config_path else DEFAULT_LOG_ROOT
        command = apply_log_root_bind(command, log_root, env)
    except (OSError, TypeError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    try:
        command = apply_enter_shm(command, dshm_size, ipc_host=ipc_host)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    command = apply_driver_bind_fallback(command)
    try:
        _require_host_binds(command, env)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    command = drop_duplicate_bind_mounts(command, env)
    if not attach_npu and "--device" in command:
        logger.error(
            "This docker-run template must not contain --device. Edit ENTER_DOCKER_RUN_CTRL or ENTER_DOCKER_RUN_KVS."
        )
        return 1
    try:
        _replace_occupied_host_containers(args, env["NAME"])
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    if start_service:
        try:
            _validate_one_click_identity(args, deployer_dir, check_ports=True)
            command = attach_one_click_command(command, build_in_place_inner_command(args, deployer_dir))
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("%s", exc)
            return 1
    kvc_rc, kvc_name = _ensure_kv_conductor_sidecar_on_host(args, deployer_dir)
    if kvc_rc != 0:
        return 1
    render_rc, render_name = _ensure_render_sidecar_on_host(args, deployer_dir, env["NAME"])
    if render_rc != 0:
        if kvc_name:
            D.remove_docker_kv_conductor_sidecar()
        return 1
    command = attach_render_create_rollback(command, env["NAME"], kvc_name, render_name)
    if _host_deploy_manages_sidecars(getattr(args, "role", None)):
        command = insert_docker_env(command, SIDECAR_MANAGE_ENV, "1")
    print(command, end="", flush=True)
    merged = os.environ.copy()
    merged.update(env)
    try:
        os.execvpe("/bin/bash", ["bash", "-c", command], merged)
    except OSError:
        if kvc_name:
            D.remove_docker_kv_conductor_sidecar()
        if render_name:
            D.remove_docker_render_sidecar(env["NAME"])
        return 1
    if kvc_name:
        D.remove_docker_kv_conductor_sidecar()
    if render_name:
        D.remove_docker_render_sidecar(env["NAME"])
    return 1


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automated Docker deployment for MindIE Motor. "
        "Omit --create/--start to create a container and start Motor on this TTY. "
        "Pass --create to only create the container (bash, no Motor). "
        "Pass --start inside a container to start Motor. "
        "Omit --role for single-container; pass --role for one host-network role."
    )
    # 必传参数
    parser.add_argument(
        "--config_dir",
        "--dir",
        type=str,
        default=None,
        required=False,
        help="Directory containing user_config.json and env.json. "
        "Mutually exclusive with --config/--env. "
        "Must be passed on the command line, not taken from the environment.",
    )
    parser.add_argument(
        "--container-name",
        type=str,
        default=None,
        help="Container name. Required when creating a container. "
        "If this name already exists, a terminal asks before deleting it. "
        "A management deploy with Render or KV affinity also offers to delete "
        "<name>-vllm-render and motor-kvc. Non-interactive runs abort and do not replace an existing container.",
    )
    parser.add_argument(
        "--role",
        type=_parse_role,
        default=None,
        metavar="ROLE",
        help="Start one role. Omit for single-container. "
        "Dedicated management container: --role coordinator,controller "
        "(no NPU devices). Engine create attaches NPUs. "
        "--role render creates/starts the vLLM Render sibling (no NPU). "
        "Control-plane and engine cannot share a container. "
        "One-click (no --create) needs the same identity flags as --start. "
        "Valid: " + ", ".join(D.DOCKER_MULTI_ROLES) + ".",
    )
    parser.add_argument(
        "--instance-name",
        dest="job_name",
        type=str,
        default=None,
        help="This engine instance, e.g. p0 / d0 / u0. One container is one instance. "
        "Required for --role prefill/decode/union. Forbidden for other roles.",
    )
    coordinator_targets = parser.add_mutually_exclusive_group()
    controller_targets = parser.add_mutually_exclusive_group()
    coordinator_targets.add_argument(
        "--coordinator-ip",
        type=str,
        default=None,
        help="Direct-mode Coordinator access target IPv4, not its listen address. Required for "
        "prefill/decode/union/kv_store/kv_conductor and --role controller; defaults to --pod-ip for "
        "--role coordinator / coordinator_controller. With probe discovery, calls use "
        "service_discovery_config.probe_ips.coordinator or --coordinator-probe-ips instead; "
        "these inputs are mutually exclusive.",
    )
    controller_targets.add_argument(
        "--controller-ip",
        type=str,
        default=None,
        help="Direct-mode Controller access target IPv4, not its listen address. Required for "
        "prefill/decode/union/kv_store/kv_conductor and --role coordinator; defaults to --pod-ip for "
        "--role controller / coordinator_controller. With probe discovery, calls use "
        "service_discovery_config.probe_ips.controller or --controller-probe-ips instead; "
        "these inputs are mutually exclusive.",
    )
    controller_targets.add_argument(
        "--controller-probe-ips",
        default=None,
        help="Comma-separated Controller candidate IPs, probed by callers. Mutually exclusive with "
        "--controller-ip and JSON service_discovery_config.probe_ips.controller.",
    )
    coordinator_targets.add_argument(
        "--coordinator-probe-ips",
        default=None,
        help="Comma-separated Coordinator candidate IPs, probed by callers. Mutually exclusive with "
        "--coordinator-ip and JSON service_discovery_config.probe_ips.coordinator.",
    )
    parser.add_argument(
        "--pod-ip",
        type=str,
        default=None,
        help="This host's HCCL IPv4 (same as vllm-ascend local_ip), also the default component listen address. "
        "Required for one-click and --start. Not required for --create. "
        "Loopback is rejected.",
    )
    parser.add_argument(
        "--nic-name",
        type=str,
        default=None,
        help="Host NIC for HCCL/Gloo/TP (same as vllm-ascend nic_name). "
        "Required for one-click and --start. Not required for --create. "
        "Exports HCCL_IF_IP and GLOO/TP/HCCL_SOCKET_IFNAME. "
        "--pod-ip must be this NIC's IPv4.",
    )
    # 可选、常用参数
    parser.add_argument(
        "--show-commands",
        action="store_true",
        help="Print docker_deploy.py commands from user_config.json and exit. "
        "Does not create a container or start Motor. "
        "One inference container is one server. Management, kv_store, Render and KV Conductor share server 1. "
        "Pass --start to print the in-container plan: which containers to create on each server, "
        "then the --start command to run inside each container. Render and KV Conductor are included when enabled. "
        "Without --start, print host one-click commands. That management command launches the sidecars itself.",
    )
    parser.add_argument(
        "--start",
        action="store_true",
        dest="start",
        help="Prepare the workspace and start Motor in this environment. "
        "Does not create a container. Pass this after you are inside a container. "
        "Requires --pod-ip and --nic-name except --role render.",
    )
    parser.add_argument(
        "--create",
        action="store_true",
        dest="create",
        help="Create the container only (bash, Motor not started). "
        "Uses the docker run template in this file "
        "(image/weight from user_config.json). "
        "Pass --config_dir and --container-name. "
        "Does not require --pod-ip or --nic-name unless KV affinity is enabled "
        "(management --create then starts motor-kvc and needs --pod-ip / --nic-name). "
        "Dedicated management --create must pass --role coordinator,controller "
        "(or coordinator / controller) and uses ENTER_DOCKER_RUN_CTRL "
        "with no /dev/davinci* nodes. --role kv_store uses ENTER_DOCKER_RUN_KVS "
        "(no NPU devices; binds driver, /driver, /var/log). "
        "--role kv_conductor uses ENTER_DOCKER_RUN_CTRL (no NPU devices). Otherwise uses "
        "ENTER_DOCKER_RUN_A2 (davinci0-7), ENTER_DOCKER_RUN_A3 (davinci0-15), "
        "ENTER_DOCKER_RUN_A5 (davinci0-7 plus A5 UB paths), or ENTER_DOCKER_RUN_A5_POD16 (davinci0-15) from hardware_type "
        "(every card in that template, or only --devices if passed). "
        "UBOE: hardware_type=Ascend950 and env.json AGRC uboe:device or ub_ctp:device "
        "(pass --nic-name on --start). "
        "Same-host UBG: Ascend950-Pod16 and ub_rtp:device. "
        "A5 engines use the template's explicit device mappings. "
        "Does not write EXAMPLES or CONFIG_DIR into the container; "
        "--start must pass --config_dir again. "
        "Passes NAME into the container so --start workspaces split by container name.",
    )
    parser.add_argument(
        "--devices",
        type=str,
        help="Host NPU ids, e.g. '0' or '0,1'. Engine/single create keeps only those "
        "--device /dev/davinciN lines already in the A2/A5 or A3 template and sets "
        "-e ASCEND_VISIBLE_DEVICES; omit to attach every card in that template. "
        "Ignored for dedicated control-plane, kv_store and kv_conductor create. "
        "On --start with --role prefill/decode/union, limits this process to those "
        "cards, exports MOTOR_START_DEVICES for NodeManager and this parent "
        "(so a second --start / Ctrl+C only reaps this instance), and keeps its "
        "config under a per-instance config directory. "
        "Host one-click inner --start does not forward --devices. "
        "Omit on --start to use every card already attached to the container; "
        "unmarked --start still reaps every Motor/vLLM leftover in this container.",
    )
    # 不常用，兜底
    parser.add_argument(
        "--user_config_path",
        "--config",
        type=str,
        help="Path to user_config.json. Requires --env. Cannot be used with --config_dir.",
    )
    parser.add_argument(
        "--env_config_path",
        "--env",
        type=str,
        help="Path to env.json. Requires --config. Cannot be used with --config_dir.",
    )
    parser.add_argument(
        "--kv-store-ip",
        type=str,
        default=None,
        help="KV Cache Store host IP. Required when KV is enabled except --role kv_store "
        "(defaults to --pod-ip). Error if KV is disabled.",
    )
    parser.add_argument(
        "--kv-conductor-ip",
        type=str,
        default=None,
        help="KV Conductor host IP. Required on container --start when KV Conductor is enabled, "
        "except --role kv_conductor (uses --pod-ip). Host one-click fills this itself. "
        "Error if conductor is disabled.",
    )
    parser.add_argument(
        "--render-ip",
        type=str,
        default=None,
        dest="render_ip",
        help="Render host IP. Required on container --start of the management role when Render is enabled. "
        "Host one-click uses 127.0.0.1 because it creates Render on the same machine. "
        "Error if Render is disabled, or if set on a role that does not call Render.",
    )
    parser.add_argument(
        "--node-manager-port",
        type=int,
        default=None,
        dest="node_manager_port",
        help="Override this engine container's node_manager_port in the workspace configmap. "
        "Only with --role prefill/decode/union. Omit to keep user_config.json.",
    )
    parser.add_argument(
        "--data-parallel-rpc-port",
        type=int,
        default=None,
        dest="data_parallel_rpc_port",
        help="Override this engine container's data_parallel_rpc_port. Only with --role prefill/decode/union.",
    )
    parser.add_argument(
        "--kv-port",
        type=int,
        default=None,
        dest="kv_port",
        help="Override this engine container's kv_port (occupies kv_port .. kv_port+NPU cards). "
        "Only with --role prefill/decode/union.",
    )
    parser.add_argument(
        "--base-port",
        type=int,
        default=None,
        dest="base_port",
        help="Override this engine container's endpoint base_port (service/mgmt). "
        "Only with --role prefill/decode/union.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_arguments()
    deployer_dir = os.path.dirname(os.path.abspath(__file__))
    if getattr(args, "show_commands", False):
        if args.controller_probe_ips is not None or args.coordinator_probe_ips is not None:
            print(
                "--show-commands cannot be combined with --controller-probe-ips or --coordinator-probe-ips. "
                "Set motor_deploy_config.service_discovery_config.probe_ips in user_config.json instead.",
                file=sys.stderr,
            )
            sys.exit(2)
        sys.exit(
            emit_commands(
                args.config_dir,
                os.path.join(deployer_dir, "docker_deploy.py"),
                in_container=bool(args.start),
                create=bool(args.create),
            )
        )
    if getattr(args, "create", False) and getattr(args, "start", False):
        logger.error("Pass only one of --create and --start.")
        sys.exit(1)
    if getattr(args, "start", False):
        sys.exit(run(args, deployer_dir))
    sys.exit(_run_enter(args, deployer_dir, start_service=not getattr(args, "create", False)))


if __name__ == "__main__":
    main()
