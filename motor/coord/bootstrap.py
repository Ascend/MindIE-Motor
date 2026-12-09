# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""One-shot registration worker run by the standalone launcher."""

import json
import ssl
import sys
import time
from argparse import Namespace
from collections import Counter
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener, install_opener, urlopen

from motor.common.http.cert_util import CertUtil
from motor.common.resources.dispatch import DispatchPlan
from motor.common.utils.net import format_address
from motor.config.tls_config import TLSConfig
from motor.coordinator import register
from motor.coordinator.api_client.conductor_api_client import ConductorApiClient, conductor_instance_id


MANAGEMENT_LIVENESS_TIMEOUT = 120


def topology(instances: list[dict]) -> Counter:
    return Counter(
        (item["id"], item["role"], item["model_name"], register._endpoint_signature(item)) for item in instances
    )


def registered_topology(url: str, headers: dict[str, str], timeout=2) -> Counter:
    try:
        _, body = register.http_json("GET", f"{url}/instances", headers=headers, timeout=timeout)
    except HTTPError as exc:
        if exc.code not in (502, 503, 504):
            sys.exit(f"ERROR: GET {url}/instances -> HTTP {exc.code}")
        raise
    return topology(register.parse_registered_instances(body))


def model_ids(address, context, timeout=2):
    url = f"{'https' if context else 'http'}://{address}/v1/models"
    try:
        if context:
            with urlopen(url, context=context, timeout=timeout) as response:
                payload = json.load(response)
        else:
            _, body = register.http_json("GET", url, timeout=timeout)
            payload = json.loads(body)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ConnectionError(f"{url}: invalid JSON: {exc}") from exc
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list) or not all(
        isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] for item in models
    ):
        raise ConnectionError(f"{url}: expected data to be a list of models with nonempty string IDs")
    return [item["id"] for item in models]


def wait_for_engine_model(args, context):
    endpoints = register.iter_engine_endpoints(args)
    names = None
    if args.render_address:
        published = model_ids(args.render_address, None)
        names = [name for name in args.render_names if name in published]
        if not names:
            raise ValueError(f"Render {args.render_address} advertises {published}, expected {args.render_names}")
    start = next_report = time.monotonic()
    while True:
        common_ids = names
        pending = {}
        for ip, port in endpoints:
            address = format_address(ip, port)
            try:
                models = model_ids(address, context)
            except HTTPError as exc:
                if exc.code not in (502, 503, 504):
                    raise
                pending[address] = str(exc)
                continue
            except OSError as exc:
                if isinstance(getattr(exc, "reason", exc), ssl.SSLError):
                    raise
                pending[address] = str(exc)
                continue
            if not models:
                pending[address] = "empty model list"
                continue
            if common_ids is None:
                common_ids = models
            else:
                common_ids = [model for model in common_ids if model in models]
            if not common_ids:
                raise ValueError(f"no common model ID at {address}; check --served-model-name")
        if not pending:
            print(f"Selected model for registration: {common_ids[0]}", flush=True)
            return common_ids[0]
        now = time.monotonic()
        if now >= next_report:
            print(
                f"Waiting {now - start:.0f}s: {len(endpoints) - len(pending)}/{len(endpoints)} engines ready, "
                f"pending: {pending}",
                flush=True,
            )
            next_report = now + 30
        time.sleep(2)


def missing_registrations(address, required, timeout):
    _, body = register.http_json("GET", f"http://{address}/workers", timeout=timeout)
    registered = set()
    for worker in json.loads(body)["workers"]:
        registered.update(ConductorApiClient._normalize_service_key(worker))
    return [endpoint for key, endpoint in required.items() if key not in registered]


def main(settings: dict) -> None:
    args = Namespace(**settings, action="set", no_health_check=True, ids=[], coordinator="http://127.0.0.1")
    url = f"{args.coordinator}:{args.mgmt_port}"
    headers = register._load_mgmt_headers(settings["api_key_file"])
    print(f"Waiting for Coordinator management at {url}", flush=True)
    register.wait_liveness(url, MANAGEMENT_LIVENESS_TIMEOUT)
    print("Checking vLLM models and endpoints", flush=True)
    tls = TLSConfig.from_dict(settings["infer_tls"])
    context = CertUtil.create_ssl_context(tls, ssl.Purpose.CLIENT_AUTH) if tls.enable_tls else None
    if tls.enable_tls and context is None:
        raise ValueError("Cannot load inference TLS credentials")
    model = wait_for_engine_model(args, context)
    instances = register.build_instances(args, model)
    dispatch_mode = args.dispatch_mode
    plan = {"cpcd": DispatchPlan.PREFILL_HANDOFF_DECODE, "cdp": DispatchPlan.CONCURRENT_ENGINE_SYNC}[dispatch_mode]
    for instance in instances:
        instance["dispatch_capabilities"] = [plan.value]
    print(f"Registering {len(instances)} instances", flush=True)
    register.submit_instances(url, headers, "set", instances)
    expected = topology(instances)
    print("Waiting for registered topology and Coordinator readiness", flush=True)
    deadline = time.monotonic() + args.timeout
    required = {
        (conductor_instance_id(Namespace(**item)), ep["id"]): format_address(ep["ip"], ep["business_port"])
        for item in instances
        if item["role"] == "prefill"
        for group in item["endpoints"].values()
        for ep in group.values()
    }
    address = format_address(args.host, args.port)
    pending = url

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError(f"Coordinator readiness timed out after registration: {pending}")
        return min(2, seconds)

    while time.monotonic() < deadline:
        try:
            pending = f"{url}/instances"
            if registered_topology(url, headers, remaining()) != expected:
                raise ConnectionError("topology not applied")
            pending = f"{url}/readiness"
            _, body = register.http_json("GET", pending, headers=headers, timeout=remaining())
            if json.loads(body).get("ready") is not True:
                raise ConnectionError("management not ready")
            pending = address
            if model not in model_ids(address, context, remaining()):
                raise ConnectionError(f"missing model {model}")
            for callback in args.callbacks:
                pending = f"http://{callback}/openapi.json"
                _, body = register.http_json("GET", pending, timeout=remaining())
                if "post" not in json.loads(body).get("paths", {}).get("/v1/metaserver", {}):
                    raise ConnectionError("callback not ready")
            if args.conductor_address:
                pending = args.conductor_address
                missing = missing_registrations(pending, required, remaining())
                if missing:
                    raise ConnectionError(f"missing Prefill endpoints {missing}")
            remaining()
            print(f"Coordinator ready with {len(instances)} registered instances", flush=True)
            return
        except HTTPError as exc:
            if exc.code not in (502, 503, 504):
                raise
            pending += f": {exc}"
        except OSError as exc:
            pending += f": {exc}"
        time.sleep(min(0.5, remaining()))
    raise TimeoutError(f"Coordinator readiness timed out after registration: {pending}")


if __name__ == "__main__":
    try:
        install_opener(build_opener(ProxyHandler({})))  # Direct management and per-worker callback probes.
        main(json.load(sys.stdin))
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"Registration failed: {exc}")
