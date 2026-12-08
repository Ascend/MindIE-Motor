# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import getpass
import ipaddress
import json
import re
import shutil
import subprocess
import time
import logging
import os
import argparse
import stat
import ctypes
import sys
from ssl import create_default_context, Purpose
from dataclasses import dataclass
import urllib3

# Configure log format and level
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()  # Output to console
    ],
)

TEST_METRIC_NAME = "request_success_total"
MGMT_API_KEY_HEADER = "X-Motor-Management-Key"
INSTANCE_STATUS_POLL_INTERVAL = 10
INSTANCE_STATUS_UNHEALTHY_THRESHOLD = 2
_DEPLOY_NOSTEP_SUPPORTED = None
_DEPLOY_SKIP_CHECK_SUPPORTED = None


def format_address(host, port):
    try:
        if isinstance(ipaddress.ip_address(host.strip("[]")), ipaddress.IPv6Address):
            return f"[{host.strip('[]')}]:{port}"
    except ValueError:
        pass
    return f"{host}:{port}"


@dataclass
class CheckParams:
    with_cert: bool
    model_name: str
    input_content: str
    coordinator_port: str
    coordinator_obs_port: str
    namespace: str
    coordinator_ip: str = ""
    management_api_key: str = ""
    service_name: str = ""


def is_docker_only(params: CheckParams) -> bool:
    return bool(params.coordinator_ip)


def resolve_coordinator_ip(params: CheckParams) -> str:
    if params.coordinator_ip:
        return params.coordinator_ip
    return fetch_ip_with_namespace_and_name(params.namespace, "coordinator", params.service_name)


def resolve_model_name(user_config: dict, default: str = "Unknown") -> str:
    """Resolve model_name from engine_config (native) or model_config (legacy).

    Self-contained for independent release; does not depend on lib.utils.
    """
    engine_section = user_config.get("motor_engine_prefill_config") or user_config.get("motor_engine_union_config", {})
    engine_config = engine_section.get("engine_config", {})
    engine_type = engine_section.get("engine_type", "vllm")
    if engine_type == "sglang":
        name = engine_config.get("served-model-name")
    else:
        name = engine_config.get("served_model_name")
    if name:
        return name
    model_config = engine_section.get("model_config", {})
    return model_config.get("model_name", default)


def deploy_supports_nostep():
    """Return True when local deploy.py accepts --nostep (for backward compatibility)."""
    global _DEPLOY_NOSTEP_SUPPORTED
    if _DEPLOY_NOSTEP_SUPPORTED is not None:
        return _DEPLOY_NOSTEP_SUPPORTED
    result = subprocess.run(
        [shutil.which("python3"), "deploy.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    help_text = f"{result.stdout or ''}{result.stderr or ''}"
    _DEPLOY_NOSTEP_SUPPORTED = "--nostep" in help_text
    if _DEPLOY_NOSTEP_SUPPORTED:
        logging.info("deploy.py supports --nostep; ras_monitor will skip startup progress bar when calling deploy")
    else:
        logging.warning(
            "deploy.py does not support --nostep (older version); "
            "startup progress bar may appear when deploy is invoked"
        )
    return _DEPLOY_NOSTEP_SUPPORTED


def deploy_supports_skip_check():
    """Return True when local deploy.py accepts --skip-check (for backward compatibility)."""
    global _DEPLOY_SKIP_CHECK_SUPPORTED
    if _DEPLOY_SKIP_CHECK_SUPPORTED is not None:
        return _DEPLOY_SKIP_CHECK_SUPPORTED
    result = subprocess.run(
        [shutil.which("python3"), "deploy.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    help_text = f"{result.stdout or ''}{result.stderr or ''}"
    _DEPLOY_SKIP_CHECK_SUPPORTED = "--skip-check" in help_text
    if _DEPLOY_SKIP_CHECK_SUPPORTED:
        logging.info("deploy.py supports --skip-check; ras_monitor will bypass the deployment security pre-check")
    return _DEPLOY_SKIP_CHECK_SUPPORTED


def build_deploy_cmd(boot_args):
    cmd = ["python3", "deploy.py"] + list(boot_args)
    if deploy_supports_nostep() and "--nostep" not in cmd:
        cmd.append("--nostep")
    if deploy_supports_skip_check() and "--skip-check" not in cmd:
        cmd.append("--skip-check")
    return cmd


def kubectl_get_pods(namespace: str) -> list[dict]:
    """Return the pods in one namespace as structured kubectl output."""
    kubectl = shutil.which("kubectl")
    if not kubectl:
        raise RuntimeError("kubectl not found")
    result = subprocess.run(
        [kubectl, "get", "pods", "-n", namespace, "-o", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Cannot list pods in {namespace}: {detail}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Cannot parse pod list in {namespace}") from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise RuntimeError(f"Cannot parse pod list in {namespace}")
    return items


def load_cert():
    context = create_default_context(Purpose.SERVER_AUTH)
    cert_file_map = {
        "ca_cert": "./security/ca.pem",
        "tls_cert": "./security/cert.pem",
        "tls_key": "./security/cert.key.pem",
    }
    for _, cert_files in cert_file_map.items():
        if not os.path.exists(cert_files):
            return None
    for _, cert_files in cert_file_map.items():
        try:
            file_stat = os.stat(cert_files)
            file_mode = file_stat.st_mode

            if file_mode & (stat.S_IRWXG | stat.S_IRWXO | stat.S_IXUSR):
                logging.error(
                    f"{cert_files} has overly permissive permissions"
                    f" (current: {oct(file_mode & 0o777)[-3:]}, required: 600 or less)"
                )
                return None

        except OSError as e:
            logging.error(f"Error checking permissions for {cert_files}: {e}")
            return None

    password = getpass.getpass("Please enter the coordinator cert password: ")
    context.load_verify_locations(cafile=cert_file_map["ca_cert"])
    context.load_cert_chain(certfile=cert_file_map["tls_cert"], keyfile=cert_file_map["tls_key"], password=password)
    password_len = len(password)
    password_offset = sys.getsizeof(password) - password_len - 1
    ctypes.memset(id(password) + password_offset, 0, password_len)
    return context


def pod_belongs_to_service(pod_name: str, service_name: str) -> bool:
    """Empty service_name keeps the historical namespace-wide match."""
    if not service_name:
        return True
    return pod_name.startswith(f"{service_name}-")


def _pod_name(pod: dict) -> str:
    metadata = pod.get("metadata")
    name = metadata.get("name") if isinstance(metadata, dict) else ""
    return name if isinstance(name, str) else ""


def _pod_is_ready(pod: dict) -> bool:
    status = pod.get("status")
    containers = status.get("containerStatuses") if isinstance(status, dict) else None
    return bool(containers) and all(
        isinstance(container, dict) and container.get("ready") is True for container in containers
    )


def _pod_is_deleting(pod: dict) -> bool:
    metadata = pod.get("metadata")
    return isinstance(metadata, dict) and bool(metadata.get("deletionTimestamp"))


def fetch_ip_with_namespace_and_name(namespace: str, name: str, service_name: str = "") -> str:
    for pod in kubectl_get_pods(namespace):
        pod_name = _pod_name(pod)
        if name not in pod_name or not pod_belongs_to_service(pod_name, service_name):
            continue
        if _pod_is_deleting(pod) or not _pod_is_ready(pod):
            continue
        status = pod.get("status")
        pod_ip = status.get("podIP") if isinstance(status, dict) else ""
        if isinstance(pod_ip, str) and pod_ip:
            return pod_ip
    return ""


def resolve_user_config_path(boot_args: list) -> str:
    """Resolve user_config.json path from deploy-style argv tokens."""
    file_key, dir_key = "user_config_path", "config_dir"
    _opt_value_key = {
        "--user_config_path": file_key,
        "--config": file_key,
        "--config_dir": dir_key,
        "--dir": dir_key,
    }
    parsed = {file_key: None, dir_key: None}
    it = iter(boot_args)
    for token in it:
        key = _opt_value_key.get(token)
        if key is None:
            continue
        try:
            value = next(it)
        except StopIteration:
            raise ValueError(f"Invalid input args: {token} requires a value") from None
        if value.startswith("--"):
            raise ValueError(f"Invalid input args: {token} requires a value")
        parsed[key] = value

    user_config_path = parsed[file_key]
    config_dir = parsed[dir_key]
    if user_config_path is None and config_dir is None:
        raise ValueError("Missing required configuration. Please check the boot arguments.")

    resolved_user_config_path = None
    if config_dir:
        dir_user_config = os.path.join(config_dir, "user_config.json")
        if not user_config_path:
            if os.path.exists(dir_user_config):
                resolved_user_config_path = dir_user_config
                logging.info(f"Using user_config.json from config_dir: {resolved_user_config_path}")
            else:
                logging.error(f"user_config.json not found in {config_dir}")
                raise FileNotFoundError(f"user_config.json not found in {config_dir}")
        else:
            resolved_user_config_path = user_config_path
            logging.info(f"User config path: {resolved_user_config_path}")
    else:
        resolved_user_config_path = user_config_path

    logging.info(f"resolved user_config_path: {resolved_user_config_path}")
    return resolved_user_config_path


def fetch_user_config(user_config_path: str) -> dict:
    try:
        with open(user_config_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, PermissionError) as e:
        logging.error(f"Failed to read user config file {user_config_path}: {e}")
        return None


def load_management_api_key(user_config: dict, user_config_path: str) -> str:
    key_config = user_config.get("motor_coordinator_config", {}).get("mgmt_api_key_config", {})
    if not key_config.get("enable_api_key", False):
        return ""
    key_file = key_config.get("api_key_file", "")
    if not key_file:
        logging.warning("Management API key authentication is enabled but api_key_file is empty")
        return ""
    if not os.path.isabs(key_file):
        key_file = os.path.join(os.path.dirname(os.path.abspath(user_config_path)), key_file)
    try:
        with open(key_file, "r", encoding="utf-8") as file:
            return file.read().strip()
    except (OSError, UnicodeError) as e:
        logging.warning("Failed to load management API key for Coordinator status query: %s", e)
        return ""


def check_service_status(http_pool_manager, params: CheckParams) -> bool:
    try:
        ip = resolve_coordinator_ip(params)
        if not ip:
            return False
        port = params.coordinator_port
        host_port = format_address(ip, port)
        logging.info(f"Fetch server ip and port successfully: {host_port}")
        http_prefix = "https" if params.with_cert else "http"
        response = http_pool_manager.request(
            "POST",
            f"{http_prefix}://{host_port}/v1/completions",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "model": params.model_name,
                    "prompt": params.input_content,
                    "temperature": 0,
                    "max_tokens": 2,
                    "stream": False,
                }
            ).encode(),
        )
        if response.status >= 400:
            logging.info(
                f"Response from Coordinator failed, status is {response.status}, content is {response.data.decode()}"
            )
            return False
    except Exception as e:
        logging.info(f"Failed to connect to coordinator because {e}")
        return False
    logging.info("MindIE MS service status is OK.")
    return True


def infer_with_retry(http_pool_manager, params: CheckParams, max_retries: int, interval_seconds: int):
    logging.info("Start to do virtual inference with metrics monitoring...")
    (last_success_count,) = get_metrics_values(http_pool_manager, params, TEST_METRIC_NAME)
    for i in range(max_retries):
        logging.info(f"Infer request for testing round {i + 1}")
        if check_service_status(http_pool_manager, params):
            logging.info("Coordinator is ready, infer successfully!")
            return True
        (cur_success_count,) = get_metrics_values(http_pool_manager, params, TEST_METRIC_NAME)
        logging.info(f"current success count: {cur_success_count}, last success count: {last_success_count}")
        if cur_success_count > last_success_count:
            logging.info(f"Metrics {TEST_METRIC_NAME} increased, infer successfully!")
            return True
        if cur_success_count > 0:
            last_success_count = cur_success_count
        time.sleep(interval_seconds)
    return False


def is_mindie_service_detected(namespace: str, service_name: str = "") -> bool:
    return any(pod_belongs_to_service(_pod_name(pod), service_name) for pod in kubectl_get_pods(namespace))


def list_service_names(namespace: str) -> set[str]:
    """Service identities still present, from the ownership label."""
    kubectl = shutil.which("kubectl")
    if not kubectl:
        raise RuntimeError("kubectl not found")
    result = subprocess.run(
        [
            kubectl,
            "get",
            "pods",
            "-n",
            namespace,
            "--no-headers",
            "-o",
            r"custom-columns=SVC:.metadata.labels.motor\.mindie\.io/service",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Cannot list service labels in {namespace}: {detail}")
    names = set()
    for column in result.stdout.split():
        if column and column != "<none>":
            names.add(column)
    return names


def choose_service_name(requested: str, present: set[str]) -> str:
    """Pick the service this monitor owns.

    One labeled service is selected automatically. Several require ``--service``,
    because a namespace is no longer the service. No label keeps the old namespace-wide behavior.
    """
    requested = (requested or "").strip()
    if requested:
        return requested
    if len(present) > 1:
        names = ", ".join(sorted(present))
        raise ValueError(f"namespace has more than one Motor service ({names}); pass --service")
    if len(present) == 1:
        return next(iter(present))
    return ""


def next_service_after_restart(before: set[str], removed: str, after: set[str]) -> str:
    """Identity created by the redeploy, ignoring services that were left running."""
    fresh = after - (before - {removed})
    if not fresh:
        return ""

    def sort_key(name: str) -> int:
        match = re.fullmatch(r"service([1-9][0-9]*)", name)
        return int(match.group(1)) if match else -1

    return max(fresh, key=sort_key)


def get_metrics_values(http_pool_manager, params: CheckParams, *metric_names) -> tuple:
    """
    Get multiple metric values from metrics API.
    Args:
        http_pool_manager: HTTP pool manager for making requests
        params: CheckParams object containing configuration
        *metric_names: Variable number of metric names to retrieve

    Returns:
        Tuple of metric values in the same order as metric_names.
        Returns tuple of -1 if metrics API call fails or metric not found.
    """
    # Fetch metrics from API
    try:
        coordinator_ip = resolve_coordinator_ip(params)
        if not coordinator_ip:
            return tuple(-1 for _ in metric_names)
        host_port = format_address(coordinator_ip, params.coordinator_obs_port)
        logging.info(f"Fetch coordinator ip successfully: {host_port}")
        http_prefix = "https" if params.with_cert else "http"
        response = http_pool_manager.request("GET", f"{http_prefix}://{host_port}/metrics")
        if response.status >= 400:
            logging.info(
                f"Response from Coordinator metrics failed, status is {response.status}, "
                f"content is {response.data.decode()}"
            )
            return tuple(-1 for _ in metric_names)
        resp_text = response.data.decode(errors="ignore")
    except Exception as e:
        logging.info(f"Failed to connect to coordinator because {e}")
        return tuple(-1 for _ in metric_names)

    # Parse metric values from response text
    def find_metric_value(metric_name: str) -> int:
        try:
            for line in resp_text.split('\n'):
                stripped = line.strip()
                if metric_name in line and not (stripped.startswith('#')):
                    if metric_name == "request_success_total" and "length" not in line:
                        continue
                    metric_value = int(float(line.split(" ")[-1]))
                    logging.info(f"Successfully get metrics info from coordinator, {metric_name}: {metric_value}")
                    return metric_value
        except Exception as e:
            logging.warning(f"Metric value for {metric_name} in response is not found: {e}")
        return -1

    return tuple(find_metric_value(metric_name) for metric_name in metric_names)


def instances_are_all_unhealthy(payload) -> bool:
    """Return True only for a non-empty, well-formed list whose healthy values are all false."""
    if not isinstance(payload, dict):
        return False
    instances = payload.get("instances")
    if not isinstance(instances, list) or not instances:
        return False
    for instance in instances:
        if not isinstance(instance, dict) or not isinstance(instance.get("healthy"), bool):
            return False
        if instance["healthy"]:
            return False
    return True


def query_all_instances_unhealthy(http_pool_manager, params: CheckParams) -> bool:
    """Query the public Coordinator status endpoint once; failures never imply all-unhealthy."""
    try:
        coordinator_ip = resolve_coordinator_ip(params)
        if not coordinator_ip:
            return False
        host_port = format_address(coordinator_ip, params.coordinator_obs_port)
        http_prefix = "https" if params.with_cert else "http"
        headers = {}
        if params.management_api_key:
            headers[MGMT_API_KEY_HEADER] = params.management_api_key
        response = http_pool_manager.request(
            "GET",
            f"{http_prefix}://{host_port}/instances",
            headers=headers,
        )
        if response.status >= 400:
            logging.warning("Coordinator instance status query failed with HTTP %s", response.status)
            return False
        payload = json.loads(response.data.decode("utf-8"))
    except Exception:
        logging.warning("Failed to query or parse Coordinator instance status", exc_info=True)
        return False
    return instances_are_all_unhealthy(payload)


def wait_for_all_instances_unhealthy(
    http_pool_manager,
    params: CheckParams,
    duration_seconds: int,
    poll_interval_seconds: int = INSTANCE_STATUS_POLL_INTERVAL,
    required_consecutive_results: int = INSTANCE_STATUS_UNHEALTHY_THRESHOLD,
) -> bool:
    """Require consecutive all-unhealthy results before reporting an instance failure."""
    deadline = time.monotonic() + duration_seconds
    consecutive_unhealthy_results = 0
    while True:
        if query_all_instances_unhealthy(http_pool_manager, params):
            consecutive_unhealthy_results += 1
            if consecutive_unhealthy_results >= required_consecutive_results:
                return True
        else:
            consecutive_unhealthy_results = 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_interval_seconds, remaining))


def restart_service(namespace: str, boot_args, service_name: str = "") -> str:
    """Restart one service. A named service is deleted alone; the redeploy's new identity is returned."""
    logging.info("Start to retain logs and restart service")
    subprocess.run([shutil.which("bash"), "show_log.sh"], check=False)
    if not os.path.exists(os.path.join(os.getcwd(), "delete.sh")):
        raise RuntimeError("delete.sh not found, couldn't exit gracefully!!!")
    before = list_service_names(namespace) if service_name else set()
    delete_cmd = [shutil.which("bash"), "delete.sh", namespace]
    if service_name:
        delete_cmd.append(service_name)
    delete_result = subprocess.run(delete_cmd, check=False)
    if delete_result.returncode != 0:
        raise RuntimeError(f"delete.sh failed for {namespace} {service_name} with exit code {delete_result.returncode}")
    while True:
        if not is_mindie_service_detected(namespace, service_name):
            logging.info("Delete mindie subprocess successfully!")
            break
        logging.info("Waiting for mindie subprocess to terminate!!!")
        time.sleep(10)

    subprocess.run(build_deploy_cmd(boot_args), check=False)
    if not service_name:
        if is_mindie_service_detected(namespace):
            logging.info("Restart service successfully!")
        return ""

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            adopted = next_service_after_restart(before, service_name, list_service_names(namespace))
            if adopted and is_mindie_service_detected(namespace, adopted):
                logging.info("Restart service successfully as %s", adopted)
                return adopted
        except RuntimeError as exc:
            logging.warning("Waiting for restarted service in %s: %s", namespace, exc)
        time.sleep(10)
    raise RuntimeError(f"Restart did not produce a service to monitor in {namespace}")


def record_docker_fault_and_exit(params: CheckParams, observation: str) -> None:
    logging.error(
        "Docker service is down, ras_monitor exits. "
        f"observation: {observation}, "
        f"coordinator_ip: {params.coordinator_ip}, "
        f"coordinator_port: {params.coordinator_port}, "
        f"coordinator_obs_port: {params.coordinator_obs_port}"
    )
    sys.exit(1)


def parse_ras_monitor_args(argv=None):
    parser = argparse.ArgumentParser(description="MindIE RAS Starter")
    parser.add_argument(
        "--coordinator-ip",
        default=None,
        help="Coordinator IP for Docker deployment; omit to discover via kubectl",
    )
    parser.add_argument(
        "--service",
        default="",
        help="serviceN to monitor when the namespace has more than one Motor service",
    )
    ras_args, boot_args = parser.parse_known_args(argv)
    return ras_args, boot_args


def parse_coordinator_ip(raw):
    if raw is None:
        return ""
    text = raw.strip().strip("[]")
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        logging.error(f"Invalid --coordinator-ip {raw!r}. Expected a valid IPv4 or IPv6 address.")
        sys.exit(1)


def main():
    ras_args, boot_args = parse_ras_monitor_args()
    coordinator_ip = parse_coordinator_ip(ras_args.coordinator_ip)
    user_config_path = resolve_user_config_path(boot_args)

    logging.info(f"Boot arguments: {boot_args}")

    probe_interval = 300
    do_inference_retries = 5
    do_inference_interval = 180
    input_content = "相对论的提出者是谁？"  # probing prompt
    http_timeout = 60  # urllib3 request timeout
    cert_context = load_cert()
    if cert_context:
        logging.info("Sending requests to Coordinator with ssl!")
        http_pool_manager = urllib3.PoolManager(
            ssl_context=cert_context, assert_hostname=False, timeout=http_timeout, retries=False
        )
    else:
        logging.info("Sending requests to Coordinator without ssl!")
        http_pool_manager = urllib3.PoolManager(cert_reqs="CERT_NONE", timeout=http_timeout, retries=False)
    user_config = fetch_user_config(user_config_path)
    model_name = resolve_model_name(user_config)

    try:
        coordinator_api_config = user_config["motor_coordinator_config"]["api_config"]
        obs_port = coordinator_api_config["coordinator_obs_port"]
        infer_port = coordinator_api_config["coordinator_api_infer_port"]
    except Exception:
        obs_port = 1027
        infer_port = 1025

    management_api_key = load_management_api_key(user_config, user_config_path)

    params = CheckParams(
        with_cert=(cert_context is not None),
        model_name=model_name,
        input_content=input_content,
        coordinator_port=str(infer_port),
        coordinator_obs_port=str(obs_port),
        namespace=user_config["motor_deploy_config"]["job_id"],
        coordinator_ip=coordinator_ip,
        management_api_key=management_api_key,
    )
    docker_only = is_docker_only(params)

    # The monitor may start before pods exist. Keep resolving until the target is visible,
    # so an empty namespace is not locked in as "watch every pod".
    if not docker_only:
        requested = (ras_args.service or "").strip()
        while True:
            if requested:
                params.service_name = requested
            else:
                try:
                    params.service_name = choose_service_name("", list_service_names(params.namespace))
                except (ValueError, RuntimeError) as exc:
                    logging.error("%s", exc)
                    sys.exit(1)
            if is_mindie_service_detected(params.namespace, params.service_name):
                break
            watched = params.service_name or params.namespace
            if requested:
                try:
                    present = list_service_names(params.namespace)
                except RuntimeError as exc:
                    logging.info(
                        f"Waiting for service {watched} to be deployed... (present services unavailable: {exc})"
                    )
                else:
                    present_text = ", ".join(sorted(present)) or "none"
                    logging.info(f"Waiting for service {watched} to be deployed... (present: {present_text})")
            else:
                logging.info(f"Waiting for service {watched} to be deployed...")
            time.sleep(10)
        if params.service_name:
            logging.info("Monitoring service %s in namespace %s", params.service_name, params.namespace)
        logging.info(f"Service {params.service_name or params.namespace} is deployed!!!")
        where = f"namespace: {params.namespace}"
        if params.service_name:
            where = f"{where}, service: {params.service_name}"
    else:
        where = f"coordinator_ip: {params.coordinator_ip}"
    logging.info(
        f"Starting monitoring service with {where}, "
        f"model_name: {params.model_name}, coordinator_port: "
        f"{params.coordinator_port}, coordinator_obs_port: "
        f"{params.coordinator_obs_port}"
    )

    restart_hint = "" if docker_only else ", restart service!"
    max_retry_time = 10240
    while max_retry_time > 0:
        # Check if service is ready
        while True:
            if check_service_status(http_pool_manager, params):
                logging.info("MindIE MS Coordinator is ready!!!")
                break
            logging.info("MindIE MS Coordinator is not ready...")
            time.sleep(10)
        max_retry_time -= 1
        observation = ""
        while True:
            logging.info(f"Start to monitor service, getting metrics with interval {probe_interval}s...")
            last_success_count, last_failed_count, last_running_count = get_metrics_values(
                http_pool_manager, params, "request_success_total", "request_failed_total", "num_requests_running"
            )

            if wait_for_all_instances_unhealthy(http_pool_manager, params, probe_interval):
                observation = "All Coordinator instances are unhealthy"
                logging.error(f"{observation}{restart_hint}")
                break

            logging.info("Start to examine service status...")
            # Check if metrics are available by trying to get one metric value
            (test_metric,) = get_metrics_values(http_pool_manager, params, TEST_METRIC_NAME)
            if test_metric == -1:
                logging.info("Metrics not available, doing virtual inference...")
                if not infer_with_retry(http_pool_manager, params, do_inference_retries, do_inference_interval):
                    observation = "Virtual inference failed"
                    logging.info(f"{observation}{restart_hint}")
                    break
                logging.info("Virtual inference succeeded, continue to monitor...")

            cur_success_count, cur_failed_count, cur_running_count = get_metrics_values(
                http_pool_manager, params, "request_success_total", "request_failed_total", "num_requests_running"
            )

            delta_success = (
                cur_success_count - last_success_count if cur_success_count >= 0 and last_success_count >= 0 else -1
            )
            delta_failed = (
                cur_failed_count - last_failed_count if cur_failed_count >= 0 and last_failed_count >= 0 else -1
            )

            if delta_success < 0:
                logging.info("Metrics values decreased, continue to monitor...")
                continue

            # Fault detection logic
            if delta_success > 0:
                logging.info("Success inference request count increased, continue to monitor...")
                continue
            if delta_success == 0:
                if delta_failed > 0:
                    logging.info(
                        f"Doing virtual inference in failure increase state, "
                        f"start to retry {do_inference_retries} times with "
                        f"interval {do_inference_interval}s"
                    )
                    if infer_with_retry(http_pool_manager, params, do_inference_retries, do_inference_interval):
                        continue
                    observation = "Virtual inference failed in failure increase state"
                    logging.info(f"{observation}{restart_hint}")
                    break
                if delta_failed == 0 or cur_failed_count == -1:
                    if cur_running_count == 0:  # No requests, idle state
                        logging.info(
                            f"Doing virtual inference in idle state, "
                            f"start to retry {do_inference_retries} times with "
                            f"interval {do_inference_interval}s"
                        )
                        if infer_with_retry(http_pool_manager, params, do_inference_retries, do_inference_interval):
                            continue
                        observation = "Virtual inference failed in idle state"
                        logging.info(f"{observation}{restart_hint}")
                        break
                    if cur_running_count > 0:
                        # running state, e.g. long sequence request
                        logging.info("System is busy, continue to monitor...")
                        continue

        if docker_only:
            record_docker_fault_and_exit(params, observation)
        params.service_name = restart_service(params.namespace, boot_args, params.service_name)


if __name__ == '__main__':
    main()
