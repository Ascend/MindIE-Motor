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
from collections import Counter
from urllib.error import HTTPError
from urllib.request import urlopen

from motor.common.resources.dispatch import DispatchPlan
from motor.coordinator import register


def topology(instances: list[dict]) -> Counter:
    return Counter(
        (item["id"], item["role"], item["model_name"], register._endpoint_signature(item)) for item in instances
    )


def registered_topology(url: str, headers: dict[str, str]) -> Counter:
    try:
        _, body = register.http_json("GET", f"{url}/instances", headers=headers)
    except HTTPError as exc:
        if exc.code not in (502, 503, 504):
            sys.exit(f"ERROR: GET {url}/instances -> HTTP {exc.code}")
        raise
    return topology(register.parse_registered_instances(body))


def wait_for_engine_model(args) -> str:
    endpoints = register.iter_engine_endpoints(args)
    while True:
        common_ids = None
        for ip, port in endpoints:
            try:
                url, models = register.fetch_engine_model_ids(ip, port)
            except HTTPError as exc:
                if exc.code not in (502, 503, 504):
                    raise
                break
            except OSError:
                break
            if not models:
                break
            if common_ids is None:
                common_ids = models
            else:
                common_ids = [model for model in common_ids if model in models]
            if not common_ids:
                sys.exit(f"ERROR: no common model ID across endpoints through {url}; check --served-model-name")
        else:
            print(f"Selected model for registration: {common_ids[0]}", flush=True)
            return common_ids[0]
        time.sleep(2)


def inference_tls_context() -> ssl.SSLContext:
    from motor.common.http.cert_util import CertUtil
    from motor.config.coordinator import CoordinatorConfig

    context = CertUtil.create_ssl_context(CoordinatorConfig.from_json().infer_tls_config, ssl.Purpose.CLIENT_AUTH)
    if context is None:
        raise ValueError("Unable to load inference TLS credentials for readiness probe")
    return context


def serving_models(host: str, port: int, context: ssl.SSLContext | None) -> bool:
    if context is None:
        _, models = register.fetch_engine_model_ids(host, str(port))
        return bool(models)
    with urlopen(f"https://{host}:{port}/v1/models", context=context, timeout=2) as response:
        return any(item.get("id") for item in json.load(response).get("data", []))


def callbacks_ready(addresses: tuple[str, ...]) -> bool:
    for address in addresses:
        _, body = register.http_json("GET", f"http://{address}/openapi.json", timeout=2)
        if "post" not in json.loads(body).get("paths", {}).get("/v1/metaserver", {}):
            return False
    return True


def main(
    argv: list[str],
    scheme: str,
    port: int,
    dispatch_mode: str,
    infer_host: str = "127.0.0.1",
    callback_addresses: tuple[str, ...] = (),
) -> None:
    args = register.parse_args(argv)
    url = f"{args.coordinator}:{args.mgmt_port}"
    headers = register._load_mgmt_headers(args.mgmt_api_key_file)
    print(f"Waiting for Coordinator management at {url}", flush=True)
    register.wait_liveness(url, args.timeout)
    print("Checking vLLM models and endpoints", flush=True)
    model = wait_for_engine_model(args)
    args.no_health_check = True  # All endpoints were probed together above.
    instances = register.build_instances(args, model)
    plan = {"cpcd": DispatchPlan.PREFILL_HANDOFF_DECODE, "cdp": DispatchPlan.CONCURRENT_ENGINE_SYNC}[dispatch_mode]
    for instance in instances:
        instance["dispatch_capabilities"] = [plan.value]
    print(f"Registering {len(instances)} instances", flush=True)
    register.submit_instances(url, headers, "set", instances)
    expected = topology(instances)
    print("Waiting for registered topology and Coordinator readiness", flush=True)
    context = inference_tls_context() if scheme == "https" else None
    deadline = time.monotonic() + args.timeout
    last_error = "waiting for the registered topology and serving endpoints"
    while time.monotonic() < deadline:
        try:
            if registered_topology(url, headers) == expected:
                _, body = register.http_json("GET", f"{url}/readiness", headers=headers)
                if (
                    json.loads(body).get("ready") is True
                    and serving_models(infer_host, port, context)
                    and callbacks_ready(callback_addresses)
                ):
                    print(f"Coordinator ready with {len(instances)} registered instances", flush=True)
                    return
        except (OSError, ValueError) as exc:
            last_error = str(exc)
        time.sleep(0.5)

    sys.exit(f"ERROR: Coordinator readiness timed out after registration: {last_error}")


if __name__ == "__main__":
    scheme, port, mode, host, addresses, *options = sys.argv[1:]
    main(options, scheme, int(port), mode, host, tuple(addresses.split(",")) if addresses else ())
