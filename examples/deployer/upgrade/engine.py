# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Role-batched upgrades for Prefill and Decode engines."""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from lib import constant as C
from lib.utils import get_config_key, logger, resolve_model_name, resolve_workload_image
from upgrade.kubernetes import (
    EngineWorkload,
    InferServiceSetClient,
    KubectlClient,
    MotorManagementClient,
    inference_service,
)

ROLE_ORDER = (C.ROLE_DECODE, C.ROLE_PREFILL)
_ROLE_LABELS = {C.ROLE_DECODE: "D", C.ROLE_PREFILL: "P"}
_FALLBACK_ROLE = {C.ROLE_DECODE: C.ROLE_PREFILL, C.ROLE_PREFILL: C.ROLE_DECODE}
_DRAIN_STABLE_POLLS = 3
_INSTANCE_READY_TIMEOUT = 1200


class RoleRollbackError(RuntimeError):
    """The current role could not be restored. Leave the serving role in place."""


def _pd_fallback_conflicts(config: dict) -> list[str]:
    conflicts = []
    for role in (C.ROLE_PREFILL, C.ROLE_DECODE):
        section = config.get(get_config_key(role)) or {}
        engine = {key.replace("-", "_"): value for key, value in (section.get("engine_config") or {}).items()}
        pp_key = "pp_size" if section.get("engine_type") == "sglang" else "pipeline_parallel_size"
        pp_size = engine.get(pp_key)
        if pp_size is None:
            model = section.get("model_config") or {}
            legacy = model.get("parallel_config", model.get("parallel-config")) or {}
            pp_size = legacy.get("pp_size", legacy.get("pp-size", 1))
        if int(pp_size) > 1:
            conflicts.append(f"{role} pp_size={pp_size}")
        if role == C.ROLE_DECODE:
            additional = engine.get("additional_config") or {}
            if isinstance(additional, str):
                additional = json.loads(additional)
            if isinstance(additional, dict):
                scheduler = additional.get("scheduler_config", additional.get("scheduler-config"))
                for options in (additional, scheduler):
                    if (
                        isinstance(options, dict)
                        and str(options.get("recompute_scheduler_enable", options.get("recompute-scheduler-enable")))
                        .strip()
                        .lower()
                        == "true"
                    ):
                        conflicts.append("decode recompute_scheduler_enable=true")
                        break
    return conflicts


def validate_topology(instances: list[dict[str, Any]]) -> None:
    """Require healthy P and D roles before starting a role-batched upgrade."""
    available: dict[str, int] = {}
    for instance in instances:
        role = str(instance.get("role", ""))
        if role in ROLE_ORDER and (instance.get("pool") != "available" or instance.get("status") != "active"):
            raise RuntimeError(
                f"Instance {instance.get('job_name', instance.get('id'))} is not ACTIVE and available. "
                "Restore cluster health before upgrading."
            )
        if instance.get("pool") == "available" and instance.get("status") == "active":
            available[role] = available.get(role, 0) + 1

    if not available.get(C.ROLE_PREFILL, 0) or not available.get(C.ROLE_DECODE, 0):
        raise RuntimeError("Both P and D must have an available instance before upgrading.")


class EngineUpgrade:
    """Prepare, replace, verify, and restore P/D role batches."""

    def __init__(
        self,
        kube: KubectlClient,
        management: MotorManagementClient,
        target_config: dict[str, Any],
        drain_timeout: float,
        progress: Callable[[str, int], None],
        begin_rollback: Callable[[], None],
    ) -> None:
        self.kube = kube
        self.management = management
        self.target_config = target_config
        self.drain_timeout = drain_timeout
        self._update_progress = progress
        self._begin_rollback = begin_rollback

    def instances(self) -> list[dict[str, Any]]:
        instances = [item for item in self.management.list_instances() if item.get("role") in ROLE_ORDER]
        self._validate_instance_counts(instances)
        validate_topology(instances)
        return instances

    def upgrade_role(self, role: str, image: str) -> dict[str, EngineWorkload]:
        instances = sorted(
            (item for item in self.instances() if item["role"] == role), key=lambda item: int(item["id"])
        )
        return self._upgrade_role(role, instances, image)

    def verify_original_images(self, original: dict[str, EngineWorkload]) -> None:
        active = {
            str(item["job_name"]): item
            for item in self.management.list_instances()
            if item.get("pool") == "available" and item.get("status") == "active"
        }
        for job_name, workload in original.items():
            if job_name not in active:
                raise RuntimeError(f"Instance {job_name} is not active after rollback")
            current = self.kube.discover_workload(active[job_name])
            if current.image != workload.image or any(image != workload.image for image in current.pod_images):
                raise RuntimeError(f"Instance {job_name} has not returned to image {workload.image}")

    def prepare(self, instances: list[dict[str, Any]]) -> dict[str, EngineWorkload]:
        """Record the original workloads and validate changed roles before upgrading."""
        workloads_by_job = {str(instance["job_name"]): self.kube.discover_workload(instance) for instance in instances}
        all_workloads = list(workloads_by_job.values())
        if isinstance(self.kube, InferServiceSetClient):
            self.kube.validate_inventory(all_workloads)
        for role in ROLE_ORDER:
            current_image = self._validate_role_images(
                role, [workloads_by_job[str(item["job_name"])] for item in instances if item.get("role") == role]
            )
            target_image = resolve_workload_image(self.target_config, self.target_config.get(get_config_key(role)))
            if current_image != target_image:
                self._verify_fallback_engine(_FALLBACK_ROLE[role], instances)
        return workloads_by_job

    @staticmethod
    def _validate_role_images(role: str, workloads: list[EngineWorkload]) -> str:
        images = {image for workload in workloads for image in (workload.image, *workload.pod_images)}
        if len(images) != 1 or "" in images:
            raise RuntimeError(
                f"Role {_ROLE_LABELS[role]} has inconsistent or missing Pod and workload images: {sorted(images)}"
            )
        return next(iter(images))

    def _validate_instance_counts(self, instances: list[dict[str, Any]]) -> None:
        deploy_config = self.target_config.get(C.MOTOR_DEPLOY_CONFIG, {})
        for role, key in (
            (C.ROLE_PREFILL, C.P_INSTANCES_NUM),
            (C.ROLE_DECODE, C.D_INSTANCES_NUM),
        ):
            expected = int(deploy_config.get(key, 0))
            actual = sum(1 for item in instances if item.get("role") == role)
            if actual != expected:
                raise RuntimeError(
                    f"Role {_ROLE_LABELS[role]} has {actual} registered instances but requires {expected}. "
                    "Restore the instances before retrying."
                )

    def _upgrade_role(
        self,
        role: str,
        instances: list[dict[str, Any]],
        image: str,
    ) -> dict[str, EngineWorkload]:
        workloads = {str(item["job_name"]): self.kube.discover_workload(item) for item in instances}
        label = _ROLE_LABELS[role]
        if self._validate_role_images(role, list(workloads.values())) == image:
            logger.info(
                "All role %s instances already use the target image. Skipping the role.",
                _ROLE_LABELS[role],
            )
            self._update_progress(f"{label}: already on target image", 4)
            return {}

        fallback_role = _FALLBACK_ROLE[role]
        self._verify_fallback_engine(fallback_role)
        logger.info(
            "Draining all role %s instances while role %s serves inference independently.",
            _ROLE_LABELS[role],
            _ROLE_LABELS[fallback_role],
        )
        quiesced_ids: set[int] = set()
        started_jobs: set[str] = set()
        old_pods: dict[str, set[str]] = {}
        try:
            self._update_progress(f"{label}: quiescing instances")
            self._quiesce_and_drain(role, instances, quiesced_ids)

            self._update_progress(f"{label}: rebuilding Pods", 1)
            logger.info(
                "Starting in-place replacements for all role %s instances.",
                _ROLE_LABELS[role],
            )
            for instance in instances:
                job_name = str(instance["job_name"])
                old_pods[job_name] = self.kube.pod_uids(workloads[job_name])
                started_jobs.add(job_name)
                self.kube.start_replace(workloads[job_name], image)
            ready_deadline = time.monotonic() + _INSTANCE_READY_TIMEOUT
            self._finish_replacements(
                workloads, old_pods, {item["job_name"]: {int(item["id"])} for item in instances}, ready_deadline
            )
            self._update_progress(f"{label}: waiting for instances to serve", 1)
            self._wait_role_available(
                [str(item["job_name"]) for item in instances],
                image,
                deadline=ready_deadline,
            )
            self._verify_serving_view(set(ROLE_ORDER), deadline=ready_deadline)
        except (Exception, KeyboardInterrupt):
            self._begin_rollback()
            self._update_progress(f"{label}: rolling back")
            try:
                self._rollback_role(instances, workloads, quiesced_ids, started_jobs, old_pods)
                self._verify_serving_view(set(ROLE_ORDER))
            except (Exception, KeyboardInterrupt) as error:
                raise RoleRollbackError(
                    f"Role {label} recovery failed. Stopping rollback to preserve the serving role: {error}"
                ) from error
            raise
        logger.info(
            "All role %s instances are serving with target image %s.",
            _ROLE_LABELS[role],
            image,
        )
        self._update_progress(f"{label}: complete", 1)
        return workloads

    def _quiesce_and_drain(self, role: str, instances: list[dict[str, Any]], attempted_ids: set[int]) -> None:
        for instance in instances:
            instance_id = int(instance["id"])
            attempted_ids.add(instance_id)
            self.management.quiesce(instance_id, self.drain_timeout)
        serving_roles = {_FALLBACK_ROLE[role]}
        self._verify_serving_view(serving_roles, forbidden_role=role)
        self._update_progress(f"{_ROLE_LABELS[role]}: draining requests", 1)
        self._wait_role_drained(instances)
        self._verify_serving_view(serving_roles, forbidden_role=role, probe=False)

    def _inference_model(self) -> str:
        model = resolve_model_name(self.target_config.get(C.MOTOR_ENGINE_PREFILL_CONFIG, {}), default="")
        if not model:
            raise RuntimeError("Rolling upgrade inference verification requires a configured model.")
        return model

    def _verify_fallback_engine(self, role: str, instances: list[dict[str, Any]] | None = None) -> None:
        coordinator = self.target_config.get(C.MOTOR_COORDINATOR_CONFIG, {})
        scheduler = coordinator.get("scheduler_config", {})
        if not scheduler.get("enable_pd_separation_fallback_to_hybrid", True):
            raise RuntimeError("Coordinator P/D co-location fallback is disabled.")
        conflicts = _pd_fallback_conflicts(self.target_config)
        if conflicts:
            raise RuntimeError(f"Coordinator P/D co-location fallback is disabled by {', '.join(conflicts)}.")
        if not any(
            instance.get("role") == role
            and instance.get("pool") == "available"
            and instance.get("status") == "active"
            and (role != C.ROLE_DECODE or "decode_colocation" in (instance.get("dispatch_capabilities") or []))
            for instance in (self.management.list_instances() if instances is None else instances)
        ):
            raise RuntimeError(f"No role {_ROLE_LABELS[role]} engine is available for mixed inference.")

    def _inference_service(self) -> str:
        return inference_service(self.kube, self.target_config)

    def _verify_serving_view(
        self,
        expected: set[str],
        *,
        forbidden_role: str | None = None,
        deadline: float | None = None,
        probe: bool = True,
    ) -> None:
        service = self._inference_service()
        model = self._inference_model()
        if deadline is None:
            deadline = time.monotonic() + (self.drain_timeout if forbidden_role else _INSTANCE_READY_TIMEOUT)
        last_error = None
        while time.monotonic() < deadline:
            try:
                targets = self.kube.serving_coordinators(service)
                if not targets:
                    raise RuntimeError("Inference Service has no ready Coordinator endpoints.")
                for pod, _ in targets:
                    response = self.kube.management_request(pod, "coordinator", "GET", "/instances", None)
                    available = [item for item in response["instances"] if item.get("pool") == "available"]
                    roles = {item["role"] for item in available}
                    active = {item["role"] for item in available if item.get("status") == "active"}
                    if not expected.issubset(active) or forbidden_role in roles:
                        raise RuntimeError(f"Coordinator {pod} has not applied the expected routing view.")
                    if expected == set(ROLE_ORDER):
                        self._validate_instance_counts(available)
                        validate_topology(available)
                if (
                    not probe or self.kube.probe_coordinator(targets[0][0], model, service)
                ) and time.monotonic() < deadline:
                    return
            except RuntimeError as error:
                last_error = error
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        raise TimeoutError(f"Inference Service did not verify routing for roles {sorted(expected)}.") from last_error

    def restore_role(self, workloads: dict[str, EngineWorkload]) -> None:
        """Restore a completed role to its original images."""
        instances = [item for item in self.management.list_instances() if item["job_name"] in workloads]
        self._rollback_role(instances, workloads, {int(item["id"]) for item in instances}, set(workloads), {})

    def _rollback_role(
        self,
        instances: list[dict[str, Any]],
        workloads: dict[str, EngineWorkload],
        quiesced_ids: set[int],
        started_jobs: set[str],
        old_pods: dict[str, set[str]],
    ) -> None:
        """Restore changed images and resume instances which were only quiesced."""
        original = {item["job_name"]: int(item["id"]) for item in instances}
        current = {item["job_name"]: item for item in self.management.list_instances()}
        restoring = {}
        for job, workload in workloads.items():
            old_id = original.get(job)
            replacement = current.get(job)
            if job not in started_jobs or (
                workload.kind == "Deployment" and self.kube.workload_image(workload) == workload.image
            ):
                if old_id in quiesced_ids and (replacement is None or int(replacement["id"]) == old_id):
                    self.management.resume(old_id)
                continue
            ids = {old_id} if old_id is not None else set()
            if replacement is not None:
                new_id = int(replacement["id"])
                ids.add(new_id)
                if replacement.get("pool") == "available":
                    self.management.quiesce(new_id, self.drain_timeout)
            old_pods.setdefault(job, set()).update(self.kube.pod_uids(workload))
            self.kube.start_replace(workload, workload.image)
            restoring[job] = ids
        deadline = time.monotonic() + _INSTANCE_READY_TIMEOUT
        self._finish_replacements(workloads, old_pods, restoring, deadline)
        self._wait_role_available(list(workloads), "original image", deadline=deadline)

    def _finish_replacements(
        self,
        workloads: dict[str, EngineWorkload],
        old_pods: dict[str, set[str]],
        registrations: dict[str, set[int]],
        deadline: float,
    ) -> None:
        for job, ids in registrations.items():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("P/D replacement timed out")
            self.kube.wait_pods_removed(old_pods[job], remaining)
            for instance_id in ids:
                self.management.release(instance_id, job)
        for job in registrations:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("P/D replacement timed out")
            self.kube.wait_replaced(workloads[job], remaining)

    def _wait_role_drained(self, instances: list[dict[str, Any]]) -> None:
        pending = {int(item["id"]) for item in instances}
        stable_polls = {instance_id: 0 for instance_id in pending}
        deadline = time.monotonic() + self.drain_timeout
        while time.monotonic() < deadline:
            for instance_id in tuple(pending):
                if time.monotonic() >= deadline:
                    break
                try:
                    status = self.management.drain_status(instance_id, deadline=deadline)
                except RuntimeError as error:
                    stable_polls[instance_id] = 0
                    logger.warning(
                        "Drain metrics are temporarily unavailable for instance %d; retrying: %s",
                        instance_id,
                        error,
                    )
                    continue
                if self._is_drained(status):
                    stable_polls[instance_id] += 1
                    if stable_polls[instance_id] >= _DRAIN_STABLE_POLLS:
                        pending.remove(instance_id)
                else:
                    stable_polls[instance_id] = 0
            if not pending:
                return
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(1, remaining))
        logger.warning(
            "Instances %s did not drain within %g seconds; continuing with replacement.",
            sorted(pending),
            self.drain_timeout,
        )

    @staticmethod
    def _is_drained(status: dict[str, Any]) -> bool:
        return (
            status.get("pool") == "paused"
            and status.get("metrics_available") is True
            and status.get("request_count") == 0
            and status.get("drained") is True
        )

    def _wait_role_available(
        self,
        job_names: list[str],
        image: str,
        *,
        deadline: float | None = None,
    ) -> None:
        pending = set(job_names)
        if deadline is None:
            deadline = time.monotonic() + _INSTANCE_READY_TIMEOUT
        while time.monotonic() < deadline:
            instances = self.management.list_instances()
            for instance in instances:
                job_name = str(instance.get("job_name", ""))
                if job_name in pending and instance.get("pool") == "available" and instance.get("status") == "active":
                    pending.remove(job_name)
            if not pending:
                return
            time.sleep(1)
        raise TimeoutError(
            f"Instances {sorted(pending)} did not become ACTIVE with {image} within {_INSTANCE_READY_TIMEOUT} seconds"
        )
