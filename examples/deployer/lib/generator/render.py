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

import importlib.util
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


RENDER_CONTAINER_NAME = "vllm-render"
ASCEND_DRIVER_VOLUME_NAME = "ascend-driver-lib64"
ASCEND_DRIVER_PATH = "/usr/local/Ascend/driver/lib64"
LOCAL_RENDER_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_RENDERER_NUM_WORKERS = 4
COMMON_RENDER_LAUNCH_ARGS = {
    "model",
    "served_model_name",
    "chat_template",
    "chat_template_content_format",
    "default_chat_template_kwargs",
    "tokenizer",
    "tokenizer_mode",
    "tokenizer_revision",
    "revision",
    "hf_config_path",
    "max_model_len",
    "max_logprobs",
    "tool_call_parser",
    "reasoning_parser",
    "language_model_only",
    "dtype",
    "limit_mm_per_prompt",
    "mm_processor_kwargs",
    "trust_request_chat_template",
    "exclude_tools_when_tool_choice_none",
    "lora_modules",
    "skip_tokenizer_init",
}
RENDER_BACKEND_LAUNCH_ARGS = {
    "rust": COMMON_RENDER_LAUNCH_ARGS | {"reasoning_effort_map", "tool_strict_level"},
    "python": COMMON_RENDER_LAUNCH_ARGS
    | {
        "hf_overrides",
        "renderer_num_workers",
        "enable_auto_tool_choice",
        "trust_remote_code",
        "allowed_media_domains",
        "allowed_local_media_path",
        "mm_processor_cache_gb",
        "disable_mm_preprocessor_cache",
    },
}
SHARED_RENDER_ENGINE_ARGS = {
    "chat_template",
    "chat_template_content_format",
    "default_chat_template_kwargs",
    "tokenizer",
    "tokenizer_mode",
    "tokenizer_revision",
    "trust_remote_code",
    "dtype",
    "language_model_only",
    "limit_mm_per_prompt",
    "mm_processor_kwargs",
}
PREFILL_RENDER_ENGINE_ARGS = {"max_model_len"}
DECODE_RENDER_ENGINE_ARGS = {
    "enable_auto_tool_choice",
    "reasoning_parser",
    "tool_call_parser",
}
INHERITED_RENDER_ENGINE_ARGS = SHARED_RENDER_ENGINE_ARGS | PREFILL_RENDER_ENGINE_ARGS | DECODE_RENDER_ENGINE_ARGS
MANAGED_RENDER_LAUNCH_ARGS = {
    "disable_access_log_for_endpoints",
    "host",
    "model_tag",
    "port",
}
RENDER_CACHE_ROOT = "/tmp/vllm-render-cache"  # nosec B108 - container-local cache
RUST_RENDER_LAUNCHER = """\
import importlib.util
import os
import sys

spec = importlib.util.find_spec("vllm")
binary = "vllm-rs"
if spec and spec.origin:
    candidate = os.path.join(os.path.dirname(spec.origin), "vllm-rs")
    if os.path.isfile(candidate):
        binary = candidate
os.execvp(binary, [binary, *sys.argv[1:]])
"""
CPU_RENDER_LAUNCHER = "from vllm.entrypoints.cli.main import main; main()"
CPU_RENDER_SITECUSTOMIZE = """\
import importlib.util

_find_spec = importlib.util.find_spec
importlib.util.find_spec = lambda name, *args, **kwargs: (
    None if name in {"triton", "pytorch-triton-xpu"} else _find_spec(name, *args, **kwargs)
)
import vllm.triton_utils
importlib.util.find_spec = _find_spec

from vllm import platforms
from vllm.platforms.cpu import CpuPlatform

platforms.current_platform = CpuPlatform()
"""


@dataclass(frozen=True)
class RenderLaunchSpec:
    """Render process and image settings for deployment."""

    image: str
    use_cpu_image: bool
    model: str
    served_model_names: tuple[str, ...]
    port: int
    launch_args: dict[str, Any]
    bind_host: str
    backend: str


def _normalize_served_model_names(value: Any, field: str = "vLLM engine_config.served_model_name") -> list[str]:
    if isinstance(value, str) and value:
        return [value]
    if isinstance(value, list) and value and all(isinstance(item, str) and item for item in value):
        return value
    raise ValueError(f"{field} must be a non-empty string or list of strings")


def _resolve_model_config(engine_section: dict[str, Any], section_name: str) -> tuple[str, list[str]]:
    from .. import constant as C
    from ..runtime_env import vllm_served_names

    if engine_section.get(C.ENGINE_TYPE, C.ENGINE_TYPE_VLLM) != C.ENGINE_TYPE_VLLM:
        raise ValueError(f"Render sidecar requires engine_type='vllm' in {section_name}")

    engine_config = engine_section.get(C.ENGINE_CONFIG, {})
    legacy_model_config = engine_section.get("model_config", {})
    model = engine_config.get("model") or legacy_model_config.get("model_path")
    if not isinstance(model, str) or not model:
        raise ValueError(f"{section_name}.engine_config.model is required when Render is enabled")
    return model, vllm_served_names(engine_section, model)


def _resolve_render_engine_sections(user_config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    from lib.generator.engine import is_hybrid_deploy

    from .. import constant as C

    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    if is_hybrid_deploy(deploy_config):
        section_name = C.MOTOR_ENGINE_UNION_CONFIG
        return [(section_name, user_config.get(section_name, {}))]

    sections = [
        (C.MOTOR_ENGINE_PREFILL_CONFIG, user_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG, {})),
    ]
    decode = user_config.get(C.MOTOR_ENGINE_DECODE_CONFIG)
    if decode is not None:
        sections.append((C.MOTOR_ENGINE_DECODE_CONFIG, decode))
    return sections


def _resolve_render_model(engine_sections: list[tuple[str, dict[str, Any]]]) -> tuple[str, list[str]]:
    first_section_name, first_section = engine_sections[0]
    model = _resolve_model_config(first_section, first_section_name)
    for section_name, section in engine_sections[1:]:
        if _resolve_model_config(section, section_name)[1] != model[1]:
            raise ValueError("Prefill and decode served_model_name must match when Render is enabled")
    return model


def resolve_render_model(user_config: dict[str, Any]) -> tuple[str, list[str]]:
    """Resolve and validate the model consumed by the Render sidecar."""
    return _resolve_render_model(_resolve_render_engine_sections(user_config))


def _ensure_readonly_host_mount(
    pod_spec: dict[str, Any], container: dict[str, Any], volume_name: str, path: str
) -> None:
    from .. import constant as C

    volumes = pod_spec.setdefault(C.VOLUMES, [])
    if not any(volume.get(C.NAME) == volume_name for volume in volumes):
        volumes.append(
            {
                C.NAME: volume_name,
                C.HOST_PATH: {C.PATH: path, "type": "Directory"},
            }
        )

    mounts = container.setdefault(C.VOLUME_MOUNTS, [])
    if not any(mount.get(C.NAME) == volume_name for mount in mounts):
        mounts.append(
            {
                C.NAME: volume_name,
                C.MOUNT_PATH: path,
                "readOnly": True,
            }
        )


def _path_is_mounted(path: str, destinations: list[str]) -> bool:
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in destinations)


def _serialize_launch_args(launch_args: dict[str, Any]) -> list[str]:
    if not isinstance(launch_args, dict):
        raise ValueError("render_config.launch_args must be an object")

    args: list[str] = []
    normalized_names: set[str] = set()
    for name, value in launch_args.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("render_config.launch_args keys must be non-empty strings")
        normalized_name = name.strip().lstrip("-").replace("-", "_").lower()
        if not normalized_name or normalized_name in MANAGED_RENDER_LAUNCH_ARGS:
            raise ValueError(f"render_config.launch_args.{name} is managed by Motor")
        if normalized_name in normalized_names:
            raise ValueError(f"render_config.launch_args contains duplicate argument: {name}")
        normalized_names.add(normalized_name)

        if value is None or value is False:
            continue
        args.append(f"--{normalized_name.replace('_', '-')}")
        if value is True:
            continue
        if isinstance(value, dict):
            args.append(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, (dict, list)):
                    args.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
                elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
                    args.append(str(item))
                else:
                    raise ValueError(f"render_config.launch_args.{name} contains an unsupported value")
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
            args.append(str(value))
        else:
            raise ValueError(f"render_config.launch_args.{name} must be null, bool, string, number, object, or array")
    return args


def _normalize_launch_arg_name(name: object, source: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{source} keys must be non-empty strings")
    return name.strip().lstrip("-").replace("-", "_").lower()


def _derive_render_launch_args(
    engine_sections: list[tuple[str, dict[str, Any]]],
    overridden_names: set[str],
    supported: set[str],
) -> dict[str, Any]:
    from .. import constant as C

    derived: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for section_index, (section_name, section) in enumerate(engine_sections):
        engine_config = section.get(C.ENGINE_CONFIG, {})
        if not isinstance(engine_config, dict):
            raise ValueError(f"{section_name}.engine_config must be an object")
        section_args: dict[str, Any] = {}
        for raw_name, value in engine_config.items():
            normalized_name = _normalize_launch_arg_name(raw_name, f"{section_name}.engine_config")
            if normalized_name not in INHERITED_RENDER_ENGINE_ARGS or normalized_name not in supported:
                continue
            if normalized_name in PREFILL_RENDER_ENGINE_ARGS and section_index > 0:
                continue
            if (
                normalized_name in DECODE_RENDER_ENGINE_ARGS
                and len(engine_sections) > 1
                and section_index < len(engine_sections) - 1
            ):
                continue
            if normalized_name in section_args and section_args[normalized_name] != value:
                raise ValueError(f"{section_name}.engine_config contains conflicting values for {normalized_name}")
            section_args[normalized_name] = value

        for name, value in section_args.items():
            if name in derived and derived[name] != value and name not in overridden_names:
                raise ValueError(f"Render launch argument {name} conflicts between {sources[name]} and {section_name}")
            derived[name] = value
            sources[name] = section_name
    return derived


def _normalize_user_launch_args(render_config: dict[str, Any]) -> dict[str, Any]:
    configured_launch_args = render_config.get("launch_args", {})
    if not isinstance(configured_launch_args, dict):
        raise ValueError("render_config.launch_args must be an object")
    normalized: dict[str, Any] = {}
    for raw_name, value in configured_launch_args.items():
        normalized_name = _normalize_launch_arg_name(raw_name, "render_config.launch_args")
        if normalized_name in MANAGED_RENDER_LAUNCH_ARGS:
            raise ValueError(f"render_config.launch_args.{raw_name} is managed by Motor")
        if normalized_name in normalized:
            raise ValueError(f"render_config.launch_args contains duplicate argument: {raw_name}")
        normalized[normalized_name] = value
    return normalized


def _resolve_launch_args(
    render_config: dict[str, Any],
    engine_sections: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Merge Motor defaults, Engine compatibility args, then explicit Render overrides."""
    user_launch_args = _normalize_user_launch_args(render_config)
    backend = _resolve_backend(render_config)
    _serialize_launch_args(user_launch_args)
    supported = RENDER_BACKEND_LAUNCH_ARGS[backend]
    unsupported = set(user_launch_args) - supported
    if unsupported:
        raise ValueError(
            f"render_config.launch_args unsupported for backend='{backend}': {', '.join(sorted(unsupported))}; "
            "see the Render deployment parameter table"
        )
    inherited = _derive_render_launch_args(engine_sections, set(user_launch_args), supported) if engine_sections else {}
    if backend == "rust":
        return {**inherited, **user_launch_args}
    launch_args = {
        "renderer_num_workers": DEFAULT_RENDERER_NUM_WORKERS,
        **inherited,
        **user_launch_args,
    }
    hf_overrides = launch_args.get("hf_overrides", {})
    if isinstance(hf_overrides, dict):
        # Render needs no quantized kernels, but ModelConfig validates quantization before Render clears it.
        launch_args["hf_overrides"] = {"quantization_config": None, **hf_overrides}
    renderer_num_workers = launch_args.get("renderer_num_workers")
    if not isinstance(renderer_num_workers, int) or isinstance(renderer_num_workers, bool) or renderer_num_workers <= 0:
        raise ValueError("render_config.launch_args.renderer_num_workers must be a positive integer")
    return launch_args


def _resolve_backend(render_config: dict[str, Any]) -> str:
    backend = render_config.get("backend", "rust")
    if backend not in ("rust", "python"):
        raise ValueError("render_config.backend must be 'rust' or 'python'")
    if backend == "rust" and render_config.get("enable_token_only_decode"):
        raise ValueError("Rust Render has no Derender; enable_token_only_decode=true requires backend='python'")
    return backend


def _build_render_command(
    direct_python_cli: bool,
    model: str,
    served_model_names: list[str] | tuple[str, ...],
    port: int,
    launch_args: dict[str, Any],
    bind_host: str,
    backend: str,
) -> tuple[list[str], list[str]]:
    render_args = [
        "render",
        model,
        "--served-model-name",
        *served_model_names,
        "--host",
        bind_host,
        "--port",
        str(port),
    ]
    serialized_args = _serialize_launch_args(launch_args)
    if backend == "rust":
        return ["python3", "-c"], [RUST_RENDER_LAUNCHER, *render_args, *serialized_args]
    render_args = [
        "vllm",
        "launch",
        *render_args,
        "--disable-access-log-for-endpoints",
        "/health,/v1/chat/completions/derender,/v1/completions/derender",
        *serialized_args,
    ]
    if direct_python_cli:
        return ["vllm"], render_args[1:]

    startup_script = """\
source /usr/local/Ascend/ascend-toolkit/set_env.sh 2>/dev/null || true
source /usr/local/Ascend/nnal/atb/set_env.sh 2>/dev/null || true
export LD_LIBRARY_PATH="/usr/local/Ascend/driver/lib64/driver:/usr/local/Ascend/driver/lib64/common:${LD_LIBRARY_PATH:-}"
bootstrap_root="${VLLM_CACHE_ROOT}/bootstrap"
mkdir -p "${bootstrap_root}"
printf '%s' "$2" > "${bootstrap_root}/sitecustomize.py"
export PYTHONPATH="${bootstrap_root}:${PYTHONPATH:-}"
exec python3 -c "$1" "${@:3}"
"""
    return ["/bin/bash", "-c"], [
        startup_script,
        "render-entrypoint",
        CPU_RENDER_LAUNCHER,
        CPU_RENDER_SITECUSTOMIZE,
        *render_args[1:],
    ]


def _build_render_container(
    image: str,
    use_cpu_image: bool,
    model: str,
    served_model_names: list[str] | tuple[str, ...],
    port: int,
    launch_args: dict[str, Any],
    bind_host: str,
    backend: str,
) -> dict[str, Any]:
    from .. import constant as C

    command, args = _build_render_command(
        use_cpu_image, model, served_model_names, port, launch_args, bind_host, backend
    )
    env = [{C.NAME: name, C.VALUE: value} for name, value in render_runtime_env(use_cpu_image, backend).items()]

    return {
        C.NAME: RENDER_CONTAINER_NAME,
        C.IMAGE: image,
        "imagePullPolicy": "IfNotPresent",
        "command": command,
        "args": args,
        C.ENV: env,
        C.PORTS: [{C.NAME: "render", "containerPort": port, "protocol": "TCP"}],
        "startupProbe": {
            "httpGet": {C.PATH: "/health", C.PORT: "render"},
            "periodSeconds": 5,
            "timeoutSeconds": 3,
            "failureThreshold": 120,
        },
        "readinessProbe": {
            "httpGet": {C.PATH: "/health", C.PORT: "render"},
            "periodSeconds": 5,
            "timeoutSeconds": 3,
            "failureThreshold": 3,
        },
        "livenessProbe": {
            "httpGet": {C.PATH: "/health", C.PORT: "render"},
            "periodSeconds": 10,
            "timeoutSeconds": 3,
            "failureThreshold": 5,
        },
        C.RESOURCES: {
            C.REQUESTS: {"cpu": "4", "memory": "8Gi"},
            C.LIMITS: {"cpu": "16", "memory": "32Gi"},
        },
        C.SECURITY_CONTEXT: {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "Unconfined"},
        },
    }


def _render_config_section(user_config: dict[str, Any]) -> dict[str, Any]:
    from .. import constant as C

    section = user_config.get(C.MOTOR_COORDINATOR_CONFIG, {}).get(C.RENDER_CONFIG, {})
    return section if isinstance(section, dict) else {}


def is_render_enabled(user_config: dict[str, Any]) -> bool:
    """Resolve Render intent, with an explicit switch overriding the KV-affinity default."""
    from .. import constant as C

    render_config = _render_config_section(user_config)
    if "enable" in render_config:
        return render_config.get("enable") is True

    coordinator_config = user_config.get(C.MOTOR_COORDINATOR_CONFIG, {})
    scheduler_config = coordinator_config.get("scheduler_config", {}) if isinstance(coordinator_config, dict) else {}
    if not isinstance(scheduler_config, dict):
        return False
    prefill_scheduler_type = scheduler_config.get(
        "prefill_scheduler_type",
        scheduler_config.get("scheduler_type"),
    )
    if not isinstance(prefill_scheduler_type, str) or prefill_scheduler_type.lower() != "kv_cache_affinity":
        return False
    engine_sections = _resolve_render_engine_sections(user_config)
    for section_name, section in engine_sections:
        if (
            section_name not in user_config
            or not isinstance(section, dict)
            or section.get(C.ENGINE_TYPE, C.ENGINE_TYPE_VLLM) != C.ENGINE_TYPE_VLLM
        ):
            logger.warning("Render auto-enable skipped: %s must describe a vllm engine", section_name)
            return False
    return True


def _resolve_render_endpoint(render: dict[str, Any]) -> tuple[str, int]:
    """Validate a connection endpoint without assuming a deployment topology."""
    endpoint = render.get("endpoint", {})
    if not isinstance(endpoint, dict):
        raise ValueError("render_config.endpoint must be an object")
    host = endpoint.get("host", "127.0.0.1")
    if not isinstance(host, str) or not host or host != host.strip() or "://" in host:
        raise ValueError("render_config.endpoint.host must be an IP address or hostname")
    port = endpoint.get("port", 8100)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("render_config.endpoint.port must be an integer between 1 and 65535")
    return host, port


def _local_render_host(host: str) -> str:
    """Require a loopback endpoint for a Coordinator sidecar."""
    if host not in LOCAL_RENDER_HOSTS:
        raise ValueError("Render endpoint.host must be localhost, 127.0.0.1, or ::1 for local deployment")
    return "127.0.0.1" if host == "localhost" else host


def render_listen_port(user_config: dict[str, Any]) -> int:
    """Port Render binds. Defaults to 8100 when the endpoint is omitted."""
    _host, port = _resolve_render_endpoint(_render_config_section(user_config))
    return port


def docker_render_container_name(main_container_name: str) -> str:
    """Sibling container name for Docker-only Render (mirrors K8s sidecar)."""
    return f"{main_container_name}-{RENDER_CONTAINER_NAME}"


def resolve_render_image(user_config: dict[str, Any]) -> tuple[str, bool]:
    """Return ``(image, use_cpu_image)`` using the same rules as K8s sidecar."""
    from .. import constant as C

    render_config = _render_config_section(user_config)
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    image_name = render_config.get(C.IMAGE_NAME, "")
    if not isinstance(image_name, str):
        raise ValueError("Render image_name must be a string")
    if image_name and not image_name.strip():
        raise ValueError("Render image_name cannot contain only whitespace")
    use_cpu_image = bool(image_name)
    image = image_name if use_cpu_image else deploy_config[C.IMAGE_NAME]
    if not isinstance(image, str) or not image.strip():
        raise ValueError("Render image is empty; set render_config.image_name or motor_deploy_config.image_name")
    return image, use_cpu_image


def validate_management_render_image(user_config: dict[str, Any]) -> None:
    """Docker management runs Render inside the management image, without a sidecar."""
    from .. import constant as C

    if not is_render_enabled(user_config) or _render_config_section(user_config).get(C.IMAGE_NAME, "") == "":
        return
    image, _ = resolve_render_image(user_config)
    management_image = user_config[C.MOTOR_DEPLOY_CONFIG].get(C.IMAGE_NAME, "")
    if image != management_image:
        raise ValueError(
            f"Docker 管理面同容器部署不支持独立 Render 镜像：render_config.image_name={image!r}，"
            f"motor_deploy_config.image_name={management_image!r}。"
            "请清空 render_config.image_name 或将其设为管理面镜像，并确保该镜像支持所选 Render 后端。"
        )


def resolve_render_launch_spec(user_config: dict[str, Any], *, local: bool = False) -> RenderLaunchSpec:
    """Resolve Render model, parameters, image and listener for this deployment."""
    render = _render_config_section(user_config)
    if not is_render_enabled(user_config):
        raise ValueError("render_config.enable is false; cannot start Render")
    host, port = _resolve_render_endpoint(render)
    if local:
        host = _local_render_host(host)
    bind_host = "::" if ":" in host else "0.0.0.0"
    engine_model, engine_names = resolve_render_model(user_config)
    launch_args = _resolve_launch_args(render, _resolve_render_engine_sections(user_config))
    model = launch_args.pop("model", engine_model)
    if not isinstance(model, str):
        raise ValueError("render_config.launch_args.model must be a string")
    model = model or engine_model
    if not model.strip():
        raise ValueError("render_config.launch_args.model is required when Render is enabled")
    served = launch_args.pop("served_model_name", [])
    if not isinstance(served, (str, list)):
        raise ValueError("render_config.launch_args.served_model_name must be a string or list of strings")
    if served and _normalize_served_model_names(served, "render_config.launch_args.served_model_name") != engine_names:
        raise ValueError("render_config.launch_args.served_model_name must match the engine served_model_name")
    _serialize_launch_args(launch_args)
    image, use_cpu_image = resolve_render_image(user_config)
    return RenderLaunchSpec(
        image=image,
        use_cpu_image=use_cpu_image,
        model=model,
        served_model_names=tuple(engine_names),
        port=port,
        launch_args=launch_args,
        bind_host=bind_host,
        backend=_resolve_backend(render),
    )


def render_runtime_env(use_cpu_image: bool, backend: str = "rust") -> dict[str, str]:
    env = {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "VLLM_LOGGING_LEVEL": "INFO",
        "OMP_NUM_THREADS": "4",
    }
    if backend == "rust":
        return env
    env["VLLM_MLA_DISABLE"] = "1"
    if not use_cpu_image:
        env.update(
            {
                "VLLM_PLUGINS": "",
                "TORCH_DEVICE_BACKEND_AUTOLOAD": "0",
                "VLLM_CACHE_ROOT": RENDER_CACHE_ROOT,
                "TRITON_CACHE_DIR": f"{RENDER_CACHE_ROOT}/triton",
                "LD_LIBRARY_PATH": ("/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver"),
            }
        )
    return env


def resolve_model(launch_args):
    model = launch_args.pop("model", None)
    served = launch_args.pop("served_model_name", None)
    if not isinstance(model, str) or not Path(model).is_dir() or not os.access(model, os.R_OK | os.X_OK):
        raise ValueError("render_config.launch_args.model must be an accessible local directory")
    if isinstance(served, str) and served.strip():
        served = [served]
    if not (isinstance(served, list) and served and all(isinstance(item, str) and item.strip() for item in served)):
        raise ValueError("render_config.launch_args.served_model_name must be a non-empty string or list of strings")
    return model, served


def render_command(render, host: str, directory: Path) -> tuple[list[str], dict[str, str], list[str]]:
    """Resolve the local executable and prepare its private CPU bootstrap before starting services."""
    options = _resolve_launch_args(vars(render), [])
    model, names = resolve_model(options)
    backend = render.backend
    # A local Python child needs the CLI arguments without the container shell wrapper.
    _, args = _build_render_command(
        direct_python_cli=True,
        model=model,
        served_model_names=names,
        port=render.endpoint.port,
        launch_args=options,
        bind_host=host,
        backend=backend,
    )
    env = render_runtime_env(use_cpu_image=False, backend=backend)
    spec = importlib.util.find_spec("vllm")
    if backend == "rust":
        binary = shutil.which("vllm-rs")
        if spec and spec.origin:
            bundled = Path(spec.origin).parent / "vllm-rs"
            if bundled.is_file() and os.access(bundled, os.X_OK):
                binary = str(bundled)
        if not binary:
            raise ValueError("Rust Render requires the vllm-rs executable in the image")
        return [binary, *args[1:]], {**os.environ, **env}, names

    if spec is None:
        raise ValueError("Python Render requires the vllm package in the image")
    bootstrap = directory / "bootstrap"
    bootstrap.mkdir(mode=0o700)
    (bootstrap / "sitecustomize.py").write_text(CPU_RENDER_SITECUSTOMIZE, encoding="utf-8")
    env.update(
        VLLM_CACHE_ROOT=str(directory),
        TRITON_CACHE_DIR=str(directory / "triton"),
        PYTHONPATH=os.pathsep.join(filter(None, (str(bootstrap), os.environ.get("PYTHONPATH")))),
        LD_LIBRARY_PATH=os.pathsep.join(filter(None, (env.get("LD_LIBRARY_PATH"), os.environ.get("LD_LIBRARY_PATH")))),
    )
    return [sys.executable, "-c", CPU_RENDER_LAUNCHER, *args], {**os.environ, **env}, names


def build_render_exec_argv(user_config: dict[str, Any]) -> list[str]:
    """Argv to exec the selected Render backend inside an existing container."""
    spec = resolve_render_launch_spec(user_config)
    command, args = _build_render_command(
        spec.use_cpu_image,
        spec.model,
        spec.served_model_names,
        spec.port,
        spec.launch_args,
        spec.bind_host,
        spec.backend,
    )
    return [*command, *args]


def exec_render_in_place(user_config: dict[str, Any]) -> None:
    """Replace this process with vLLM Render (Docker ``--start --role render``)."""
    if os.environ.get("MOTOR_MANAGEMENT_IN_PROCESS") == "1":
        validate_management_render_image(user_config)
    spec = resolve_render_launch_spec(user_config)
    os.environ.update(render_runtime_env(spec.use_cpu_image, spec.backend))
    command, args = _build_render_command(
        spec.use_cpu_image,
        spec.model,
        spec.served_model_names,
        spec.port,
        spec.launch_args,
        spec.bind_host,
        spec.backend,
    )
    argv = [*command, *args]
    os.execvp(argv[0], argv)


def build_docker_render_run_argv(container_name: str, user_config: dict[str, Any]) -> list[str] | None:
    """Build ``docker run ...`` argv for a host-network Render sibling container.

    Returns ``None`` when Render is disabled. Aligns command/env/image with
    ``configure_render_sidecar`` so Docker-only matches the K8s sidecar path,
    including ``render_config.launch_args`` serialization.
    """
    from .. import constant as C
    from ..bind_mount import bind_mount_is_new

    if not is_render_enabled(user_config):
        return None

    spec = resolve_render_launch_spec(user_config)
    command, args = _build_render_command(
        spec.use_cpu_image,
        spec.model,
        spec.served_model_names,
        spec.port,
        spec.launch_args,
        spec.bind_host,
        spec.backend,
    )

    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    weight_mount_path = str(deploy_config.get(C.WEIGHT_MOUNT_PATH, C.DEFAULT_WEIGHT_MOUNT_PATH) or "").strip()

    argv: list[str] = [
        "docker",
        "run",
        "-d",
        "--name",
        container_name,
        "--net=host",
        "-u",
        "root",
    ]
    for name, value in render_runtime_env(spec.use_cpu_image, spec.backend).items():
        argv.extend(["-e", f"{name}={value}"])
    seen_binds: set[str] = set()

    def add_bind(spec: str) -> None:
        if bind_mount_is_new(spec, seen_binds):
            argv.extend(["-v", spec])
            return
        logger.info("Skipped duplicate Render bind mount %s", spec)

    add_bind("/root/ascend/log:/root/ascend/log")
    add_bind("/root/.cache:/root/.cache")
    add_bind("/mnt:/mnt:ro")
    if weight_mount_path:
        add_bind(f"{weight_mount_path}:{weight_mount_path}:ro")
    if spec.backend == "python" and not spec.use_cpu_image:
        add_bind(f"{ASCEND_DRIVER_PATH}:{ASCEND_DRIVER_PATH}:ro")
    argv.append(spec.image)
    argv.extend(command)
    argv.extend(args)
    return argv


def configure_render_sidecar(pod_spec: dict[str, Any], user_config: dict[str, Any]) -> None:
    """Reconcile the Render sidecar in a Coordinator-bearing PodSpec."""
    from .. import constant as C

    containers = pod_spec.setdefault(C.CONTAINERS, [])
    containers[:] = [container for container in containers if container.get(C.NAME) != RENDER_CONTAINER_NAME]
    pod_spec[C.VOLUMES] = [
        volume for volume in pod_spec.get(C.VOLUMES, []) if volume.get(C.NAME) != ASCEND_DRIVER_VOLUME_NAME
    ]

    if not is_render_enabled(user_config):
        return

    spec = resolve_render_launch_spec(user_config, local=True)
    container = _build_render_container(
        spec.image,
        spec.use_cpu_image,
        spec.model,
        spec.served_model_names,
        spec.port,
        spec.launch_args,
        spec.bind_host,
        spec.backend,
    )
    input_paths = [spec.model, spec.launch_args.get("tokenizer"), spec.launch_args.get("chat_template")]
    for mount in containers[0].get(C.VOLUME_MOUNTS, []):
        if any(isinstance(path, str) and _path_is_mounted(path, [mount[C.MOUNT_PATH]]) for path in input_paths):
            container.setdefault(C.VOLUME_MOUNTS, []).append({**mount, "readOnly": True})
    destinations = [mount[C.MOUNT_PATH] for mount in container.get(C.VOLUME_MOUNTS, [])]
    if not _path_is_mounted("/mnt", destinations):
        _ensure_readonly_host_mount(pod_spec, container, "mnt", "/mnt")
    deploy_config = user_config[C.MOTOR_DEPLOY_CONFIG]
    weight_mount_path = deploy_config.get(C.WEIGHT_MOUNT_PATH, C.DEFAULT_WEIGHT_MOUNT_PATH)
    if weight_mount_path.rstrip("/") != "/mnt" and not _path_is_mounted(weight_mount_path, destinations):
        from lib.generator.engine import set_weight_mount

        set_weight_mount(pod_spec, container, weight_mount_path)
    if spec.backend == "python" and not spec.use_cpu_image:
        _ensure_readonly_host_mount(pod_spec, container, ASCEND_DRIVER_VOLUME_NAME, ASCEND_DRIVER_PATH)
    containers.append(container)
