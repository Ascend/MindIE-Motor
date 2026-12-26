# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import asyncio
import ipaddress
import json
import logging
import os
import sys
from enum import Enum

import httpx

MOTOR_DEPLOY_CONFIG = "motor_deploy_config"
TLS_CONFIG = "tls_config"
MGMT_TLS_CONFIG = "mgmt_tls_config"
ENABLE_TLS = "enable_tls"
CA_FILE = "ca_file"
CERT_FILE = "cert_file"
KEY_FILE = "key_file"


class ConfigKey(Enum):
    MOTOR_CONTROLLER = "motor_controller_config"
    MOTOR_COORDINATOR = "motor_coordinator_config"
    MOTOR_KV_STORE = "kv_cache_store_config"
    MOTOR_NODEMANAGER_UNION = "motor_engine_union_config.motor_nodemanger_config"
    MOTOR_NODEMANAGER_PREFILL = "motor_engine_prefill_config.motor_nodemanger_config"
    MOTOR_NODEMANAGER_DECODE = "motor_engine_decode_config.motor_nodemanger_config"


# Set up logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Hard-coded URLs for controller/coordinator probe types
PROBE_URLS = {'startup': '/startup', 'readiness': '/readiness', 'liveness': '/liveness'}

# Hard-coded URLs for instance node probe types, /startup or /liveness is related to /node-manager/status
# - startup/liveness: /node-manager/status (HTTP 200)
# - readiness: /readiness (HTTP 200/503 based on nodemanager health)
NODE_MANAGER_PROBE_URLS = {
    'startup': '/node-manager/status',
    'liveness': '/node-manager/status',
    'readiness': '/readiness',
}

# Hard-coded default ports
DEFAULT_PORTS = {
    'controller': 1026,
    'coordinator': 1026,
    'node_manager': 1026,
    'kv_store': 50090,
}

API_KEYS = {
    "controller": "controller_api_port",
    "coordinator": "coordinator_api_mgmt_port",
    "node_manager": "node_manager_port",
    "kv_store": "metrics_port",
}

ENGINE_ROLES = ("union", "prefill", "decode")
KV_STORE_ROLE = "kv_store"

KV_STORE_HEALTH_PATH = "/health"
KV_STORE_PROBE_URLS = {
    'startup': KV_STORE_HEALTH_PATH,
    'readiness': KV_STORE_HEALTH_PATH,
    'liveness': "/livez",
}

ROLE_CONFIG_PATHS = {
    "controller": ConfigKey.MOTOR_CONTROLLER.value,
    "coordinator": ConfigKey.MOTOR_COORDINATOR.value,
    "union": ConfigKey.MOTOR_NODEMANAGER_UNION.value,
    "prefill": ConfigKey.MOTOR_NODEMANAGER_PREFILL.value,
    "decode": ConfigKey.MOTOR_NODEMANAGER_DECODE.value,
    "kv_store": ConfigKey.MOTOR_KV_STORE.value,
}

# HTTP request timeout. controller/coordinator/engine keep this value.
TIMEOUT = 600
# Share the 3s kubelet timeout across both requests, leaving time for process startup.
KV_STORE_HTTP_TIMEOUT = 2.5


def format_address(host, port):
    try:
        if isinstance(ipaddress.ip_address(host.strip("[]")), ipaddress.IPv6Address):
            return f"[{host.strip('[]')}]:{port}"
    except ValueError:
        pass
    return f"{host}:{port}"


def get_val_by_key_path(config, key_path):
    keys = key_path.split('.')
    config_element = config
    for key in keys:
        if not isinstance(config_element, dict) or key not in config_element:
            logger.info("Key '%s' not found in config: %s", key, key_path)
            return None
        config_element = config_element[key]
    return config_element


def get_builtin_default_port(role):
    """
    Get built-in default port when JSON config is not available.

    Args:
        role: 'controller' or 'coordinator'

    Returns:
        Built-in default port number, or -1 if not found
    """
    port = DEFAULT_PORTS.get(role)
    if port is not None:
        logger.info("Using hard-coded default port: %s", port)
        return port
    else:
        logger.error("Unknown role: %s", role)
        return -1


def _get_mgmt_tls_config(user_config):
    if not isinstance(user_config, dict):
        return None
    deploy_config = user_config.get(MOTOR_DEPLOY_CONFIG)
    if not isinstance(deploy_config, dict):
        return None
    tls_config = deploy_config.get(TLS_CONFIG)
    if not isinstance(tls_config, dict):
        return None
    mgmt_tls_config = tls_config.get(MGMT_TLS_CONFIG)
    if not isinstance(mgmt_tls_config, dict):
        return None
    return mgmt_tls_config


def get_config(role):
    config_path = os.environ.get('CONFIG_PATH')
    if not config_path:
        logger.error("CONFIG_PATH environment variable not set")
        return -1

    user_config_path = config_path
    if os.path.isdir(user_config_path):
        user_config_path = os.path.join(user_config_path, 'user_config.json')

    if not os.path.exists(user_config_path):
        logger.error("User config file does not exist: %s", user_config_path)
        return -1

    try:
        with open(user_config_path, 'r', encoding='utf-8') as file:
            user_config = json.load(file)
    except Exception as e:
        logger.error("Failed to load JSON config %s: %s", user_config_path, e)
        return -1

    if not isinstance(user_config, dict):
        logger.error("Invalid config format in %s, expected JSON object", user_config_path)
        return -1

    role_key = ROLE_CONFIG_PATHS.get(role)
    if not role_key:
        logger.error("Invalid role: %s, must be one of %s", role, list(ROLE_CONFIG_PATHS))
        return -1

    role_config = get_val_by_key_path(user_config, role_key)

    if isinstance(role_config, dict):
        config = dict(role_config)
    else:
        # Fallback: treat USER_CONFIG_PATH as a raw role config
        config = dict(user_config)
        logger.warning("Role config '%s' not found, using raw config from %s", role_key, user_config_path)

    mgmt_tls_config = _get_mgmt_tls_config(user_config)
    if isinstance(mgmt_tls_config, dict) and MGMT_TLS_CONFIG not in config:
        config[MGMT_TLS_CONFIG] = mgmt_tls_config

    return config


def get_probe_url(role, probe_type):
    if role == KV_STORE_ROLE:
        return KV_STORE_PROBE_URLS[probe_type]
    if role == 'node_manager' or role in ENGINE_ROLES:
        return NODE_MANAGER_PROBE_URLS[probe_type]
    return PROBE_URLS[probe_type]


def _http_options(ip, port, config, timeout):
    headers = {'User-Agent': 'sh-probe', 'Content-Type': 'application/json'}
    enable_tls = get_val_by_key_path(config, f'{MGMT_TLS_CONFIG}.{ENABLE_TLS}')
    scheme = "https" if enable_tls else "http"
    options = {"base_url": f"{scheme}://{format_address(ip, port)}", "headers": headers, "timeout": timeout}
    if enable_tls:
        cert_file = get_val_by_key_path(config, f'{MGMT_TLS_CONFIG}.{CERT_FILE}')
        key_file = get_val_by_key_path(config, f'{MGMT_TLS_CONFIG}.{KEY_FILE}')
        ca_file = get_val_by_key_path(config, f'{MGMT_TLS_CONFIG}.{CA_FILE}')
        password = get_val_by_key_path(config, f'{MGMT_TLS_CONFIG}.passwd_file')
        options["cert"] = (cert_file, key_file, password if password else None)
        options["verify"] = ca_file
    return options


def _http_get_status(ip, port, url_path, config, timeout=TIMEOUT, *, require_ready=False):
    """Return the HTTP status code, or None when the request does not complete."""
    try:
        with httpx.Client(**_http_options(ip, port, config, timeout)) as client:
            response = client.get(url_path)
        if require_ready and response.status_code == 200 and response.json().get("ready") is not True:
            logger.info("Coordinator is not ready to serve inference")
            return None
        return response.status_code
    except Exception as exc:
        logger.error("HTTP probe %s failed: %s", url_path, exc)
        return None


def send_http_request(ip, port, url_path, config, timeout=TIMEOUT, *, require_ready=False):
    """
    Send HTTP request to the probe endpoint.

    Args:
        ip: IP address
        port: Port number
        url_path: URL path (e.g., '/startup')

    Returns:
        True if successful, False otherwise
    """
    status_code = _http_get_status(ip, port, url_path, config, timeout, require_ready=require_ready)
    if status_code == 200:
        return True
    if status_code is not None:
        logger.error("HTTP request failed with status code: %s", status_code)
    return False


async def _check_kv_store(probe_type, options):
    async with httpx.AsyncClient(**options) as client:
        response = await client.get(KV_STORE_PROBE_URLS[probe_type])
        if probe_type == "liveness":
            if response.status_code == 404:
                logger.debug("kv_store /livez returned 404, probing /health")
                response = await client.get(KV_STORE_HEALTH_PATH)
            return response.status_code == 200

        if response.status_code != 200:
            return False
        # MemCache 1.0 returns plain OK. Newer versions can return an error JSON with HTTP 200.
        if response.content.strip() == b"OK":
            return True
        health = response.json()
        if not isinstance(health, dict) or health.get("status") != "ok" or health.get("service_ready") is not True:
            return False
        if health.get("ha_state") == "starting":
            return False
        # Non-HA deployments report unknown. A standby can start but must not receive traffic.
        return probe_type == "startup" or (health.get("role") != "standby" and health.get("ha_state") != "standby")


def probe_kv_store(ip, port, config, probe_type, timeout=KV_STORE_HTTP_TIMEOUT):
    """Bound both requests and body validation without changing process-wide timers."""
    options = _http_options(ip, port, config, timeout)
    try:
        return asyncio.run(asyncio.wait_for(_check_kv_store(probe_type, options), timeout))
    except asyncio.TimeoutError:
        logger.error("kv_store probe timed out")
    except (httpx.HTTPError, ValueError, OSError) as exc:
        logger.error("kv_store %s probe failed: %s", probe_type, exc)
    return False


def main():
    """
    Main probe function.
    Usage: python probe.py <role> <probe_type>
    Where:
        role: 'controller', 'coordinator', 'prefill', 'decode', 'union', or 'kv_store'
        probe_type: 'startup', 'readiness', or 'liveness'
    """
    if len(sys.argv) != 3:
        logger.error("Usage: python probe.py <role> <probe_type>")
        logger.error("  role: %s", list(ROLE_CONFIG_PATHS))
        logger.error("  probe_type: 'startup', 'readiness', or 'liveness'")
        sys.exit(1)

    role = sys.argv[1]
    probe_type = sys.argv[2]

    # Validate role
    if role not in ROLE_CONFIG_PATHS:
        logger.error("Invalid role: %s. Must be one of %s", role, list(ROLE_CONFIG_PATHS))
        sys.exit(1)

    # Validate probe_type
    if probe_type not in PROBE_URLS:
        logger.error("Invalid probe type: %s. Must be one of %s", probe_type, list(PROBE_URLS))
        sys.exit(1)

    # Get pod IP from environment
    pod_ip = os.environ.get('POD_IP')
    if not pod_ip:
        logger.error("POD_IP environment variable not set")
        sys.exit(1)

    config = get_config(role)
    logger.info("config: %s", config)
    if config == -1:
        logger.error("Failed to get config")
        sys.exit(1)

    if role in ENGINE_ROLES:
        role = 'node_manager'

    if role != KV_STORE_ROLE:
        port_key = f'api_config.{API_KEYS[role]}'
    else:
        backend = os.environ.get('KV_STORE_BACKEND', '')
        if backend and backend != 'memcache':
            logger.info("kv_store backend=%s has no /livez, skip HTTP probe", backend)
            sys.exit(0)
        port_key = API_KEYS[role]

    port = get_val_by_key_path(config, port_key)
    if not isinstance(port, int) or port < 1024 or port > 65535:
        logger.warning("Invalid port in config (%s=%s), using built-in default port", port_key, port)
        port = get_builtin_default_port(role)
        if port == -1:
            logger.error("Failed to get port")
            sys.exit(1)

    url_path = get_probe_url(role, probe_type)
    http_timeout = KV_STORE_HTTP_TIMEOUT if role == KV_STORE_ROLE else TIMEOUT
    logger.info(
        "Executing %s probe for %s at %s%s timeout=%s",
        probe_type,
        role,
        format_address(pod_ip, port),
        url_path,
        http_timeout,
    )
    if role == KV_STORE_ROLE:
        success = probe_kv_store(pod_ip, port, config, probe_type, http_timeout)
    else:
        success = send_http_request(
            pod_ip,
            port,
            url_path,
            config,
            http_timeout,
            require_ready=role == 'coordinator' and probe_type == 'readiness',
        )

    if success:
        logger.info("Service is %s", probe_type)
        sys.exit(0)  # success
    else:
        logger.error("Service is not %s", probe_type)
        sys.exit(1)  # failure


if __name__ == "__main__":
    main()
