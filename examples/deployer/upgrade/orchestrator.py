# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Component selection and transaction orchestration for rolling upgrades."""

from __future__ import annotations

import json
import signal
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from tqdm import tqdm

from lib import constant as C
from lib.generator.k8s_utils import get_baseline_config_from_configmap
from lib.service_identity import configmap_name
from lib.utils import get_config_key, logger, resolve_workload_image
from upgrade.controller import ControllerUpgrade
from upgrade.coordinator import CoordinatorUpgrade
from upgrade.engine import EngineUpgrade, ROLE_ORDER, RoleRollbackError
from upgrade.kubernetes import InferServiceSetClient, KubectlClient, MotorManagementClient

_ROLLBACK_TIMEOUT = 1800


class _RollbackDeadlineExpired(BaseException):
    """Interrupt rollback even inside best-effort exception handlers."""


def validate_rolling_upgrade_config(current: dict[str, Any], target: dict[str, Any]) -> None:
    """Reject topology changes; scaling and rolling upgrades are separate operations."""
    target_deploy = target.get(C.MOTOR_DEPLOY_CONFIG, {})
    if not target_deploy.get(C.CONFIG_JOB_ID):
        raise ValueError(f"Missing {C.MOTOR_DEPLOY_CONFIG}.{C.CONFIG_JOB_ID}")
    deploy_mode = target_deploy.get(C.DEPLOY_MODE_CONFIG_KEY, C.DEPLOY_MODE_INFER_SERVICE_SET)
    if deploy_mode not in (C.DEPLOY_MODE_MULTI_DEPLOYMENT_YAML, C.DEPLOY_MODE_INFER_SERVICE_SET):
        raise ValueError("--rolling-upgrade supports multi_deployment and infer_service_set modes.")

    if int(target_deploy.get(C.HYBRID_INSTANCES_NUM, 0)) or int(target_deploy.get(C.E_INSTANCES_NUM, 0)):
        raise ValueError("Role-batched rolling upgrade requires a disaggregated P/D deployment.")
    if int(target_deploy.get(C.P_INSTANCES_NUM, 0)) < 1 or int(target_deploy.get(C.D_INSTANCES_NUM, 0)) < 1:
        raise ValueError("Role-batched rolling upgrade requires at least one P instance and one D instance.")

    image_sections = (
        C.MOTOR_DEPLOY_CONFIG,
        C.MOTOR_CONTROLLER_CONFIG,
        C.MOTOR_COORDINATOR_CONFIG,
        C.MOTOR_ENGINE_PREFILL_CONFIG,
        C.MOTOR_ENGINE_DECODE_CONFIG,
        C.MOTOR_ENGINE_ENCODE_CONFIG,
        C.MOTOR_ENGINE_UNION_CONFIG,
    )

    def without_images(config: dict[str, Any]) -> dict[str, Any]:
        normalized = deepcopy(config)
        normalized.setdefault(C.MOTOR_DEPLOY_CONFIG, {}).setdefault(
            C.DEPLOY_MODE_CONFIG_KEY,
            C.DEPLOY_MODE_INFER_SERVICE_SET,
        )
        for section in image_sections:
            section_config = normalized.get(section)
            if not isinstance(section_config, dict):
                continue
            section_config.pop(C.IMAGE_NAME, None)
            if not section_config and section != C.MOTOR_DEPLOY_CONFIG:
                normalized.pop(section, None)
        return normalized

    current_without_images = without_images(current)
    target_without_images = without_images(target)
    if current_without_images != target_without_images:
        raise ValueError(
            "Rolling upgrade only changes images. Use --update_instance_num or --update_config for other settings."
        )


def select_upgrade_config(current: dict, target: dict, component: str) -> dict:
    """Keep unselected component images and deployment defaults from the baseline."""
    validate_rolling_upgrade_config(current, target)
    if component == "all":
        return target
    sections = {
        "controller": (C.MOTOR_CONTROLLER_CONFIG,),
        "coordinator": (C.MOTOR_COORDINATOR_CONFIG,),
        "engine": (C.MOTOR_ENGINE_PREFILL_CONFIG, C.MOTOR_ENGINE_DECODE_CONFIG),
    }
    selected = deepcopy(current)
    for section in sections[component]:
        image = resolve_workload_image(target, target.get(section))
        if image != resolve_workload_image(current, current.get(section)):
            selected.setdefault(section, {})[C.IMAGE_NAME] = image
    return selected


class RollingUpgradeOrchestrator:
    """Upgrade Controller, Coordinator, and then each P/D role in turn."""

    def __init__(
        self,
        kube: KubectlClient,
        management: MotorManagementClient,
        target_config: dict[str, Any],
        drain_timeout: float,
        progress: tqdm | None = None,
    ) -> None:
        self.kube = kube
        self.target_config = target_config
        self.progress = progress
        self._arm_rollback_deadline: Callable[[], None] | None = None
        self.engine = EngineUpgrade(
            kube, management, target_config, drain_timeout, self._update_progress, self._begin_rollback
        )

    def _begin_rollback(self) -> None:
        if self._arm_rollback_deadline is not None:
            arm = self._arm_rollback_deadline
            self._arm_rollback_deadline = None
            arm()

    def _update_progress(self, stage: str, completed: int = 0) -> None:
        if self.progress is not None:
            self.progress.set_description_str(f"Rolling upgrade: {stage}", refresh=False)
            self.progress.update(completed)
            self.progress.refresh()

    def run(
        self,
        save_target: Callable[[], None] | None = None,
        controller_image: str | None = None,
        coordinator_image: str | None = None,
        save_completed: Callable[[dict[str, str]], None] | None = None,
        *,
        upgrade_engines: bool = True,
    ) -> None:
        self._update_progress("prechecks")
        instances = self.engine.instances()
        expected_jobs = {str(item["job_name"]) for item in instances}
        controller = (
            ControllerUpgrade(self.kube, self.engine.management, controller_image) if controller_image else None
        )
        coordinator = self._prepare_coordinator(coordinator_image)
        original = self.engine.prepare(instances) if upgrade_engines else {}
        self._update_progress("prechecks complete", 1)

        completed_images: dict[str, str] = {}
        completed_roles = []

        def record(section: str, image: str) -> None:
            completed_images[section] = image
            if save_completed is not None:
                save_completed(completed_images)

        active_component = C.MOTOR_CONTROLLER_CONFIG
        try:
            if controller is not None and controller.run(self._update_progress, expected_jobs):
                record(C.MOTOR_CONTROLLER_CONFIG, controller.image)
            active_component = C.MOTOR_COORDINATOR_CONFIG
            if coordinator is not None:
                coordinator.run(self._update_progress, expected_jobs)
                record(C.MOTOR_COORDINATOR_CONFIG, coordinator.image)
                logger.info(
                    "Coordinator upgrade completed. Coordinator is serving inference on image %s.", coordinator.image
                )
                self._update_progress("Coordinator recovered", 1)
            active_component = "engine"
            if upgrade_engines:
                for role in ROLE_ORDER:
                    section = get_config_key(role)
                    image = resolve_workload_image(self.target_config, self.target_config.get(section))
                    originals = self.engine.upgrade_role(role, image)
                    if originals:
                        completed_roles.append((role, originals))
                        record(section, image)
        except RoleRollbackError:
            raise
        except (Exception, KeyboardInterrupt):
            self._begin_rollback()
            try:
                if active_component == "engine":
                    for role, workloads in reversed(completed_roles):
                        self.engine.restore_role(workloads)
                        completed_images.pop(get_config_key(role))
                    self.engine.verify_original_images(original)
                elif active_component == C.MOTOR_COORDINATOR_CONFIG:
                    if coordinator is not None and coordinator.mutated:
                        coordinator.rollback(self._update_progress, expected_jobs)
                    completed_images.pop(active_component, None)
                else:
                    if controller is not None and controller.mutated:
                        controller.rollback(self._update_progress, expected_jobs)
                    completed_images.pop(active_component, None)
                if save_completed is not None:
                    save_completed(completed_images)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception(
                    "Rollback stopped. Reconcile serving workload images and the ConfigMap before retrying."
                )
            raise
        if save_target is not None:
            save_target()
        self._update_progress("complete")
        logger.info("Rolling upgrade completed for all selected components.")

    def _prepare_coordinator(self, image: str | None) -> CoordinatorUpgrade | None:
        if image is None:
            return None
        infer = self.kube if isinstance(self.kube, InferServiceSetClient) else None
        candidate = CoordinatorUpgrade(
            self.kube,
            self.target_config,
            image,
            resolve_service=infer.coordinator_service if infer else None,
            sync_image=infer.sync_coordinator_image if infer else None,
        )
        if candidate.precheck():
            return candidate
        logger.info("Coordinator already uses the target image %s. Skipping upgrade.", image)
        self._update_progress("Coordinator already uses the target image", 1)
        return None


def upgrade_from_config(
    user_config: dict, user_config_path: str, component: str, drain_timeout: float, *, show_progress: bool
) -> None:
    """Select component images and persist the deployed configuration as stages complete."""
    namespace = user_config[C.MOTOR_DEPLOY_CONFIG][C.CONFIG_JOB_ID]
    baseline = get_baseline_config_from_configmap(namespace)
    if baseline is None:
        raise RuntimeError(f"Motor is not deployed in namespace {namespace}")
    target = select_upgrade_config(baseline, user_config, component)

    def save_config(config: dict) -> None:
        content = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
        KubectlClient(namespace).patch_json(
            f"configmap/{configmap_name()}",
            [{"op": "replace", "path": "/data/user_config.json", "value": content}],
        )

    def save_completed(images: dict[str, str]) -> None:
        config = {
            **baseline,
            **{section: {**baseline.get(section, {}), C.IMAGE_NAME: image} for section, image in images.items()},
        }
        save_config(config)

    rolling_upgrade(
        target,
        drain_timeout,
        save_target=lambda: save_config(target),
        save_completed=save_completed,
        show_progress=show_progress,
        controller_image=resolve_workload_image(target, target.get(C.MOTOR_CONTROLLER_CONFIG))
        if component in ("all", "controller")
        else None,
        coordinator_image=resolve_workload_image(target, target.get(C.MOTOR_COORDINATOR_CONFIG))
        if component in ("all", "coordinator")
        else None,
        config_dir=Path(user_config_path).resolve().parent,
        upgrade_engines=component in ("all", "engine"),
    )


def rolling_upgrade(
    user_config: dict[str, Any],
    drain_timeout: float,
    save_target: Callable[[], None] | None = None,
    show_progress: bool = True,
    controller_image: str | None = None,
    coordinator_image: str | None = None,
    save_completed: Callable[[dict[str, str]], None] | None = None,
    config_dir: str | Path | None = None,
    *,
    upgrade_engines: bool = True,
) -> None:
    """Public deployer entry point."""
    namespace = str(user_config[C.MOTOR_DEPLOY_CONFIG][C.CONFIG_JOB_ID])
    mode = user_config[C.MOTOR_DEPLOY_CONFIG].get(C.DEPLOY_MODE_CONFIG_KEY, C.DEPLOY_MODE_INFER_SERVICE_SET)
    if mode == C.DEPLOY_MODE_INFER_SERVICE_SET:
        kube = InferServiceSetClient(namespace, user_config, config_dir)
    else:
        kube = KubectlClient(namespace, user_config, config_dir)
    management = MotorManagementClient(kube)
    total = (
        1
        + 4 * len(ROLE_ORDER) * int(upgrade_engines)
        + int(controller_image is not None)
        + int(coordinator_image is not None)
    )
    with tqdm(total=total, unit="stage", disable=None if show_progress else True) as progress:
        orchestrator = RollingUpgradeOrchestrator(kube, management, user_config, drain_timeout, progress=progress)

        def expire_rollback(_signum: int, _frame: Any) -> None:
            raise _RollbackDeadlineExpired

        previous_handler = signal.signal(signal.SIGALRM, expire_rollback)
        orchestrator._arm_rollback_deadline = lambda: signal.alarm(_ROLLBACK_TIMEOUT)
        try:
            orchestrator.run(
                save_target=save_target,
                controller_image=controller_image,
                coordinator_image=coordinator_image,
                save_completed=save_completed,
                upgrade_engines=upgrade_engines,
            )
        except _RollbackDeadlineExpired:
            progress.set_description_str("Rolling upgrade: rollback timed out")
            raise TimeoutError(
                f"Rollback did not complete within {_ROLLBACK_TIMEOUT} seconds. "
                "Check instance availability, workload images, and the ConfigMap before retrying."
            ) from None
        except (Exception, KeyboardInterrupt):
            progress.set_description_str("Rolling upgrade: failed")
            raise
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous_handler)
