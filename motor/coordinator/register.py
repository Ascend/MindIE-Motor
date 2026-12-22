# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Standalone instance registry for Motor Coordinator.

    python3 -m motor.coordinator.register --prefill 10.10.0.11:8000 --decode 10.10.0.12:8000
    python3 -m motor.coordinator.register add --prefill 10.10.0.13:8000
    python3 -m motor.coordinator.register del --prefill 10.10.0.13:8000
    python3 -m motor.coordinator.register del --id 1234
    python3 -m motor.coordinator.register list

Default action is ``set`` (replace the whole instance list). ``add`` / ``del``
are incremental. ``list`` queries currently registered instances.
Instance ids are derived from role + the complete endpoint group so the same
group can be added and deleted without remembering numeric ids.

SGLang engines are registered with ``--engine-type sglang`` plus one
``--bootstrap-port`` per ``--prefill`` group (the engine's
``disaggregation-bootstrap-port``).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import zlib
from ipaddress import ip_address
from pathlib import Path

from motor.common.resources.dispatch import DispatchPlan
from motor.common.utils.net import format_address, split_address

DEFAULT_BASE_URL = "http://127.0.0.1"
DEFAULT_MGMT_PORT = 1026
MGMT_API_KEY_HEADER = "X-Motor-Management-Key"
HEALTH_TIMEOUT_SEC = 5
STANDALONE_ID_NAMESPACE = 0x40000000
STANDALONE_ID_MASK = 0x3FFFFFFF
ACTIONS = ("set", "add", "del", "list")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Register native vLLM/SGLang P/D instances to a standalone Motor Coordinator.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="set",
        choices=ACTIONS,
        help="set=replace all (default), add=append, del=remove, list=query.",
    )
    parser.add_argument(
        "--prefill",
        action="append",
        default=[],
        metavar="IP:PORT[,IP:PORT...]",
        help="One prefill instance per flag; comma-join multiple endpoints of the same instance. Repeatable.",
    )
    parser.add_argument(
        "--decode",
        action="append",
        default=[],
        metavar="IP:PORT[,IP:PORT...]",
        help="One decode instance per flag; same grouping rule as --prefill.",
    )
    parser.add_argument(
        "--kv-events-port",
        action="append",
        type=int,
        default=[],
        metavar="PORT",
        help=(
            "KV-events base port for one instance group. Repeat once per --prefill group (prefill-only), "
            "or once per (--prefill + --decode) group (all --prefill groups first, then --decode groups; "
            "when both --prefill and --decode are passed, configuring --decode requires providing ports "
            "for all --prefill groups first); group DPs use PORT + endpoint id."
        ),
    )
    parser.add_argument(
        "--kv-replay-port",
        action="append",
        type=int,
        default=[],
        metavar="PORT",
        help=(
            "KV-replay base port for one instance group. Repeat once per --prefill group (prefill-only), "
            "or once per (--prefill + --decode) group (all --prefill groups first, then --decode groups; "
            "when both --prefill and --decode are passed, configuring --decode requires providing ports "
            "for all --prefill groups first); group DPs use PORT + endpoint id."
        ),
    )
    parser.add_argument(
        "--bootstrap-port",
        action="append",
        type=int,
        default=[],
        metavar="PORT",
        help=(
            "SGLang PD bootstrap rendezvous port for one prefill instance group (sglang only). "
            "Repeat once per --prefill group, in --prefill order; shared by every DP of the group. "
            "Required by set/add with sglang prefill; del by endpoints must repeat the registered port."
        ),
    )
    parser.add_argument(
        "--id",
        action="append",
        type=int,
        default=[],
        dest="ids",
        metavar="ID",
        help="Instance id to delete (del only; repeatable).",
    )
    parser.add_argument(
        "--coordinator",
        default=DEFAULT_BASE_URL,
        help=f"Coordinator base URL without port (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--mgmt-port",
        type=int,
        default=DEFAULT_MGMT_PORT,
        help=f"Coordinator management port (default: {DEFAULT_MGMT_PORT}).",
    )
    parser.add_argument(
        "--mgmt-api-key-file",
        default="",
        help="File containing the management API key; required when management authentication is enabled.",
    )
    parser.add_argument(
        "--model-name",
        default=None,
        help="Registered model name. Default: queried from the first reachable "
        "engine's /v1/models (requires exactly one served model).",
    )
    parser.add_argument(
        "--engine-type",
        default="vllm",
        help="Engine family registered on instances: vllm (default) or sglang. "
        "sglang additionally requires --bootstrap-port for every --prefill group.",
    )
    parser.add_argument(
        "--timeout", type=int, default=60, help="Seconds to wait for Coordinator liveness (default: 60)."
    )
    parser.add_argument(
        "--no-health-check", action="store_true", help="Skip probing each endpoint's /v1/models before add/set."
    )
    parser.add_argument(
        "--dispatch-capability",
        choices=(DispatchPlan.CONCURRENT_ENGINE_SYNC.value, DispatchPlan.PREFILL_HANDOFF_DECODE.value),
        help="Declare the dispatch mode of every vLLM instance in this set/add operation.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print the instances JSON without POSTing.")
    args = parser.parse_args(argv)
    if args.dispatch_capability and args.action not in ("set", "add"):
        parser.error("--dispatch-capability requires set or add")
    has_groups = bool(args.prefill or args.decode)
    if args.action == "list":
        if has_groups or args.ids or args.kv_events_port or args.kv_replay_port or args.bootstrap_port:
            parser.error(
                "list does not take --prefill / --decode / --id / --kv-events-port / --kv-replay-port / --bootstrap-port"
            )
        return args
    if args.action == "del":
        if args.kv_events_port or args.kv_replay_port:
            parser.error("--kv-events-port and --kv-replay-port are only valid with set/add")
        if not has_groups and not args.ids:
            parser.error("del requires --prefill/--decode and/or --id")
    elif not has_groups:
        parser.error("at least one --prefill or --decode endpoint is required")
    elif args.ids:
        parser.error("--id is only valid with del")
    total_groups = len(args.prefill) + len(args.decode)
    expected_desc = (
        f"{len(args.prefill)} (--prefill only) or {total_groups} (--prefill + --decode)"
        if args.prefill and args.decode
        else str(total_groups)
    )
    if args.kv_events_port and len(args.kv_events_port) not in (len(args.prefill), total_groups):
        parser.error(
            f"repeat --kv-events-port once per --prefill group or once per (--prefill + --decode) group "
            f"(got {len(args.kv_events_port)}, expected {expected_desc})"
        )
    if any(port < 1 or port > 65535 for port in args.kv_events_port):
        parser.error("--kv-events-port must be in range 1-65535")
    if args.kv_replay_port and len(args.kv_replay_port) not in (len(args.prefill), total_groups):
        parser.error(
            f"repeat --kv-replay-port once per --prefill group or once per (--prefill + --decode) group "
            f"(got {len(args.kv_replay_port)}, expected {expected_desc})"
        )
    if any(port < 1 or port > 65535 for port in args.kv_replay_port):
        parser.error("--kv-replay-port must be in range 1-65535")
    if args.bootstrap_port and len(args.bootstrap_port) != len(args.prefill):
        parser.error("repeat --bootstrap-port exactly once per --prefill instance group")
    if any(port < 1 or port > 65535 for port in args.bootstrap_port):
        parser.error("--bootstrap-port must be in range 1-65535")
    engine_type = (args.engine_type or "").strip().lower()
    if engine_type not in ("vllm", "sglang"):
        parser.error(f"--engine-type must be one of: vllm, sglang; got {args.engine_type!r}")
    if args.dispatch_capability and engine_type != "vllm":
        parser.error("--dispatch-capability requires --engine-type vllm")
    args.engine_type = engine_type
    if engine_type != "sglang" and args.bootstrap_port:
        parser.error("--bootstrap-port is only valid with --engine-type sglang")
    if engine_type == "sglang" and args.action in ("set", "add") and args.prefill and not args.bootstrap_port:
        parser.error("--engine-type sglang requires --bootstrap-port for every --prefill instance group")
    return args


def http_json(
    method: str,
    url: str,
    body: dict | None = None,
    timeout: int = 10,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8")


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def mgmt_json(
    method: str,
    url: str,
    body: dict | None = None,
    timeout: int = 10,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Call Coordinator management HTTP and exit with a readable error on failure."""
    try:
        if headers:
            return http_json(method, url, body, timeout, headers)
        return http_json(method, url, body, timeout)
    except urllib.error.HTTPError as exc:
        detail = _http_error_detail(exc)
        suffix = f": {detail}" if detail else ""
        sys.exit(f"ERROR: {method} {url} -> HTTP {exc.code}{suffix}")
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"ERROR: {method} {url} failed: {exc}")


def parse_endpoint(raw: str) -> tuple[str, str]:
    raw = raw.strip()
    ip, port = split_address(raw)
    if not ip or not port or not port.isdigit():
        sys.exit(f"ERROR: invalid endpoint '{raw}', expected IP:PORT")
    return ip, port


def parse_endpoint_group(group: str) -> list[tuple[str, str]]:
    """Parse an endpoint group into a deterministic order independent of CLI input order."""
    endpoints = [parse_endpoint(raw) for raw in group.split(",") if raw.strip()]
    if not endpoints:
        sys.exit(f"ERROR: empty endpoint group '{group}'")
    return sorted(endpoints, key=lambda endpoint: (endpoint[0], int(endpoint[1])))


def first_endpoint(group: str) -> tuple[str, str]:
    return parse_endpoint_group(group)[0]


def derive_instance_id(role: str, group: str) -> int:
    endpoints = parse_endpoint_group(group)
    identity = "|".join([role, *(f"{ip}:{port}" for ip, port in endpoints)])
    digest = zlib.crc32(identity.encode()) & STANDALONE_ID_MASK
    return STANDALONE_ID_NAMESPACE | digest


def iter_engine_endpoints(args: argparse.Namespace) -> list[tuple[str, str]]:
    endpoints: list[tuple[str, str]] = []
    for groups in (args.prefill, args.decode):
        for group in groups:
            endpoints.extend(parse_endpoint_group(group))
    return endpoints


def fetch_engine_model_ids(ip: str, port: str) -> tuple[str, list[str]]:
    url = f"http://{format_address(ip, port)}/v1/models"
    _, body = http_json("GET", url, timeout=HEALTH_TIMEOUT_SEC)
    payload = json.loads(body)
    model_ids = [m.get("id") for m in payload.get("data", []) if m.get("id")]
    return url, model_ids


def resolve_model_name(args: argparse.Namespace) -> str:
    if args.model_name:
        return args.model_name
    last_error = None
    for ip, port in iter_engine_endpoints(args):
        try:
            url, model_ids = fetch_engine_model_ids(ip, port)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = f"{ip}:{port} ({exc})"
            continue
        if len(model_ids) == 1:
            return model_ids[0]
        if not model_ids:
            sys.exit(f"ERROR: {url} returned no models; pass --model-name explicitly")
        sys.exit(f"ERROR: {url} serves multiple models {model_ids}; pass --model-name to choose one")
    hint = f"; last error: {last_error}" if last_error else ""
    sys.exit(f"ERROR: no reachable engine /v1/models{hint}; pass --model-name explicitly")


def probe_endpoint(ip: str, port: str, model_name: str) -> bool:
    try:
        url, model_ids = fetch_engine_model_ids(ip, port)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"WARN: http://{format_address(ip, port)}/v1/models unreachable ({exc})", file=sys.stderr)
        return False
    if not model_ids:
        print(f"WARN: {url} returned no models", file=sys.stderr)
        return False
    if model_name not in model_ids:
        print(f"WARN: {url} serves {sorted(model_ids)}, expected '{model_name}'", file=sys.stderr)
        return False
    return True


def build_endpoints(
    group: str,
    model_name: str | None,
    probe: bool,
    kv_events_base_port: int | None = None,
    kv_replay_base_port: int | None = None,
    bootstrap_port: int | None = None,
) -> dict[str, dict[int, dict]]:
    by_ip: dict[str, dict[int, dict]] = {}
    parsed_endpoints = parse_endpoint_group(group)
    if kv_events_base_port is not None and kv_events_base_port + len(parsed_endpoints) - 1 > 65535:
        sys.exit(
            f"ERROR: KV-events port range for group '{group}' exceeds 65535: "
            f"{kv_events_base_port}+{len(parsed_endpoints) - 1}"
        )
    if kv_replay_base_port is not None and kv_replay_base_port + len(parsed_endpoints) - 1 > 65535:
        sys.exit(
            f"ERROR: KV-replay port range for group '{group}' exceeds 65535: "
            f"{kv_replay_base_port}+{len(parsed_endpoints) - 1}"
        )
    for ep_id, (ip, port) in enumerate(parsed_endpoints):
        if probe and model_name is not None and not probe_endpoint(ip, port, model_name):
            sys.exit(
                f"ERROR: probe failed for {ip}:{port} in group '{group}'; "
                "refusing incomplete instance. Pass --no-health-check to skip probes."
            )
        endpoint = {
            "id": ep_id,
            "ip": ip,
            "business_port": port,
            "status": "normal",
            "headless": False,
        }
        if kv_events_base_port is not None:
            endpoint["kv_events_port"] = kv_events_base_port + ep_id
        if kv_replay_base_port is not None:
            endpoint["kv_replay_port"] = kv_replay_base_port + ep_id
        if bootstrap_port is not None:
            endpoint["bootstrap_port"] = bootstrap_port
        by_ip.setdefault(ip, {})[ep_id] = endpoint
    return by_ip


def build_instances(args: argparse.Namespace, model_name: str | None) -> list[dict]:
    instances: list[dict] = []
    probe = args.action != "del" and not args.no_health_check
    # Normalize the engine family once so the submitted payload (and the coordinator
    # instance pool) always carries the canonical lowercase value, matching the
    # external JSON protocol which lowercases engine_type in to_internal().
    engine_type = (getattr(args, "engine_type", "") or "vllm").strip().lower() or "vllm"
    dispatch_capability = getattr(args, "dispatch_capability", None)
    total_groups = len(args.prefill) + len(args.decode)
    kv_events_ports = getattr(args, "kv_events_port", [])
    if kv_events_ports and len(kv_events_ports) not in (len(args.prefill), total_groups):
        sys.exit("ERROR: repeat --kv-events-port once per --prefill group or once per (--prefill + --decode) group")
    kv_replay_ports = getattr(args, "kv_replay_port", [])
    if kv_replay_ports and len(kv_replay_ports) not in (len(args.prefill), total_groups):
        sys.exit("ERROR: repeat --kv-replay-port once per --prefill group or once per (--prefill + --decode) group")
    bootstrap_ports = getattr(args, "bootstrap_port", [])
    if bootstrap_ports and len(bootstrap_ports) != len(args.prefill):
        sys.exit("ERROR: repeat --bootstrap-port exactly once per --prefill instance group")
    prefill_count = len(args.prefill)
    for role, groups in (("prefill", args.prefill), ("decode", args.decode)):
        for group_index, group in enumerate(groups):
            port_idx = group_index if role == "prefill" else prefill_count + group_index
            kv_events_base_port = kv_events_ports[port_idx] if port_idx < len(kv_events_ports) else None
            if kv_events_base_port is not None and not 1 <= kv_events_base_port <= 65535:
                sys.exit("ERROR: --kv-events-port must be in range 1-65535")
            kv_replay_base_port = kv_replay_ports[port_idx] if port_idx < len(kv_replay_ports) else None
            if kv_replay_base_port is not None and not 1 <= kv_replay_base_port <= 65535:
                sys.exit("ERROR: --kv-replay-port must be in range 1-65535")
            bootstrap_port = bootstrap_ports[group_index] if bootstrap_ports and role == "prefill" else None
            if bootstrap_port is not None and not 1 <= bootstrap_port <= 65535:
                sys.exit("ERROR: --bootstrap-port must be in range 1-65535")
            ip, port = first_endpoint(group)
            by_ip = build_endpoints(group, model_name, probe, kv_events_base_port, kv_replay_base_port, bootstrap_port)
            if not by_ip:
                print(
                    f"WARN: no endpoint in group '{group}' ({role}); instance skipped",
                    file=sys.stderr,
                )
                continue
            name = model_name or "unknown"
            instance = {
                "job_name": f"{name}-{role}-{ip}-{port}",
                "model_name": name,
                "engine_type": engine_type,
                "id": derive_instance_id(role, group),
                "role": role,
                "status": "active",
                "enable_multi_endpoints": True,
                "endpoints": by_ip,
            }
            if dispatch_capability:
                instance["dispatch_capabilities"] = [dispatch_capability]
            instances.append(instance)
    for instance_id in args.ids:
        # These schema placeholders make --dry-run self-contained. Before a live
        # deletion, _prepare_instances_for_refresh replaces them with the identity
        # returned by GET /instances.
        instances.append(
            {
                "job_name": f"id-{instance_id}",
                "model_name": "unknown",
                "id": instance_id,
                "role": "prefill",
                "status": "active",
            }
        )
    instance_ids = [instance["id"] for instance in instances]
    if len(instance_ids) != len(set(instance_ids)):
        duplicates = sorted({instance_id for instance_id in instance_ids if instance_ids.count(instance_id) > 1})
        sys.exit(f"ERROR: duplicate instance ID(s) derived in one request: {duplicates}")
    if not instances:
        sys.exit("ERROR: no instance left to submit; aborting")
    return instances


def wait_liveness(mgmt_url: str, timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            http_json("GET", f"{mgmt_url}/liveness", timeout=5)
            return
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    sys.exit(f"ERROR: Coordinator {mgmt_url} not live after {timeout}s")


def _load_mgmt_headers(api_key_file: str) -> dict[str, str]:
    if not api_key_file:
        return {}
    try:
        api_key = Path(api_key_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        sys.exit(f"ERROR: failed to read management API key file '{api_key_file}': {exc}")
    if not api_key or "\n" in api_key or "\r" in api_key:
        sys.exit("ERROR: management API key file must contain exactly one non-empty line")
    return {MGMT_API_KEY_HEADER: api_key}


def _print_instance_list(mgmt_url: str, headers: dict[str, str]) -> None:
    _, body = mgmt_json("GET", f"{mgmt_url}/instances", headers=headers)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        print(body)
        return
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _fetch_registered_instances(mgmt_url: str, headers: dict[str, str]) -> list[dict]:
    _, body = mgmt_json("GET", f"{mgmt_url}/instances", headers=headers)
    return parse_registered_instances(body)


def parse_registered_instances(body: str) -> list[dict]:
    try:
        payload = json.loads(body)
        instances = payload.get("instances")
    except (json.JSONDecodeError, AttributeError) as exc:
        sys.exit(f"ERROR: invalid GET /instances response: {exc}")
    if not isinstance(instances, list) or not all(isinstance(instance, dict) for instance in instances):
        sys.exit("ERROR: invalid GET /instances response: 'instances' must be a list")
    return instances


def _normalize_host(host: str) -> str:
    """Return a canonical host for endpoint matching (brackets removed, IPv6 compressed)."""
    try:
        return ip_address(host).compressed
    except ValueError:
        return host


def _endpoint_signature(instance: dict) -> tuple[tuple[str, str, bool], ...]:
    """Return the order-independent network identity of an endpoint group."""
    endpoints = instance.get("endpoints") or {}
    if isinstance(endpoints, list):
        raw_endpoints = endpoints
    elif isinstance(endpoints, dict):
        raw_endpoints = [
            endpoint
            for pod_endpoints in endpoints.values()
            if isinstance(pod_endpoints, dict)
            for endpoint in pod_endpoints.values()
            if isinstance(endpoint, dict)
        ]
    else:
        return ()
    return tuple(
        sorted(
            (
                _normalize_host(str(endpoint.get("ip", ""))),
                str(endpoint.get("business_port", "")),
                bool(endpoint.get("headless", False)),
            )
            for endpoint in raw_endpoints
        )
    )


def _iter_endpoint_dicts(instance: dict) -> list[dict]:
    """Return endpoint dicts from either the list or the pod-nested dict layout."""
    endpoints = instance.get("endpoints") or {}
    if isinstance(endpoints, list):
        return [endpoint for endpoint in endpoints if isinstance(endpoint, dict)]
    if isinstance(endpoints, dict):
        return [
            endpoint
            for pod_endpoints in endpoints.values()
            if isinstance(pod_endpoints, dict)
            for endpoint in (pod_endpoints or {}).values()
            if isinstance(endpoint, dict)
        ]
    return []


def _fill_del_endpoint_metadata(instance: dict, existing: dict) -> None:
    """Carry registered bootstrap ports into a by-endpoint del payload.

    The coordinator includes bootstrap_port in the delete endpoint identity, so a
    del-by-endpoint request must replay the registered value. Omitted values are
    copied from GET /instances by (ip, business_port) so operators do not need to
    repeat them; a value that contradicts the registered one is rejected early.
    """
    # Match endpoints by canonical host so IPv6 spellings/brackets cannot split the
    # identity. A missing "bootstrap_port" key means an older Coordinator that does not
    # expose the field; in that case we still replay the registered IP spelling but
    # cannot validate or autofill the port.
    registered = {
        (_normalize_host(str(endpoint.get("ip", ""))), str(endpoint.get("business_port", ""))): endpoint
        for endpoint in _iter_endpoint_dicts(existing)
        if endpoint.get("ip")
    }
    if not registered:
        return
    for endpoint in _iter_endpoint_dicts(instance):
        key = (_normalize_host(str(endpoint.get("ip", ""))), str(endpoint.get("business_port", "")))
        registered_endpoint = registered.get(key)
        if registered_endpoint is None:
            continue
        # Replay the registered IP spelling so the coordinator's delete identity matches.
        endpoint["ip"] = registered_endpoint.get("ip", endpoint["ip"])
        if "bootstrap_port" not in registered_endpoint:
            continue
        registered_port = registered_endpoint.get("bootstrap_port")
        submitted_port = endpoint.get("bootstrap_port")
        if submitted_port is None:
            if registered_port is not None:
                endpoint["bootstrap_port"] = registered_port
        elif registered_port is None or submitted_port != registered_port:
            sys.exit(
                f"ERROR: bootstrap_port mismatch for {key[0]}:{key[1]}: registered "
                f"{registered_port}, submitted {submitted_port}; del must replay the registered value"
            )


def _prepare_instances_for_refresh(action: str, instances: list[dict], registered: list[dict]) -> None:
    """Detect ID collisions and resolve endpoint-based deletion to the registered ID."""
    registered_by_id: dict[int, dict] = {}
    for existing in registered:
        instance_id = existing.get("id")
        if not isinstance(instance_id, int):
            continue
        if instance_id in registered_by_id:
            sys.exit(f"ERROR: Coordinator returned duplicate registered instance ID {instance_id}")
        registered_by_id[instance_id] = existing

    if action == "del":
        for instance in instances:
            if not instance.get("endpoints"):
                instance_id = instance["id"]
                existing = registered_by_id.get(instance_id)
                if existing is None:
                    sys.exit(f"ERROR: no registered instance with ID {instance_id}")
                for field in ("role", "job_name", "model_name", "engine_type"):
                    if existing.get(field) is not None:
                        instance[field] = existing[field]
                continue
            identity = (instance.get("role"), _endpoint_signature(instance))
            matches = [
                existing for existing in registered if (existing.get("role"), _endpoint_signature(existing)) == identity
            ]
            if not matches:
                sys.exit(
                    f"ERROR: no registered instance matches role={instance.get('role')} "
                    f"endpoints={_endpoint_signature(instance)}"
                )
            if len(matches) > 1:
                sys.exit("ERROR: multiple registered instances match the requested endpoint group")
            existing = matches[0]
            instance["id"] = existing["id"]
            instance["job_name"] = existing.get("job_name", instance["job_name"])
            instance["model_name"] = existing.get("model_name", instance["model_name"])
            if existing.get("engine_type") is not None:
                instance["engine_type"] = existing["engine_type"]
            _fill_del_endpoint_metadata(instance, existing)
        return

    for instance in instances:
        existing = registered_by_id.get(instance["id"])
        if existing is None:
            continue
        same_endpoint_identity = existing.get("role") == instance.get("role") and _endpoint_signature(
            existing
        ) == _endpoint_signature(instance)
        same_add_identity = same_endpoint_identity and existing.get("job_name") == instance.get("job_name")
        if not same_endpoint_identity or (action == "add" and not same_add_identity):
            sys.exit(f"ERROR: instance ID {instance['id']} is already registered to a different instance")
        if (
            action == "set"
            and instance.get("engine_type") == "vllm"
            and existing.get("dispatch_capabilities")
            and "dispatch_capabilities" not in instance
        ):
            instance["dispatch_capabilities"] = existing["dispatch_capabilities"]


def submit_instances(mgmt_url: str, mgmt_headers: dict[str, str], action: str, instances: list[dict]) -> None:
    registered = _fetch_registered_instances(mgmt_url, mgmt_headers)
    _prepare_instances_for_refresh(action, instances, registered)
    payload = {"event": action, "instances": instances}
    mgmt_json("POST", f"{mgmt_url}/instances/refresh", payload, headers=mgmt_headers)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    mgmt_url = f"{args.coordinator.rstrip('/')}:{args.mgmt_port}"
    if args.action == "list":
        mgmt_headers = _load_mgmt_headers(args.mgmt_api_key_file)
        wait_liveness(mgmt_url, args.timeout)
        _print_instance_list(mgmt_url, mgmt_headers)
        return

    model_name = None if args.action == "del" else resolve_model_name(args)
    instances = build_instances(args, model_name)
    payload = {"event": args.action, "instances": instances}

    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    mgmt_headers = _load_mgmt_headers(args.mgmt_api_key_file)
    wait_liveness(mgmt_url, args.timeout)
    submit_instances(mgmt_url, mgmt_headers, args.action, instances)
    names = ", ".join(f"{i['job_name']}({i['role']}/{i['id']})" for i in instances)
    print(f"{args.action} {len(instances)} instance(s): {names}")
    _, readiness = mgmt_json("GET", f"{mgmt_url}/readiness")
    print(f"readiness: {readiness}")


if __name__ == "__main__":
    main()
