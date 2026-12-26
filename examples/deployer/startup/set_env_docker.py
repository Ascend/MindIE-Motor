# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
import logging
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.constant import ENV_ENGINE_TYPE, ENV_MODEL_NAME, ENV_NORTH_PLATFORM, ENV_SERVICE_ID
from lib.docker_utils import get_json_by_path, read_json, update_shell_safely
from lib.runtime_env import model_engine_section, resolve_model_name


MOTOR_COMMON_ENV = "motor_common_env"
ENGINE_TYPE = ENV_ENGINE_TYPE
NORTH_PLATFORM = ENV_NORTH_PLATFORM
MODEL_NAME = ENV_MODEL_NAME
SERVICE_ID = ENV_SERVICE_ID


logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def set_env_docker(configmap_path):
    user_config = read_json(os.path.join(configmap_path, "user_config.json"))
    env_config = read_json(os.path.join(configmap_path, "env.json"))
    common_shell_path = os.path.join(configmap_path, "common.sh")
    single_container_shell_path = os.path.join(configmap_path, "all_combine_in_single_container.sh")
    controller_shell_path = os.path.join(configmap_path, "controller.sh")
    coordinator_shell_path = os.path.join(configmap_path, "coordinator.sh")
    engine_shell_path = os.path.join(configmap_path, "engine.sh")
    kv_cache_store_shell_path = os.path.join(configmap_path, "kv_cache_store.sh")
    kv_conductor_shell_path = os.path.join(configmap_path, "kv_conductor.sh")
    mf_store_shell_path = os.path.join(configmap_path, "mf_store.sh")

    deploy_mode = get_json_by_path(user_config, "motor_deploy_config.deploy_mode")

    engine_section = model_engine_section(user_config)

    engine_type = get_json_by_path(engine_section, "engine_type", "Unknown")
    model_name = resolve_model_name(engine_section)
    north_platform = get_json_by_path(user_config, "north_config.name")

    if MOTOR_COMMON_ENV not in env_config:
        env_config[MOTOR_COMMON_ENV] = {}

    env_config[MOTOR_COMMON_ENV][ENGINE_TYPE] = engine_type
    logger.info(f"Set {ENGINE_TYPE} environment variable to: {engine_type}")

    env_config[MOTOR_COMMON_ENV][MODEL_NAME] = model_name
    logger.info(f"Set {MODEL_NAME} environment variable to: {model_name}")

    env_config[MOTOR_COMMON_ENV][NORTH_PLATFORM] = north_platform
    logger.info(f"Set {NORTH_PLATFORM} environment variable to: {north_platform}")

    service_id = (
        f"{get_json_by_path(user_config, 'motor_deploy_config.job_id')}_"
        f"{datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d%H%M%S')}"
    )
    env_config[MOTOR_COMMON_ENV][SERVICE_ID] = service_id
    logger.info(f"Set {SERVICE_ID} environment variable to: {service_id}")

    update_shell_safely(common_shell_path, env_config, MOTOR_COMMON_ENV, "set_common_env")

    union_env_key = "motor_engine_union_env"
    if union_env_key not in env_config:
        env_config[union_env_key] = dict(env_config.get("motor_engine_prefill_env", {}))

    update_shell_safely(mf_store_shell_path, env_config, "motor_mf_store_env", "set_mf_store_env")

    if deploy_mode == "single_container":
        update_shell_safely(single_container_shell_path, env_config, "motor_controller_env", "set_controller_env")
        update_shell_safely(single_container_shell_path, env_config, "motor_coordinator_env", "set_coordinator_env")
        update_shell_safely(single_container_shell_path, env_config, "motor_engine_encode_env", "set_encode_env")
        update_shell_safely(single_container_shell_path, env_config, "motor_engine_prefill_env", "set_prefill_env")
        update_shell_safely(single_container_shell_path, env_config, "motor_engine_decode_env", "set_decode_env")
        update_shell_safely(single_container_shell_path, env_config, union_env_key, "set_union_env")
        update_shell_safely(single_container_shell_path, env_config, "motor_kv_cache_store_env", "set_kv_store_env")
        update_shell_safely(single_container_shell_path, env_config, "motor_kv_conductor_env", "set_kv_conductor_env")
    else:
        update_shell_safely(controller_shell_path, env_config, "motor_controller_env", "set_controller_env")
        update_shell_safely(coordinator_shell_path, env_config, "motor_coordinator_env", "set_coordinator_env")
        update_shell_safely(engine_shell_path, env_config, "motor_engine_encode_env", "set_encode_env")
        update_shell_safely(engine_shell_path, env_config, "motor_engine_prefill_env", "set_prefill_env")
        update_shell_safely(engine_shell_path, env_config, "motor_engine_decode_env", "set_decode_env")
        update_shell_safely(engine_shell_path, env_config, union_env_key, "set_union_env")
        update_shell_safely(kv_cache_store_shell_path, env_config, "motor_kv_cache_store_env", "set_kv_store_env")
        update_shell_safely(kv_conductor_shell_path, env_config, "motor_kv_conductor_env", "set_kv_conductor_env")
        combined_shell_path = os.path.join(configmap_path, "coordinator_controller.sh")
        update_shell_safely(combined_shell_path, env_config, "motor_controller_env", "set_controller_env")
        update_shell_safely(combined_shell_path, env_config, "motor_coordinator_env", "set_coordinator_env")
        update_shell_safely(combined_shell_path, env_config, "motor_kv_cache_store_env", "set_kv_store_env")
        update_shell_safely(combined_shell_path, env_config, "motor_kv_conductor_env", "set_kv_conductor_env")


def parse_arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument("--configmap_path", "-c", type=str, help="Path of configmap")
    return parser.parse_args()


def main():
    args = parse_arguments()

    set_env_docker(args.configmap_path)


if __name__ == "__main__":
    main()
