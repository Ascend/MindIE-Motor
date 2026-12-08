#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

#
# Start an already-installed Coordinator. Render and kv-conductor are started
# only when CoordinatorConfig says they are enabled. This script does not
# install Motor and does not register Prefill/Decode instances.

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

USER_CONFIG_PATH=${USER_CONFIG_PATH:-}
MOTOR_LOG_PATH=${MOTOR_LOG_PATH:-/tmp/motor-coord}
MOTOR_START_LOG=${MOTOR_START_LOG:-$MOTOR_LOG_PATH/coord-only.log}
MOTOR_KVC_LOG=${MOTOR_KVC_LOG:-$MOTOR_LOG_PATH/kv-conductor.log}
MOTOR_COORD_LOG=${MOTOR_COORD_LOG:-$MOTOR_LOG_PATH/coordinator.main.log}
MOTOR_RENDER_LOG=${MOTOR_RENDER_LOG:-$MOTOR_LOG_PATH/render.log}
KV_CONDUCTOR_HOST=${KV_CONDUCTOR_HOST:-}
KV_CONDUCTOR_PORT=${KV_CONDUCTOR_PORT:-13333}
COORDINATOR_HOST=${COORDINATOR_HOST:-127.0.0.1}
COORDINATOR_MGMT_PORT=${COORDINATOR_MGMT_PORT:-1026}
RENDER_PORT=${RENDER_PORT:-8100}

usage() {
  cat <<'EOF'
Usage:
  coordinator-only.sh [options]

Starts Coordinator. Motor must already be installed.
Does not install packages, probe health, or register Prefill/Decode instances.

Options:
  --config FILE            coordinator.json / user_config.json. Exported as USER_CONFIG_PATH.
                           Host, ports, Render, and kv-conductor follow that file:
                           api_config.coordinator_api_host,
                           api_config.coordinator_api_mgmt_port,
                           kv_conductor_config.http_server_port,
                           render_config.enable (including its automatic default),
                           and a local kv_conductor_config.conductor_service.
  -h, --help               Show this help.
EOF
}

die() {
  printf '[coord-only] ERROR: %s\n' "$*" | tee -a "$MOTOR_START_LOG" >&2
  exit 1
}

log() {
  printf '[coord-only] %s\n' "$*" | tee -a "$MOTOR_START_LOG"
}

while (($#)); do
  case "$1" in
    --config) USER_CONFIG_PATH=${2:?missing value for --config}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; printf '[coord-only] ERROR: unknown argument: %s\n' "$1" >&2; exit 1 ;;
  esac
done

if [[ -L "$MOTOR_LOG_PATH" ]]; then
  printf '[coord-only] ERROR: log directory is a symlink: %s\n' "$MOTOR_LOG_PATH" >&2
  exit 1
fi
if [[ -e "$MOTOR_LOG_PATH" && ! -O "$MOTOR_LOG_PATH" ]]; then
  printf '[coord-only] ERROR: log directory is not owned by the current user: %s\n' "$MOTOR_LOG_PATH" >&2
  exit 1
fi
install -d -m 700 "$MOTOR_LOG_PATH"
if [[ -L "$MOTOR_LOG_PATH" || ! -O "$MOTOR_LOG_PATH" ]]; then
  printf '[coord-only] ERROR: log directory is not owned by the current user: %s\n' "$MOTOR_LOG_PATH" >&2
  exit 1
fi
for _log_file in "$MOTOR_START_LOG" "$MOTOR_KVC_LOG" "$MOTOR_COORD_LOG" "$MOTOR_RENDER_LOG"; do
  if [[ -L "$_log_file" ]]; then
    printf '[coord-only] ERROR: log path is a symlink: %s\n' "$_log_file" >&2
    exit 1
  fi
done
unset _log_file
touch "$MOTOR_START_LOG" "$MOTOR_KVC_LOG" "$MOTOR_COORD_LOG" "$MOTOR_RENDER_LOG"

if [[ -n "$USER_CONFIG_PATH" && ! -f "$USER_CONFIG_PATH" ]]; then
  die "config not found: $USER_CONFIG_PATH"
fi

export ROLE=coordinator MOTOR_LOG_PATH
if [[ -n "$USER_CONFIG_PATH" ]]; then
  export USER_CONFIG_PATH
fi

if [[ -f /usr/local/Ascend/ascend-toolkit/set_env.sh ]]; then
  # shellcheck disable=SC1091
  source /usr/local/Ascend/ascend-toolkit/set_env.sh || true
elif [[ -f /usr/local/Ascend/set_env.sh ]]; then
  # shellcheck disable=SC1091
  source /usr/local/Ascend/set_env.sh || true
fi

find_infer_listener() {
  local name=motor_infer_listener.py path="$SCRIPT_DIR/lib/motor_infer_listener.py"
  if [[ ! -r "$path" ]]; then
    local scripts_dir
    scripts_dir=$(python3 -c 'import sysconfig; print(sysconfig.get_path("scripts"))') || return 1
    path="$scripts_dir/$name"
  fi
  if [[ -f "$path" && -r "$path" ]]; then
    printf '%s\n' "$path"
  else
    command -v "$name"
  fi
}

python3 -c 'import motor' >/dev/null 2>&1 || die "motor is not installed; install it before running this script"
INFER_LISTENER=$(find_infer_listener) \
  || die "Cannot find motor_infer_listener.py. Copy lib/motor_infer_listener.py beside this script or install the matching Motor wheel."

CONFIG_VALUES=$(python3 - "${USER_CONFIG_PATH:-}" <<'PY'
import errno
import socket
import sys

_stdout = sys.stdout
sys.stdout = sys.stderr

from motor.common.utils.net import detect_family
from motor.config.coordinator import CoordinatorConfig

path = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None
config = CoordinatorConfig.from_json(path)
render = config.render_config
render_on = render.enable is True
kv = config.scheduler_config.kv_conductor_config
service = (getattr(kv, "conductor_service", "") or "").strip()
kv_port = getattr(kv, "http_server_port", "")
if not service:
    legacy = getattr(config, "prefill_kv_event_config", None)
    service = (getattr(legacy, "conductor_service", "") or "").strip()
    if service:
        kv_port = getattr(legacy, "http_server_port", kv_port)
def service_host(value):
    text = (value or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    if text.startswith("[") and "]" in text:
        return text[1:text.index("]")]
    if text.count(":") == 1:
        host, maybe_port = text.split(":", 1)
        if maybe_port.isdigit():
            return host
    return text


def text_or_empty(value):
    return "" if value is None else str(value)


kv_host = service_host(service)
local = kv_host.lower() in {"127.0.0.1", "localhost", "::1"}
endpoint = getattr(render, "endpoint", None)
render_port = getattr(endpoint, "port", None) if endpoint is not None else None
render_host = str(getattr(endpoint, "host", "") or "").strip() if endpoint is not None else ""
api = config.api_config
infer_port = api.coordinator_api_infer_port
allocator = config.port_allocator_config
hosts = {api.coordinator_api_host}
if allocator.enable:
    hosts.add(allocator.bind_host or "0.0.0.0")

def can_bind(port):
    for host in hosts:
        addr = (host or "127.0.0.1").strip("[]")
        with socket.socket(detect_family(addr), socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((addr, port))
                probe.listen(1)
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    return False
                raise
    return True

reserved = {api.coordinator_api_mgmt_port, api.coordinator_obs_port}
if service and local:
    reserved.add(kv_port)
if render_on:
    reserved.add(render_port)
workers = config.inference_workers_config
if workers.worker_metaserver_base_port:
    base = workers.worker_metaserver_base_port
    reserved.update(range(base, base + workers.num_workers))
candidate = infer_port
if infer_port in reserved or not can_bind(infer_port):
    candidates = range(infer_port + 1, min(65536, infer_port + allocator.scan_range))
    candidate = next((port for port in candidates if port not in reserved and can_bind(port)), None)
    if candidate is None:
        sys.exit(f"在配置的扫描范围内，端口 {infer_port} 之后没有空闲推理端口")

record = "\x1f".join([
    text_or_empty(config.api_config.coordinator_api_mgmt_port),
    text_or_empty(kv_port),
    "true" if render_on else "false",
    text_or_empty(render_port),
    "true" if service and local else "false",
    service,
    str(config.api_config.coordinator_api_host or "").strip(),
    render_host,
    kv_host,
    str(infer_port),
    str(candidate),
    text_or_empty(config.config_path),
])
sys.stdout = _stdout
print(record, file=_stdout)
PY
) || die "failed to load CoordinatorConfig from ${USER_CONFIG_PATH:-defaults}"
IFS=$'\x1f' read -r CONFIG_MGMT_PORT CONFIG_KV_PORT CONFIG_RENDER_ENABLE CONFIG_RENDER_PORT START_KV CONDUCTOR_SERVICE CONFIG_API_HOST CONFIG_RENDER_HOST CONFIG_KV_BIND CONFIG_INFER_PORT CANDIDATE_INFER_PORT CONFIG_SOURCE <<<"$CONFIG_VALUES"
RENDER_BIND_HOST=127.0.0.1
if [[ -n "$CONFIG_RENDER_HOST" ]]; then
  RENDER_BIND_HOST=${CONFIG_RENDER_HOST#[}
  RENDER_BIND_HOST=${RENDER_BIND_HOST%]}
  if [[ "${RENDER_BIND_HOST,,}" == "localhost" ]]; then
    RENDER_BIND_HOST=127.0.0.1
  fi
fi
if [[ -n "$CONFIG_API_HOST" ]]; then
  COORDINATOR_HOST=$CONFIG_API_HOST
else
  COORDINATOR_HOST=127.0.0.1
fi
if [[ -n "$CONFIG_MGMT_PORT" ]]; then
  COORDINATOR_MGMT_PORT=$CONFIG_MGMT_PORT
else
  COORDINATOR_MGMT_PORT=1026
fi
if [[ -n "$CONFIG_KV_PORT" ]]; then
  KV_CONDUCTOR_PORT=$CONFIG_KV_PORT
fi
if [[ "$KV_CONDUCTOR_PORT" == *":"* ]]; then
  KV_CONDUCTOR_PORT="${KV_CONDUCTOR_PORT##*:}"
fi
if [[ "$START_KV" == "true" && "$KV_CONDUCTOR_PORT" == "0" ]]; then
  START_KV=false
fi
if [[ "$START_KV" == "true" ]]; then
  if [[ ! "$KV_CONDUCTOR_PORT" =~ ^[0-9]+$ ]] || (( 10#$KV_CONDUCTOR_PORT < 1 || 10#$KV_CONDUCTOR_PORT > 65535 )); then
    die "kv-conductor port is not a TCP port: $KV_CONDUCTOR_PORT"
  fi
fi
if [[ "$CONFIG_RENDER_ENABLE" == "true" ]]; then
  case "${RENDER_BIND_HOST,,}" in
    127.0.0.1 | ::1) ;;
    *) die "render_config.endpoint.host must be localhost, 127.0.0.1, or ::1: ${CONFIG_RENDER_HOST:-<empty>}" ;;
  esac
  if [[ -n "$CONFIG_RENDER_PORT" ]]; then
    RENDER_PORT=$CONFIG_RENDER_PORT
  else
    RENDER_PORT=8100
  fi
  if [[ ! "$RENDER_PORT" =~ ^[0-9]+$ ]] || (( 10#$RENDER_PORT < 1 || 10#$RENDER_PORT > 65535 )); then
    die "render_config.endpoint.port is not a TCP port: ${RENDER_PORT:-<empty>}"
  fi
fi

coordinator_probe_host() {
  local host=${1#[}
  host=${host%]}
  case "$host" in
    0.0.0.0) host=127.0.0.1 ;;
    ::) host=::1 ;;
  esac
  printf '%s' "$host"
}

listening() {
  python3 - "$1" "$2" <<'PY'
import socket
import sys

try:
    sock = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=0.5)
except (OSError, ValueError):
    raise SystemExit(1)
else:
    sock.close()
PY
}

write_render_launcher() {
  local launcher=$1
  cat >"$launcher" <<'PY'
#!/usr/bin/env python3
"""Start vLLM Render in this process, using the same argv as the Motor deployer."""
import importlib.util
import json
import os
import sys

from motor.config.config_utils import resolve_render_enabled

CPU_SITECUSTOMIZE = """\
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
LAUNCHER = "from vllm.entrypoints.cli.main import main; main()"
MANAGED = {
    "disable_access_log_for_endpoints",
    "host",
    "model_tag",
    "port",
}
COMMON_ARGS = {
    "model", "served_model_name",
    "chat_template", "chat_template_content_format", "default_chat_template_kwargs",
    "tokenizer", "tokenizer_mode", "tokenizer_revision", "revision", "hf_config_path",
    "max_model_len", "max_logprobs", "tool_call_parser", "reasoning_parser",
    "language_model_only", "dtype", "limit_mm_per_prompt", "mm_processor_kwargs",
    "trust_request_chat_template", "exclude_tools_when_tool_choice_none", "lora_modules",
    "skip_tokenizer_init",
}
BACKEND_ARGS = {
    "rust": COMMON_ARGS | {"reasoning_effort_map", "tool_strict_level"},
    "python": COMMON_ARGS | {
        "hf_overrides",
        "renderer_num_workers", "enable_auto_tool_choice", "trust_remote_code",
        "allowed_media_domains", "allowed_local_media_path", "mm_processor_cache_gb",
        "disable_mm_preprocessor_cache",
    },
}


def fail(msg):
    print("[render-launcher] ERROR: " + msg, file=sys.stderr)
    raise SystemExit(2)


def coordinator_section(config):
    if not isinstance(config, dict):
        return {}
    wrapped = config.get("motor_coordinator_config")
    if isinstance(wrapped, dict):
        return wrapped
    return config


def resolve_model(launch_args):
    model = launch_args.pop("model", None)
    served = launch_args.pop("served_model_name", None)
    if not isinstance(model, str) or not os.path.isdir(model):
        fail("render_config.launch_args.model must be an accessible local directory")
    if isinstance(served, str) and served.strip():
        served = [served]
    if not (isinstance(served, list) and served and all(isinstance(item, str) and item.strip() for item in served)):
        fail("render_config.launch_args.served_model_name must be a non-empty string or list of strings")
    return model, served


def serialize(launch_args):
    args = []
    seen = set()
    for name, value in launch_args.items():
        normalized = str(name).strip().lstrip("-").replace("-", "_").lower()
        if not normalized or normalized in MANAGED:
            fail(f"launch_args.{name} is managed by Motor")
        if normalized in seen:
            fail(f"launch_args contains duplicate argument: {name}")
        seen.add(normalized)
        if value is None or value is False:
            continue
        args.append("--" + normalized.replace("_", "-"))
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
                    fail(f"launch_args.{name} contains an unsupported value")
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
            args.append(str(value))
        else:
            fail(f"launch_args.{name} has an unsupported value")
    return args


def main():
    if len(sys.argv) != 2:
        fail("usage: render-launcher.py USER_CONFIG")
    with open(sys.argv[1], encoding="utf-8") as stream:
        config = json.load(stream)
    if not isinstance(config, dict):
        fail("config must be a JSON object")
    render = coordinator_section(config).get("render_config") or {}
    if not isinstance(render, dict):
        render = {}
    if not resolve_render_enabled(config):
        fail("render_config.enable is not true and automatic enablement does not apply")
    endpoint = render.get("endpoint") or {}
    if not isinstance(endpoint, dict):
        fail("render_config.endpoint must be an object")
    port = endpoint.get("port", 8100)
    if port is None or port == "":
        port = 8100
    if isinstance(port, bool) or not isinstance(port, int) or port < 1 or port > 65535:
        fail("render_config.endpoint.port is not a TCP port: " + str(port))
    host = endpoint.get("host", "127.0.0.1")
    if host is None:
        host = "127.0.0.1"
    if not isinstance(host, str):
        fail("render_config.endpoint.host must be localhost, 127.0.0.1, or ::1")
    bind_host = host.strip().strip("[]")
    if not bind_host or bind_host.lower() == "localhost":
        bind_host = "127.0.0.1"
    if bind_host.lower() not in {"127.0.0.1", "::1"}:
        fail("render_config.endpoint.host must be localhost, 127.0.0.1, or ::1")
    probed_host = os.environ.get("MOTOR_RENDER_BIND_HOST", "").strip()
    probed_port = os.environ.get("MOTOR_RENDER_BIND_PORT", "").strip()
    if probed_host and probed_host != bind_host:
        fail(f"probed render host {probed_host} does not match endpoint.host {bind_host}")
    if probed_port:
        if not probed_port.isdigit() or int(probed_port) != port:
            fail(f"probed render port {probed_port} does not match endpoint.port {port}")
        port = int(probed_port)
    if probed_host:
        bind_host = probed_host
    configured = render.get("launch_args", {})
    if not isinstance(configured, dict):
        fail("render_config.launch_args must be an object")
    backend = render.get("backend", "rust")
    if backend not in ("rust", "python"):
        fail("render_config.backend must be 'rust' or 'python'")
    serialize(configured)
    configured = {str(name).strip().lstrip("-").replace("-", "_").lower(): value for name, value in configured.items()}
    unsupported = set(configured) - BACKEND_ARGS[backend]
    if unsupported:
        fail(f"render_config.launch_args unsupported for backend='{backend}': " + ", ".join(sorted(unsupported)))
    model, served = resolve_model(configured)
    if backend == "rust":
        if render.get("enable_token_only_decode"):
            fail("Rust Render has no Derender; enable_token_only_decode=true requires backend='python'")
        spec = importlib.util.find_spec("vllm")
        binary = "vllm-rs"
        if spec and spec.origin:
            candidate = os.path.join(os.path.dirname(spec.origin), "vllm-rs")
            if os.path.isfile(candidate):
                binary = candidate
        argv = [
            binary, "render", model, "--served-model-name", *served,
            "--host", bind_host, "--port", str(port), *serialize(configured),
        ]
        os.environ.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "OMP_NUM_THREADS": "4"})
        os.execvp(argv[0], argv)
        return
    launch_args = {
        "renderer_num_workers": 4,
        **{str(name).strip().lstrip("-").replace("-", "_").lower(): value for name, value in configured.items()},
    }
    workers = launch_args.get("renderer_num_workers")
    if not isinstance(workers, int) or isinstance(workers, bool) or workers <= 0:
        fail("render_config.launch_args.renderer_num_workers must be a positive integer")
    hf_overrides = launch_args.get("hf_overrides", {})
    if isinstance(hf_overrides, dict):
        launch_args["hf_overrides"] = {"quantization_config": None, **hf_overrides}
    argv = [
        "launch",
        "render",
        model,
        "--served-model-name",
        *served,
        "--host",
        bind_host,
        "--port",
        str(port),
        "--disable-access-log-for-endpoints",
        "/health,/v1/chat/completions/derender,/v1/completions/derender",
        *serialize(launch_args),
    ]
    os.environ.update(
        {
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "VLLM_LOGGING_LEVEL": "INFO",
            "VLLM_MLA_DISABLE": "1",
            "OMP_NUM_THREADS": "4",
            "VLLM_PLUGINS": "",
            "TORCH_DEVICE_BACKEND_AUTOLOAD": "0",
        }
    )
    cache_root = os.environ.get("VLLM_CACHE_ROOT") or f"/tmp/vllm-render-cache-{os.getuid()}"
    os.environ["VLLM_CACHE_ROOT"] = cache_root
    os.environ["TRITON_CACHE_DIR"] = os.path.join(cache_root, "triton")
    try:
        os.makedirs(cache_root, mode=0o700, exist_ok=True)
        if os.path.islink(cache_root) or os.lstat(cache_root).st_uid != os.getuid():
            fail("render cache is not owned by the current user: " + cache_root)
        os.chmod(cache_root, 0o700)
        bootstrap = os.path.join(cache_root, "bootstrap")
        if os.path.islink(bootstrap):
            fail("render bootstrap path is a symlink: " + bootstrap)
        os.makedirs(bootstrap, mode=0o700, exist_ok=True)
        if os.path.islink(bootstrap) or os.lstat(bootstrap).st_uid != os.getuid():
            fail("render bootstrap path is a symlink: " + bootstrap)
        os.chmod(bootstrap, 0o700)
        site_path = os.path.join(bootstrap, "sitecustomize.py")
        if os.path.islink(site_path):
            fail("sitecustomize path is a symlink: " + site_path)
        site_fd = os.open(site_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(site_fd, "w", encoding="utf-8") as out:
            out.write(CPU_SITECUSTOMIZE)
    except OSError as exc:
        fail("cannot prepare render cache: " + str(exc))
    existing = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = bootstrap + (":" + existing if existing else "")
    driver = "/usr/local/Ascend/driver/lib64"
    if os.path.isdir(driver):
        parts = [f"{driver}/driver", f"{driver}/common", os.environ.get("LD_LIBRARY_PATH", "")]
        os.environ["LD_LIBRARY_PATH"] = ":".join(part for part in parts if part)
    os.execvp("python3", ["python3", "-c", LAUNCHER, *argv])


if __name__ == "__main__":
    main()
PY
  chmod +x "$launcher"
}

confirm_supervisor() {
  local name=$1 pid=$2 logfile=$3
  local i rc=0
  for ((i = 0; i < 10; i++)); do
    if ! kill -0 "$pid" 2>/dev/null; then
      wait "$pid" 2>/dev/null || rc=$?
      log "$name stopped with status $rc; log=$logfile"
      exit "$rc"
    fi
    sleep 0.3
  done
  log "$name supervisor pid=$pid"
}

STARTED_PIDS=()
runtime_config=

record_started() {
  STARTED_PIDS+=("$1")
}

stop_started() {
  local rc=$? pid
  if [[ "$rc" -eq 0 ]]; then
    return 0
  fi
  if [[ -n "$runtime_config" ]]; then
    rm -f -- "$runtime_config"
  fi
  for pid in ${STARTED_PIDS[@]+"${STARTED_PIDS[@]}"}; do
    pkill -P "$pid" 2>/dev/null || true
    kill "$pid" 2>/dev/null || true
  done
}
trap stop_started EXIT

start_render() {
  [[ -n "$USER_CONFIG_PATH" ]] || die "Render is enabled in CoordinatorConfig but --config was not given"
  [[ "$CONFIG_RENDER_ENABLE" == "true" ]] || die "render config is not enabled"
  if listening "$RENDER_BIND_HOST" "$RENDER_PORT"; then
    log "Render already listens on ${RENDER_BIND_HOST}:$RENDER_PORT"
    return
  fi
  if [[ -z "${VLLM_CACHE_ROOT:-}" ]]; then
    VLLM_CACHE_ROOT=/tmp/vllm-render-cache-$(id -u)
  fi
  export VLLM_CACHE_ROOT
  if [[ -L "$VLLM_CACHE_ROOT" ]]; then
    die "render cache path is a symlink: $VLLM_CACHE_ROOT"
  fi
  if [[ -e "$VLLM_CACHE_ROOT" && ! -O "$VLLM_CACHE_ROOT" ]]; then
    die "render cache is not owned by the current user: $VLLM_CACHE_ROOT"
  fi
  if [[ -e "$VLLM_CACHE_ROOT" && ! -w "$VLLM_CACHE_ROOT" ]]; then
    die "render cache is not writable: $VLLM_CACHE_ROOT"
  fi
  install -d -m 700 "$VLLM_CACHE_ROOT" || die "cannot create $VLLM_CACHE_ROOT"
  if [[ -L "$VLLM_CACHE_ROOT" || ! -O "$VLLM_CACHE_ROOT" ]]; then
    die "render cache is not owned by the current user: $VLLM_CACHE_ROOT"
  fi
  local launcher="$VLLM_CACHE_ROOT/render-launcher.py"
  if [[ -L "$launcher" ]]; then
    die "render launcher path is a symlink: $launcher"
  fi
  write_render_launcher "$launcher"
  export MOTOR_RENDER_BIND_HOST="$RENDER_BIND_HOST" MOTOR_RENDER_BIND_PORT="$RENDER_PORT"
  log "starting Render; log=$MOTOR_RENDER_LOG"
  nohup bash -c 'while true; do python3 "$0" "$1"; rc=$?; if [[ "$rc" -eq 2 ]]; then echo "[supervise] render failed with a configuration error (rc=2); giving up" >&2; exit 2; fi; echo "[supervise] render exited rc=$rc; restarting in 3s"; sleep 3; done' \
    "$launcher" "$USER_CONFIG_PATH" >>"$MOTOR_RENDER_LOG" 2>&1 &
  record_started "$!"
  confirm_supervisor Render "$!" "$MOTOR_RENDER_LOG"
}

start_kv_conductor() {
  if [[ -z "${KV_CONDUCTOR_SERVICE:-}" && -n "$CONDUCTOR_SERVICE" ]]; then
    export KV_CONDUCTOR_SERVICE=$CONDUCTOR_SERVICE
  fi
  local kv_probe_host
  kv_probe_host=$(coordinator_probe_host "$KV_CONDUCTOR_HOST")
  if listening "$kv_probe_host" "$KV_CONDUCTOR_PORT"; then
    log "kv-conductor already listens on ${kv_probe_host}:${KV_CONDUCTOR_PORT}"
    return
  fi
  log "starting kv-conductor; log=$MOTOR_KVC_LOG"
  nohup env KV_HOST="$KV_CONDUCTOR_HOST" KV_PORT="$KV_CONDUCTOR_PORT" \
    bash -c 'while true; do python3 -m motor.kv_conductor --host "$KV_HOST" --port "$KV_PORT"; rc=$?; if [[ "$rc" -eq 2 ]]; then echo "[supervise] kv-conductor failed with a configuration error (rc=2); giving up" >&2; exit 2; fi; echo "[supervise] kv-conductor exited rc=$rc; restarting in 3s"; sleep 3; done' \
    >>"$MOTOR_KVC_LOG" 2>&1 &
  record_started "$!"
  confirm_supervisor kv-conductor "$!" "$MOTOR_KVC_LOG"
}

if [[ "$START_KV" == "true" ]]; then
  if [[ -z "$KV_CONDUCTOR_HOST" || "$KV_CONDUCTOR_HOST" == "0.0.0.0" || "$KV_CONDUCTOR_HOST" == "::" ]]; then
    KV_CONDUCTOR_HOST=$CONFIG_KV_BIND
  fi
  KV_CONDUCTOR_HOST=${KV_CONDUCTOR_HOST#[}
  KV_CONDUCTOR_HOST=${KV_CONDUCTOR_HOST%]}
  if [[ "${KV_CONDUCTOR_HOST,,}" == "localhost" ]]; then
    KV_CONDUCTOR_HOST=127.0.0.1
  fi
  case "${KV_CONDUCTOR_HOST,,}" in
    127.0.0.1 | ::1) ;;
    *) die "kv-conductor bind host must be loopback: ${KV_CONDUCTOR_HOST:-<empty>}" ;;
  esac
  python3 - <<'PY' || die "kv-conductor binary is missing; build motor/kv_conductor first"
from motor.kv_conductor import get_binary_path

if get_binary_path() is None:
    raise SystemExit(1)
PY
fi

probe_host=$(coordinator_probe_host "$COORDINATOR_HOST")
if [[ "$CANDIDATE_INFER_PORT" != "$CONFIG_INFER_PORT" ]]; then
  printf 'Coordinator 推理端口 %s 已被占用，是否使用新端口 %s？输入 y 确认，其他输入将取消部署 [y/n]：' \
    "$CONFIG_INFER_PORT" "$CANDIDATE_INFER_PORT" >&2
  if [[ ! -t 0 ]] || ! IFS= read -r answer || [[ "$answer" != [yY] ]]; then
    die "未确认新的 Coordinator 推理端口，已取消部署。"
  fi
  CONFIG_INFER_PORT=$CANDIDATE_INFER_PORT
  runtime_config=$(mktemp "$MOTOR_LOG_PATH/coordinator-config.XXXXXXXX.json")
  python3 - "$CONFIG_SOURCE" "$runtime_config" "$CONFIG_INFER_PORT" <<'PY'
import json
from pathlib import Path
import sys

source, destination, port = sys.argv[1:]
raw = {}
if source and Path(source).is_file():
    raw = json.loads(Path(source).read_text(encoding="utf-8").strip() or "{}")
section = raw.get("motor_coordinator_config", raw)
section.setdefault("api_config", {})["coordinator_api_infer_port"] = int(port)
Path(destination).write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
PY
  export USER_CONFIG_PATH="$runtime_config"
  log "本次部署使用推理端口 $CONFIG_INFER_PORT。运行时配置：$runtime_config"
fi
if listening "$probe_host" "$COORDINATOR_MGMT_PORT"; then
  die "Management port $COORDINATOR_MGMT_PORT is already in use. Cannot start the Coordinator."
fi
if [[ "$CONFIG_RENDER_ENABLE" == "true" ]]; then
  start_render
else
  log "render_config is disabled; not starting Render"
fi

if [[ "$START_KV" == "true" ]]; then
  start_kv_conductor
elif [[ "$KV_CONDUCTOR_PORT" == "0" ]]; then
  log "http_server_port is 0; kv conductor is disabled"
elif [[ -n "$CONDUCTOR_SERVICE" ]]; then
  log "conductor_service=$CONDUCTOR_SERVICE is not local; not starting kv-conductor here"
else
  log "conductor_service is empty; kv conductor is disabled"
fi

log "starting Coordinator; log=$MOTOR_COORD_LOG"
nohup python3 -m motor.coordinator.main >>"$MOTOR_COORD_LOG" 2>&1 &
coordinator_pid=$!
record_started "$coordinator_pid"

node_ip=$(python3 "$INFER_LISTENER" "$coordinator_pid" "$CONFIG_INFER_PORT") \
  || die "Could not verify that this Coordinator is listening on inference port $CONFIG_INFER_PORT. Check $MOTOR_COORD_LOG"

log "processes started; health is left to Coordinator"
log "from CoordinatorConfig: render=$CONFIG_RENDER_ENABLE kv-conductor=$START_KV conductor_service=${CONDUCTOR_SERVICE:-<empty>}"
log "logs: $MOTOR_START_LOG $MOTOR_COORD_LOG $MOTOR_KVC_LOG $MOTOR_RENDER_LOG"
printf 'Coordinator 推理端口：%s（节点 IP：%s）\n' "$CONFIG_INFER_PORT" "$node_ip" | tee -a "$MOTOR_START_LOG"
