# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import threading
import time
from typing import Any

import msgspec
import requests

from motor.common.logger import get_logger
from motor.common.resources.instance import Instance, Endpoint, PDRole
from motor.common.http.http_client import SafeHTTPSClient
from motor.common.utils.env import Env
from motor.common.utils.net import format_address, format_host
from motor.config.coordinator import CoordinatorConfig
from motor.coordinator.models.cache_identity import CacheIdentity


TENANT_ID = "default"
logger = get_logger(__name__)
# Roles whose KV events should be registered with the conductor.
# Register P, D, and U uniformly so shared L2 DRAM / Disk pools (both centralized
# Mooncake/Memcache and per-node YuanRong LocalService) resolve Decode-hosted
# blocks via hbm_ip_index, capture Decode-generated offloads, and remain ready
# for Decode-side HBM affinity matching.
_KVA_ROLES = frozenset({PDRole.ROLE_P, PDRole.ROLE_D, PDRole.ROLE_U})

# Canonical store_backend names. Input config is matched case-insensitively
# (same as kv-conductor's StoreBackend::parse).
_STORE_BACKEND_NAMES = ("Mooncake", "Memcache", "YuanRong")

# Content-Type for MessagePack query bodies / responses.
MSGPACK_CONTENT_TYPE = "application/msgpack"
IDENTITY_PROTOCOL_HEADER = "X-KV-Identity-Protocol"


def encode_query_msgpack(query_data: dict[str, Any]) -> bytes:
    """Encode a /query request dict into MessagePack (msgspec).

    Mirrors the kv-conductor's `QueryRequest` serde fields
    (model / block_size / token_ids / tenant_id). Shared with the
    end-to-end benchmark and tests so the wire codec has one implementation.
    """
    return msgspec.msgpack.encode(query_data)


def decode_query_response_msgpack(payload: bytes) -> dict[str, Any]:
    """Decode a /query MessagePack response into the same dict shape the
    JSON path produces (tenant → instance → {longest_matched, DP, ...}).
    """
    return msgspec.msgpack.decode(payload)


def _conductor_engine_label(instance: Instance) -> str:
    """Return the conductor instance-id engine prefix.

    Only SGLang uses a distinct label. vLLM, missing, and unknown types keep
    the historical ``vllm`` prefix so existing registrations stay unchanged.
    """
    raw = getattr(instance, "engine_type", None)
    if isinstance(raw, str) and raw.strip().lower() == "sglang":
        return "sglang"
    return "vllm"


def conductor_instance_id(instance: Instance) -> str:
    """Return the Conductor tenant key for a KVA-eligible instance."""
    engine = _conductor_engine_label(instance)
    if instance.role == PDRole.ROLE_U:
        return f"{engine}-union-{instance.id}"
    if instance.role == PDRole.ROLE_D:
        return f"{engine}-decode-{instance.id}"
    return f"{engine}-prefill-{instance.id}"


class ConductorApiClient:
    coordinator_config = CoordinatorConfig.from_json()

    # Guards shared class-level registration caches mutated across the Mgmt
    # asyncio event loop (register/unregister) and the periodic re-register
    # background executor thread. Never held across network I/O.
    _state_lock: threading.RLock = threading.RLock()
    # Pool registration is once-per-cluster; HBM DP registrations are per-instance.
    _pool_registered: bool = False
    # YuanRong CPU/Disk PUB is per node (not per DP). Keyed by "ip\\0model".
    _yuanrong_nodes_registered: set[str] = set()
    # DPs still accounted for by each node pool, keyed like above.  The pool is
    # unregistered only once the last DP on the node goes away.
    _yuanrong_node_refs: dict[str, set[tuple[str, int]]] = {}
    # Active Prefill/Union resolved NPU ZMQ URLs -> owning (conductor_id, rank).
    # Prevents co-located legacy Decode (without explicit kv_events_port) from
    # subscribing to Prefill's ZMQ PUB/replay ports on a shared container IP.
    _active_pu_npu_urls: dict[str, set[tuple[str, int]]] = {}
    # Active legacy Decode (kv_events_port is None) endpoints keyed by resolved
    # npu_url so co-located Prefill arriving later can evict a colliding Decode.
    _active_legacy_decode_npu_urls: dict[str, dict[tuple[str, int], tuple[Instance, Endpoint, int]]] = {}

    # ── Config ────────────────────────────────────────────────────────

    @classmethod
    def _kv_reg(cls):
        """Unified KV event config (conductor addr + registration patterns)."""
        return cls.coordinator_config.scheduler_config.kv_conductor_config

    @classmethod
    def _resolve_store_backend(cls) -> str:
        """Return the store_backend in canonical casing (input is case-insensitive)."""
        raw = (cls._kv_reg().store_backend or "").strip()
        if not raw:
            return "Mooncake"
        for canonical in _STORE_BACKEND_NAMES:
            if raw.lower() == canonical.lower():
                return canonical
        return raw

    @classmethod
    def _resolve_backend_mode(cls) -> str:
        """Return ``pool`` (cluster CPU/Disk) or ``per_node`` (YuanRong node CPU/Disk)."""
        sb = cls._resolve_store_backend()
        if sb in ("Mooncake", "Memcache"):
            return "pool"
        if sb in ("YuanRong", ""):
            return "per_node"
        logger.warning("Unknown store_backend=%s, falling back to per_node", sb)
        return "per_node"

    @classmethod
    def register_kv_instance(cls, instances: list[Instance]) -> None:
        """Register all KVA-eligible instance endpoints with the KV conductor."""
        reg = cls._kv_reg()
        if not reg.conductor_service:
            logger.debug("conductor_service is empty; skip KV conductor instance registration")
            return
        kva_instances = [inst for inst in instances if inst.role in _KVA_ROLES]
        if not kva_instances:
            logger.debug("no KVA-eligible instances to register; skip KV conductor registration")
            return
        logger.info("register_kv_instance started.")
        mode = cls._resolve_backend_mode()
        sb = cls._resolve_store_backend()

        if mode == "pool":
            fallback_model = next(
                (inst.model_name for inst in kva_instances if getattr(inst, "model_name", "")),
                "",
            )
            cls._register_pool(reg, sb, fallback_model_name=fallback_model)
        # Register Prefill/Union before Decode so co-located legacy Decode on a
        # shared IP detects Prefill's active NPU ZMQ URL in the same batch.
        ordered_kva = sorted(kva_instances, key=lambda inst: 1 if inst.role == PDRole.ROLE_D else 0)
        for instance in ordered_kva:
            for ep, dp_rank in cls._hbm_event_targets(instance):
                registered = cls._register_hbm_dp(reg, sb, instance, ep, dp_rank)
                if mode == "per_node" and registered is not False:
                    cls._register_yuanrong_node(reg, sb, instance, ep, dp_rank)

    @classmethod
    def unregister_kv_instance(cls, instances: list[Instance]) -> None:
        """Unregister all KVA-eligible instance endpoints from the KV conductor."""
        if not cls._kv_reg().conductor_service:
            logger.debug("conductor_service is empty; skip KV conductor instance unregistration")
            return
        logger.info("unregister_kv_instance started.")
        mode = cls._resolve_backend_mode()
        sb = cls._resolve_store_backend()

        for instance in instances:
            if instance.role not in _KVA_ROLES:
                continue
            for ep, dp_rank in cls._hbm_event_targets(instance):
                cls.unregister_post(instance, ep, dp_rank)
                if mode == "per_node":
                    cls._unregister_yuanrong_node(cls._kv_reg(), sb, instance, ep, dp_rank)

    # ── Pool registration (Mooncake / Memcache) ──────────────────────

    @classmethod
    def _resolve_pool_endpoint(cls, pattern: str) -> str | None:
        """Resolve the centralized pool endpoint, substituting ``*`` with the kv-store domain.

        The ``*`` placeholder cannot be sent to kv-conductor as-is; it is
        replaced with the KVS master service FQDN injected via the
        ``KVS_MASTER_SERVICE`` env (e.g. "tcp://*:5557" →
        "tcp://mindie-motor-kvs-master.mindie.svc.cluster.local:5557").
        """
        if not pattern:
            return None
        if "*" not in pattern:
            return pattern
        host = Env.kvs_master_service
        if not host:
            logger.warning(
                "pool_endpoint %s uses '*' but KVS_MASTER_SERVICE is unset, skipping pool registration",
                pattern,
            )
            return None
        return pattern.replace("*", format_host(host))

    @classmethod
    def _register_pool(cls, reg, store_backend: str, fallback_model_name: str = "") -> None:
        """Register the centralized pool once per cluster (domain name)."""
        with cls._state_lock:
            if cls._pool_registered:
                return
        endpoint = cls._resolve_pool_endpoint(reg.pool_endpoint)
        if not endpoint:
            logger.warning("No pool_endpoint for %s, skipping pool registration", store_backend)
            return

        register_data: dict = {
            "instance_id": f"{store_backend.lower()}-pool",
            "endpoint": endpoint,
            "type": reg.engine_type,
            "store_backend": store_backend,
            "modelname": reg.model_path or fallback_model_name or "default",
            "block_size": reg.block_size,
            "dp_rank": 0,
        }
        if TENANT_ID != "default":
            register_data["tenant_id"] = TENANT_ID

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        try:
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                client.post("/register", register_data)
                with cls._state_lock:
                    cls._pool_registered = True
                logger.info("Pool registered: backend=%s endpoint=%s", store_backend, reg.pool_endpoint)
        except Exception as e:
            logger.error("Pool registration failed for %s: %s", store_backend, e)

    # ── HBM per-DP (Mooncake / Memcache / YuanRong) ─────────────────────────────

    @classmethod
    def _record_pu_npu_url(cls, instance_id: str, rank: int, npu_url: str) -> list[tuple[Instance, Endpoint, int]]:
        """Track a Prefill/Union NPU URL and pop any colliding legacy Decode targets."""
        with cls._state_lock:
            cls._active_pu_npu_urls.setdefault(npu_url, set()).add((instance_id, rank))
            colliding = cls._active_legacy_decode_npu_urls.pop(npu_url, None)
            return list(colliding.values()) if colliding else []

    @classmethod
    def _forget_tracked_npu_url(cls, instance_id: str, rank: int) -> None:
        """Remove a DP from tracked active P/U and legacy Decode URL tables."""
        key = (instance_id, rank)
        with cls._state_lock:
            for url, owners in list(cls._active_pu_npu_urls.items()):
                owners.discard(key)
                if not owners:
                    cls._active_pu_npu_urls.pop(url, None)
            for url, decodes in list(cls._active_legacy_decode_npu_urls.items()):
                decodes.pop(key, None)
                if not decodes:
                    cls._active_legacy_decode_npu_urls.pop(url, None)

    @classmethod
    def _is_colliding_legacy_decode(
        cls,
        instance: "Instance",
        kv_events_port: int | None,
        npu_url: str | None,
    ) -> bool:
        """Return True if a co-located legacy Decode collides with an active P/U NPU URL."""
        if instance.role != PDRole.ROLE_D or kv_events_port is not None or not npu_url:
            return False
        with cls._state_lock:
            return bool(cls._active_pu_npu_urls.get(npu_url))

    @classmethod
    def _finalize_npu_url_tracking(
        cls,
        instance: "Instance",
        endpoint: "Endpoint",
        rank: int,
        kv_events_port: int | None,
        npu_url: str | None,
    ) -> None:
        """Update NPU URL ownership after /register succeeds and evict colliding legacy Decodes.

        Called strictly after ``POST /register`` succeeds so a failed Prefill/Union
        registration never evicts a working legacy Decode or poisons
        ``_active_pu_npu_urls``. All unregister I/O runs outside ``_state_lock``.
        """
        if not npu_url:
            return
        instance_id = conductor_instance_id(instance)
        if instance.role in (PDRole.ROLE_P, PDRole.ROLE_U):
            colliding_decodes = cls._record_pu_npu_url(instance_id, rank, npu_url)
            for dec_inst, dec_ep, dec_rank in colliding_decodes:
                logger.warning(
                    "Evicting co-located legacy Decode %s dp=%d whose fallback npu_url=%s "
                    "collides with newly registered %s dp=%d",
                    conductor_instance_id(dec_inst),
                    dec_rank,
                    npu_url,
                    instance_id,
                    rank,
                )
                cls.unregister_post(dec_inst, dec_ep, dec_rank)
        elif instance.role == PDRole.ROLE_D and kv_events_port is None:
            with cls._state_lock:
                collided = bool(cls._active_pu_npu_urls.get(npu_url))
                if not collided:
                    cls._active_legacy_decode_npu_urls.setdefault(npu_url, {})[(instance_id, rank)] = (
                        instance,
                        endpoint,
                        rank,
                    )
            if collided:
                logger.warning(
                    "Evicting co-located legacy Decode %s dp=%d whose fallback npu_url=%s "
                    "collided with a concurrently registered Prefill/Union endpoint",
                    instance_id,
                    rank,
                    npu_url,
                )
                cls.unregister_post(instance, endpoint, rank)

    @classmethod
    def _collect_pu_npu_owners(cls, reg, kva_instances: list[Instance]) -> dict[str, set[tuple[str, int]]]:
        """Collect resolved NPU ZMQ URLs mapped to Prefill/Union ``(conductor_id, dp_rank)`` owners."""
        pattern = reg.npu_endpoint or reg.xpu_endpoint or reg.endpoint
        if not isinstance(pattern, str) or not pattern:
            return {}
        owners_by_url: dict[str, set[tuple[str, int]]] = {}
        for inst in kva_instances:
            if inst.role not in (PDRole.ROLE_P, PDRole.ROLE_U):
                continue
            instance_id = conductor_instance_id(inst)
            for ep, dp_rank in cls._hbm_event_targets(inst):
                if not isinstance(getattr(ep, "ip", None), str):
                    continue
                valid_port, kv_events_port = cls._try_endpoint_kv_port(inst, ep, dp_rank)
                if not valid_port:
                    continue
                url = cls._resolve_endpoint_url(pattern, ep.ip, dp_rank, kv_events_port)
                if url:
                    owners_by_url.setdefault(url, set()).add((instance_id, dp_rank))
        return owners_by_url

    @classmethod
    def _collect_pu_npu_urls(cls, reg, kva_instances: list[Instance]) -> set[str]:
        """Collect resolved NPU ZMQ URLs owned by Prefill/Union instances in a snapshot."""
        return set(cls._collect_pu_npu_owners(reg, kva_instances))

    @classmethod
    def _reconcile_pu_npu_urls(
        cls,
        pu_owners_by_url: dict[str, set[tuple[str, int]]],
        registered_dps: set[tuple[str, int]],
    ) -> None:
        """Reconcile tracked P/U NPU URLs against the live snapshot and conductor workers.

        Prunes stale owners no longer present on a URL in ``pu_owners_by_url`` (e.g.
        after a concurrent ``DEL`` raced with an in-flight re-register) and backfills
        active P/U DPs already present in ``registered_dps`` (e.g. after a client
        timeout whose ``POST /register`` succeeded on the conductor).
        """
        evict_decodes: list[tuple[Instance, Endpoint, int, str]] = []
        with cls._state_lock:
            for url, owners in list(cls._active_pu_npu_urls.items()):
                owners &= pu_owners_by_url.get(url, set())
                if not owners:
                    cls._active_pu_npu_urls.pop(url, None)
            for url, owners in pu_owners_by_url.items():
                reg_owners = owners & registered_dps
                if reg_owners:
                    cls._active_pu_npu_urls.setdefault(url, set()).update(reg_owners)
                    colliding = cls._active_legacy_decode_npu_urls.pop(url, None)
                    if colliding:
                        for dec_inst, dec_ep, dec_rank in colliding.values():
                            evict_decodes.append((dec_inst, dec_ep, dec_rank, url))
        for dec_inst, dec_ep, dec_rank, url in evict_decodes:
            logger.warning(
                "Evicting co-located legacy Decode %s dp=%d whose fallback npu_url=%s "
                "collides with reconciled Prefill/Union endpoint",
                conductor_instance_id(dec_inst),
                dec_rank,
                url,
            )
            cls.unregister_post(dec_inst, dec_ep, dec_rank)

    @classmethod
    def _register_hbm_dp(
        cls,
        reg,
        store_backend: str,
        instance: "Instance",
        endpoint: "Endpoint",
        dp_rank: int | None = None,
    ) -> bool:
        """Register a single DP's NPU/HBM endpoint (all backends).

        Returns ``False`` when registration is skipped (invalid port or
        co-located legacy Decode colliding with an active Prefill/Union URL).
        """
        rank = endpoint.id if dp_rank is None else dp_rank
        instance_id = conductor_instance_id(instance)
        valid_port, kv_events_port = cls._try_endpoint_kv_port(instance, endpoint, rank)
        if not valid_port:
            return False
        valid_replay_port, kv_replay_port = cls._try_endpoint_kv_port(instance, endpoint, rank, "kv_replay_port")
        npu_url = cls._resolve_endpoint_url(
            reg.npu_endpoint or reg.xpu_endpoint or reg.endpoint,
            endpoint.ip,
            rank,
            kv_events_port,
        )

        # On single-container / co-located P+D deployments sharing one IP, a
        # legacy Decode without explicit kv_events_port falls back to Prefill's
        # exact ZMQ PUB/replay port. Skip duplicate subscription to avoid
        # phantom Decode HBM blocks and 2x ingestion load; Prefill already
        # indexes the shared IP in conductor's hbm_ip_index.
        if cls._is_colliding_legacy_decode(instance, kv_events_port, npu_url):
            logger.warning(
                "Skipping legacy Decode HBM subscription for %s dp=%d: fallback npu_url=%s "
                "collides with active Prefill/Union endpoint on the same IP",
                instance_id,
                rank,
                npu_url,
            )
            return False

        replay_url = (
            cls._resolve_endpoint_url(reg.replay_endpoint, endpoint.ip, rank, kv_replay_port)
            if valid_replay_port
            else None
        )
        register_data: dict = {
            "instance_id": instance_id,
            "type": reg.engine_type,
            "store_backend": store_backend,
            "modelname": instance.model_name,
            "block_size": reg.block_size,
            "dp_rank": rank,
        }
        if npu_url:
            register_data["medium_endpoints"] = {"npu": npu_url}
        if TENANT_ID != "default":
            register_data["tenant_id"] = TENANT_ID
        if replay_url:
            register_data["replay_endpoint"] = replay_url

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        registered = False
        try:
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                client.post("/register", register_data)
                registered = True
                mode = "ZMQ+HTTP" if npu_url else "HTTP-only"
                logger.info(
                    "HBM DP registered (%s): backend=%s instance=%s dp=%d replay=%s",
                    mode,
                    store_backend,
                    instance_id,
                    rank,
                    replay_url or "none",
                )
        except Exception as e:
            logger.error("HBM DP registration failed for %s dp=%d: %s", instance_id, rank, e)
        if registered:
            cls._finalize_npu_url_tracking(instance, endpoint, rank, kv_events_port, npu_url)
        return True

    # ── YuanRong: CPU/Disk per-node ───────────────────────────────────

    @staticmethod
    def _node_pool_key(ip: str, model_name: str) -> str:
        """Dedup key of the per-node CPU/Disk pool registration."""
        return f"{ip}\0{model_name}"

    @classmethod
    def _node_pool_instance_id(cls, store_backend: str, ip: str, model_name: str) -> str:
        """Conductor instance_id of the node pool, mirroring :meth:`_node_pool_key`.

        The model is part of the id because kv-conductor identifies a
        registration by ``(instance_id, dp_rank)`` and tears down every
        subscriber under that key before rebuilding it.  An ip-only id would
        make the second model on a node evict the first model's subscription.
        """
        return f"{store_backend.lower()}-pool-{ip}-{model_name}"

    @staticmethod
    def _split_node_pool_key(node_key: str) -> tuple[str, str]:
        """Inverse of :meth:`_node_pool_key` — returns ``(ip, model_name)``."""
        ip, _, model_name = node_key.partition("\0")
        return ip, model_name

    @classmethod
    def _register_yuanrong_node(
        cls,
        reg,
        store_backend: str,
        instance: "Instance",
        endpoint: "Endpoint",
        dp_rank: int | None = None,
    ) -> None:
        """Register YuanRong CPU/Disk PUB once per (node IP, model).

        Shared by every DP on the node; the node pool is registered by whichever
        DP gets there first.  Whether the conductor actually still holds the
        registration is tracked by :attr:`_yuanrong_nodes_registered`, which
        :meth:`re_register_kv_instances` re-syncs against ``GET /workers``.
        """
        rank = endpoint.id if dp_rank is None else dp_rank
        node_key = cls._node_pool_key(endpoint.ip, instance.model_name)
        # Record the reference before the dedup check so that every DP on the
        # node is accounted for, including the ones that skip the POST below.
        with cls._state_lock:
            cls._yuanrong_node_refs.setdefault(node_key, set()).add((conductor_instance_id(instance), rank))
            if node_key in cls._yuanrong_nodes_registered:
                return

        cpu_url = cls._resolve_endpoint_url(reg.cpu_endpoint, endpoint.ip, 0)
        disk_url = cls._resolve_endpoint_url(reg.disk_endpoint, endpoint.ip, 0)
        fallback = cls._resolve_endpoint_url(reg.endpoint, endpoint.ip, 0)
        medium_endpoints = {
            k: v
            for k, v in {
                "cpu": cpu_url or fallback or "",
                "disk": disk_url or fallback or "",
            }.items()
            if v
        }
        if not medium_endpoints:
            return

        register_data: dict = {
            "instance_id": cls._node_pool_instance_id(store_backend, endpoint.ip, instance.model_name),
            "type": reg.engine_type,
            "store_backend": store_backend,
            "modelname": instance.model_name,
            "block_size": reg.block_size,
            "dp_rank": 0,
            "medium_endpoints": medium_endpoints,
        }
        if TENANT_ID != "default":
            register_data["tenant_id"] = TENANT_ID

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        try:
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                client.post("/register", register_data)
                with cls._state_lock:
                    if cls._yuanrong_node_refs.get(node_key):
                        cls._yuanrong_nodes_registered.add(node_key)
                logger.info(
                    "YuanRong node pool registered: backend=%s ip=%s cpu=%s disk=%s",
                    store_backend,
                    endpoint.ip,
                    medium_endpoints.get("cpu", ""),
                    medium_endpoints.get("disk", ""),
                )
        except Exception as e:
            logger.error("YuanRong node pool registration failed for ip=%s: %s", endpoint.ip, e)

    @classmethod
    def _unregister_yuanrong_node(
        cls,
        reg,
        store_backend: str,
        instance: "Instance",
        endpoint: "Endpoint",
        dp_rank: int | None = None,
    ) -> None:
        """Drop one DP's reference to the node pool, unregistering it when it is the last.

        The CPU/Disk PUB serves the whole node, so a single DP leaving must not
        tear it down.  Without the final unregister the conductor keeps the
        instance and its ZMQ SUB forever (reconnecting against a PUB that no
        longer exists), and ``GET /workers`` keeps advertising a dead pool.
        """
        rank = endpoint.id if dp_rank is None else dp_rank
        node_key = cls._node_pool_key(endpoint.ip, instance.model_name)
        with cls._state_lock:
            refs = cls._yuanrong_node_refs.get(node_key)
            if refs is None:
                return
            refs.discard((conductor_instance_id(instance), rank))
            if refs:
                return
            cls._yuanrong_node_refs.pop(node_key, None)
            if node_key not in cls._yuanrong_nodes_registered:
                return
            # Forget the node before the POST: if the conductor is unreachable the
            # registration is left behind, and keeping the key cached would make a
            # later re-registration of this node a no-op.
            cls._yuanrong_nodes_registered.discard(node_key)

        register_data: dict = {
            "type": reg.engine_type,
            "modelname": instance.model_name,
            "block_size": reg.block_size,
            "instance_id": cls._node_pool_instance_id(store_backend, endpoint.ip, instance.model_name),
            "dp_rank": 0,
        }
        if TENANT_ID != "default":
            register_data["tenant_id"] = TENANT_ID

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        try:
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                client.post("/unregister", register_data)
                logger.info(
                    "YuanRong node pool unregistered: backend=%s ip=%s model=%s",
                    store_backend,
                    endpoint.ip,
                    instance.model_name,
                )
        except Exception as e:
            logger.error("YuanRong node pool unregistration failed for ip=%s: %s", endpoint.ip, e)
        logger.info("unregister_data : %s", register_data)

    # ── Shared helpers ────────────────────────────────────────────────

    @staticmethod
    def _instance_dp_size(instance: "Instance") -> int:
        """Return engine ``dp_size`` for KV-event expansion; 1 when unknown.

        ``parallel_config`` on mocks may be a MagicMock; reject non-ints so
        existing tests stay on a single HTTP endpoint mapping.
        """
        pc = getattr(instance, "parallel_config", None)
        if pc is None:
            return 1
        raw = getattr(pc, "dp_size", 1)
        if isinstance(raw, bool) or not isinstance(raw, int):
            try:
                raw = int(raw)
            except (TypeError, ValueError):
                return 1
        return raw if raw > 1 else 1

    @classmethod
    def _hbm_event_targets(cls, instance: "Instance") -> list[tuple["Endpoint", int]]:
        """Return ``(endpoint, dp_rank)`` pairs the conductor should subscribe.

        HTTP routing endpoints and engine KV-event DPs are not always 1:1.
        SGLang with ``enable_multi_endpoints=false`` exposes one HTTP port but
        publishes one ZMQ port per ``dp-size`` (base + rank). Expand only
        when there is a single HTTP so it matches affinity fold
        (``len(endpoints) == 1``). Mixed instances (1 < HTTP < dp_size)
        stay 1:1 on the existing endpoints and do not invent extra ranks.
        """
        endpoints = list(instance.get_all_endpoints())
        if not endpoints:
            return []
        dp_size = cls._instance_dp_size(instance)
        if len(endpoints) == 1 and dp_size > 1:
            return [(endpoints[0], rank) for rank in range(dp_size)]
        return [(ep, ep.id) for ep in endpoints]

    @staticmethod
    def _resolve_endpoint_url(
        pattern: str,
        ip: str,
        dp_rank: int,
        explicit_port: int | None = None,
    ) -> str | None:
        """Resolve an endpoint pattern like 'tcp://*:5557' with the given IP and dp_rank offset."""
        if not pattern:
            return None
        parts = pattern.split("*:")
        if len(parts) != 2:
            logger.debug("endpoint pattern malformed: %s", pattern)
            return None
        port = explicit_port if explicit_port is not None else int(parts[1]) + dp_rank
        return f"{parts[0]}{format_host(ip)}:{port}"

    @staticmethod
    def _endpoint_kv_port(endpoint: "Endpoint", dp_rank: int, field_name: str = "kv_events_port") -> int | None:
        """Resolve an endpoint override, preserving base+rank for expanded single-HTTP DPs."""
        port = getattr(endpoint, field_name, None)
        if isinstance(port, bool) or not isinstance(port, int):
            return None
        endpoint_id = getattr(endpoint, "id", dp_rank)
        if isinstance(endpoint_id, bool) or not isinstance(endpoint_id, int):
            endpoint_id = dp_rank
        resolved = port + dp_rank - endpoint_id
        if not 1 <= resolved <= 65535:
            raise ValueError(f"{field_name} out of range for dp_rank={dp_rank}: {resolved}")
        return resolved

    @classmethod
    def _try_endpoint_kv_port(
        cls,
        instance: "Instance",
        endpoint: "Endpoint",
        dp_rank: int,
        field_name: str = "kv_events_port",
    ) -> tuple[bool, int | None]:
        """Resolve an override without letting one invalid target abort batch registration."""
        try:
            return True, cls._endpoint_kv_port(endpoint, dp_rank, field_name)
        except ValueError as exc:
            logger.error(
                "%s resolution failed: instance_id=%s endpoint_id=%s dp_rank=%s: %s",
                field_name,
                instance.id,
                endpoint.id,
                dp_rank,
                exc,
            )
            return False, None

    @classmethod
    def _build_medium_endpoints(
        cls,
        config,
        ip: str,
        dp_rank: int,
        kv_events_port: int | None = None,
    ) -> dict[str, str]:
        """Build the medium_endpoints map from per-medium endpoint patterns.

        The generic ``endpoint`` / ``npu_endpoint`` pattern is the engine ZMQ
        publisher (vLLM/SGLang). Copying it onto cpu/disk makes kv-conductor
        treat the stream as a pool source and drop engine BlockStored events.
        CPU/Disk are included only when those patterns are set explicitly.
        """
        npu_url = cls._resolve_endpoint_url(
            config.npu_endpoint or config.xpu_endpoint,
            ip,
            dp_rank,
            kv_events_port,
        )
        cpu_url = cls._resolve_endpoint_url(config.cpu_endpoint, ip, dp_rank)
        disk_url = cls._resolve_endpoint_url(config.disk_endpoint, ip, dp_rank)
        fallback = cls._resolve_endpoint_url(config.endpoint, ip, dp_rank, kv_events_port)
        endpoints: dict[str, str] = {}
        if npu_url or fallback:
            endpoints["npu"] = npu_url or fallback or ""
        if cpu_url:
            endpoints["cpu"] = cpu_url
        if disk_url:
            endpoints["disk"] = disk_url
        return endpoints

    @classmethod
    def register_post(cls, instance: "Instance", endpoint: "Endpoint", dp_rank: int | None = None) -> None:
        """Legacy single-DP registration (used by re-registration path)."""
        rank = endpoint.id if dp_rank is None else dp_rank
        reg = cls._kv_reg()
        instance_id = conductor_instance_id(instance)
        sb = cls._resolve_store_backend()

        if cls._resolve_backend_mode() == "per_node":
            registered = cls._register_hbm_dp(reg, sb, instance, endpoint, rank)
            if registered is not False:
                cls._register_yuanrong_node(reg, sb, instance, endpoint, rank)
            return

        valid_port, kv_events_port = cls._try_endpoint_kv_port(instance, endpoint, rank)
        if not valid_port:
            return
        valid_replay_port, kv_replay_port = cls._try_endpoint_kv_port(instance, endpoint, rank, "kv_replay_port")
        medium_endpoints = cls._build_medium_endpoints(reg, endpoint.ip, rank, kv_events_port)
        if all(v == "" for v in medium_endpoints.values()):
            logger.debug("no endpoint configured for kv events, skipping registration")
            return
        npu_url = medium_endpoints.get("npu", "")
        if cls._is_colliding_legacy_decode(instance, kv_events_port, npu_url):
            logger.warning(
                "Skipping legacy Decode HBM re-registration for %s dp=%d: fallback npu_url=%s "
                "collides with active Prefill/Union endpoint on the same IP",
                instance_id,
                rank,
                npu_url,
            )
            return

        replay_url = (
            cls._resolve_endpoint_url(reg.replay_endpoint, endpoint.ip, rank, kv_replay_port)
            if valid_replay_port
            else None
        )
        register_data: dict = {
            "medium_endpoints": medium_endpoints,
            "type": reg.engine_type,
            "store_backend": sb,
            "modelname": instance.model_name,
            "block_size": reg.block_size,
            "instance_id": instance_id,
            "dp_rank": rank,
        }
        if TENANT_ID != "default":
            register_data["tenant_id"] = TENANT_ID
        if replay_url:
            register_data["replay_endpoint"] = replay_url

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        registered = False
        try:
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                client.post("/register", register_data)
                registered = True
                logger.info("Register success! role=%s conductor_id=%s", instance.role, instance_id)
        except Exception as e:
            logger.error(
                "Exception occurred while register to controller at %s: %s", client_args.get("address", "unknown"), e
            )
        if registered:
            cls._finalize_npu_url_tracking(instance, endpoint, rank, kv_events_port, npu_url)
        logger.info("register_data : %s", register_data)

    @classmethod
    def unregister_post(cls, instance: Instance, endpoint: Endpoint, dp_rank: int | None = None) -> None:
        """
        unregister_kv_instance.

        :returns:
        """
        rank = endpoint.id if dp_rank is None else dp_rank
        reg = cls._kv_reg()
        instance_id = conductor_instance_id(instance)
        cls._forget_tracked_npu_url(instance_id, rank)
        register_data: dict = {
            "type": reg.engine_type,
            "modelname": instance.model_name,
            "block_size": reg.block_size,
            "instance_id": instance_id,
            "dp_rank": rank,
        }
        if TENANT_ID != "default":
            register_data["tenant_id"] = TENANT_ID

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        try:
            with SafeHTTPSClient(timeout=15, **client_args) as client:
                client.post("/unregister", register_data)
                logger.info(
                    "UnRegister success! role=%s conductor_id=%s",
                    instance.role,
                    instance_id,
                )

        except Exception as e:
            logger.error(
                "Exception occurred while register to conductor at %s: %s", client_args.get('address', 'unknown'), e
            )
        logger.info("unregister_data : %s", register_data)

    # ── Circuit breaker for /query ──────────────────────────────────
    _query_failures: int = 0
    _query_cool_until: float = 0.0
    _QUERY_CB_THRESHOLD: int = 3  # consecutive failures to trip
    _QUERY_CB_COOLDOWN: float = 30.0  # seconds to stay open

    @classmethod
    def _encode_query(cls, query_data: dict[str, Any], encoding: str) -> tuple[bytes | None, str]:
        """Encode the query body for the requested wire encoding.

        Returns ``(body, content_type)``; JSON bodies are encoded lazily by
        SafeHTTPSClient (``body=None``).
        """
        if encoding == "msgpack":
            return encode_query_msgpack(query_data), MSGPACK_CONTENT_TYPE
        if encoding == "json":
            return None, "application/json"
        logger.warning("Unknown query_encoding=%s, falling back to msgpack", encoding)
        return encode_query_msgpack(query_data), MSGPACK_CONTENT_TYPE

    @classmethod
    def _decode_query_response(cls, response: Any, encoding: str) -> dict[str, Any]:
        """Decode a /query response honoring the server's Content-Type.

        MessagePack responses are decoded with msgspec; everything else
        (including legacy JSON servers that ignore the Accept header) is
        parsed as JSON — so an upgraded client keeps working against an
        older kv-conductor binary.
        """
        content_type = response.headers.get("Content-Type", "").lower()
        if content_type.startswith(MSGPACK_CONTENT_TYPE):
            return decode_query_response_msgpack(response.content)
        if encoding == "msgpack":
            logger.debug(
                "conductor replied with Content-Type=%s (expected msgpack); parsing as JSON",
                content_type or "none",
            )
        return response.json()

    @classmethod
    def query_conductor(
        cls, instances: list[Instance], encoded_ids: list[int], cache_identity: CacheIdentity | None = None
    ) -> dict[str, Any]:
        """Query KV conductor for prefix cache matched blocks.

        Wire encoding is selected by ``kv_conductor_config.query_encoding``
        (default ``"msgpack"``): MessagePack bodies are faster to serialize
        and smaller on long-context queries. Response parsing follows the
        server's Content-Type, so legacy JSON conductors still work.

        Circuit breaker: after ``_QUERY_CB_THRESHOLD`` consecutive failures,
        skip queries for ``_QUERY_CB_COOLDOWN`` seconds.
        """
        # ── Circuit open? ──────────────────────────────────────────
        if cls._query_failures >= cls._QUERY_CB_THRESHOLD:
            if time.time() < cls._query_cool_until:
                logger.debug(
                    "query conductor circuit open (failures=%d, cool until=%.0f)",
                    cls._query_failures,
                    cls._query_cool_until,
                )
                return {}
            # Cooldown expired — half-open, try one request
            logger.info(
                "query conductor circuit half-open, retrying (failures=%d)",
                cls._query_failures,
            )

        reg = cls._kv_reg()
        if reg.identity_mode == "v1" and cache_identity is None:
            return {}
        query_data: dict = {
            "model": instances[0].model_name,
            "block_size": reg.block_size,
            "token_ids": encoded_ids,
            "include_global": bool(getattr(reg, "global_hit", False)),
        }
        if reg.identity_mode == "v1":
            query_data["cache_identity"] = cache_identity.model_dump()
        if TENANT_ID != "default":
            query_data["tenant_id"] = TENANT_ID

        logger.debug(
            "conductor query tokens: model=%s block_size=%s n=%d head16=%s",
            query_data["model"],
            query_data["block_size"],
            len(encoded_ids),
            encoded_ids[:16],
        )

        encoding = getattr(reg, "query_encoding", "msgpack")
        body, content_type = cls._encode_query(query_data, encoding)

        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}

        try:
            with SafeHTTPSClient(timeout=3, **client_args) as client:
                if body is not None:
                    response = client.post_bytes("/query", body, content_type=content_type)
                else:
                    response = client.do_post("/query", data=query_data)
                if reg.identity_mode == "v1" and response.headers.get(IDENTITY_PROTOCOL_HEADER) != "1":
                    return {}
                parsed = cls._decode_query_response(response, encoding)
                # INFO: full match result (per-instance longest_matched / per-DP
                # matched blocks) is key observability data for KV-affinity tuning.
                logger.info("conductor query response: %s", parsed)
                cls._query_failures = 0  # reset on success
                return parsed
        except Exception as e:
            if isinstance(e.__cause__, requests.exceptions.Timeout):
                from motor.coordinator.scheduler.runtime.scheduling_obs_metrics import get_scheduling_obs_metrics

                get_scheduling_obs_metrics().record_conductor_query_timeout()
            cls._query_failures += 1
            if cls._query_failures >= cls._QUERY_CB_THRESHOLD:
                cls._query_cool_until = time.time() + cls._QUERY_CB_COOLDOWN
                logger.warning(
                    "query conductor circuit OPEN (failures=%d, cool for %.0fs): %s",
                    cls._query_failures,
                    cls._QUERY_CB_COOLDOWN,
                    e,
                )
            else:
                logger.error(
                    "Exception occurred while querying conductor at %s: %s",
                    client_args.get('address', 'unknown'),
                    e,
                )
        return {}

    @classmethod
    def _build_register_payload(
        cls,
        instance: Instance,
        endpoint: Endpoint,
        dp_rank: int | None = None,
        reserved_pu_npu_urls: set[str] | None = None,
    ) -> dict[str, Any]:
        """Build registration payload using the unified kv_conductor_config config.

        Produces the same payload format as :meth:`register_post` so the
        re-registration comparison is consistent.
        """
        rank = endpoint.id if dp_rank is None else dp_rank
        reg = cls._kv_reg()
        instance_id = conductor_instance_id(instance)
        sb = cls._resolve_store_backend()

        valid_port, kv_events_port = cls._try_endpoint_kv_port(instance, endpoint, rank)
        if not valid_port:
            return {}
        valid_replay_port, kv_replay_port = cls._try_endpoint_kv_port(instance, endpoint, rank, "kv_replay_port")
        medium_endpoints = cls._build_medium_endpoints(reg, endpoint.ip, rank, kv_events_port)
        # Keep only non-empty endpoints. YuanRong CPU/Disk are per-node, not per-DP.
        filtered = {k: v for k, v in medium_endpoints.items() if v}
        if cls._resolve_backend_mode() == "per_node":
            filtered = {k: v for k, v in filtered.items() if k == "npu"}
        if not filtered:
            return {}
        npu_url = filtered.get("npu", "")
        if (
            instance.role == PDRole.ROLE_D
            and kv_events_port is None
            and reserved_pu_npu_urls
            and npu_url in reserved_pu_npu_urls
        ):
            logger.warning(
                "Skipping legacy Decode re-registration for %s dp=%d: fallback npu_url=%s "
                "collides with active Prefill/Union endpoint on the same IP",
                instance_id,
                rank,
                npu_url,
            )
            return {}

        replay_url = (
            cls._resolve_endpoint_url(reg.replay_endpoint, endpoint.ip, rank, kv_replay_port)
            if valid_replay_port
            else None
        )
        payload: dict[str, Any] = {
            "medium_endpoints": filtered,
            "type": reg.engine_type,
            "store_backend": sb,
            "modelname": instance.model_name,
            "block_size": reg.block_size,
            "instance_id": instance_id,
            "dp_rank": rank,
        }
        if TENANT_ID != "default":
            payload["tenant_id"] = TENANT_ID
        if replay_url:
            payload["replay_endpoint"] = replay_url

        return payload

    @classmethod
    def get_registered_services(cls, *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        """Get registered services from the conductor.

        Tries both API flavours so the same code works with:
        - kv-conductor: ``GET /workers`` → ``{"workers": [...]}``
        - Mooncake Master: ``GET /services`` → ``{"services": [...]}``

        When ``raise_on_error=True``, re-raises the transport error if neither
        endpoint answered with a valid worker/service payload so callers can
        distinguish an unreachable conductor from an empty fresh conductor.
        """
        reg = cls._kv_reg()
        client_args = {"address": format_address(reg.conductor_service, reg.http_server_port)}
        last_error: Exception | None = None
        workers_responded = False

        with SafeHTTPSClient(timeout=15, **client_args) as client:
            # ── kv-conductor flavour (preferred) ─────────────────────
            try:
                response = client.get("/workers")
            except Exception as exc:
                last_error = exc
                response = None
            if isinstance(response, dict):
                workers = response.get("workers")
                if isinstance(workers, list):
                    workers_responded = True
                    if workers:
                        return workers

            # ── Mooncake Master flavour (fallback) ───────────────────
            try:
                response = client.get("/services")
            except Exception as exc:
                last_error = exc
                response = None
            if isinstance(response, dict):
                services = response.get("services", [])
                if isinstance(services, list):
                    return services

        if raise_on_error and not workers_responded and last_error is not None:
            raise last_error
        return []

    @staticmethod
    def _normalize_service_key(service: dict[str, Any]) -> set[tuple[str, int]]:
        """Extract (instance_id, dp_rank) pairs from a service entry.

        Handles both response formats:

        - kv-conductor ``WorkerSummary``:
          ``{"instance_id": "...", "endpoints": {"0": {...}, "1": {...}}}``
        - Mooncake Master service entry:
          ``{"InstanceID": "...", "DPRank": 0, ...}``
        """
        keys: set[tuple[str, int]] = set()

        # ── kv-conductor format: nested endpoints HashMap ────────────
        instance_id = service.get("instance_id", "")
        endpoints = service.get("endpoints")
        if instance_id and isinstance(endpoints, dict):
            for dp_rank_str in endpoints:
                try:
                    dp_rank = int(dp_rank_str)
                except (ValueError, TypeError):
                    continue
                keys.add((instance_id, dp_rank))
            if keys:
                return keys

        # ── Mooncake Master format: flat fields ──────────────────────
        instance_id = service.get("InstanceID", "")
        if instance_id:
            dp_raw = service.get("DPRank", -1)
            if isinstance(dp_raw, int):
                dp_rank = dp_raw
            else:
                try:
                    dp_rank = int(dp_raw)
                except (ValueError, TypeError):
                    dp_rank = -1
            keys.add((instance_id, dp_rank))

        return keys

    @classmethod
    def _resync_yuanrong_nodes(cls, store_backend: str, registered: set[tuple[str, int]]) -> None:
        """Forget node pools the conductor no longer holds.

        :attr:`_yuanrong_nodes_registered` exists so the CPU/Disk PUB is
        registered once per node rather than once per DP, but it must not
        outlive the conductor's own state: after a conductor restart the cache
        still says "registered" while ``GET /workers`` has nothing, and the pool
        would never be rebuilt.
        """
        with cls._state_lock:
            stale = {
                node_key
                for node_key in cls._yuanrong_nodes_registered
                if (cls._node_pool_instance_id(store_backend, *cls._split_node_pool_key(node_key)), 0) not in registered
            }
            if not stale:
                return
            cls._yuanrong_nodes_registered -= stale
        logger.info(
            "YuanRong node pools missing in conductor, will re-register: %s",
            sorted(cls._split_node_pool_key(node_key) for node_key in stale),
        )

    @classmethod
    def re_register_kv_instances(cls, instances: list[Instance]) -> None:
        """Re-register any KVA-eligible instances that are missing from the conductor.

        Compares the set of locally known (instance_id, dp_rank) pairs against
        those already registered on the conductor (via GET /workers).  Missing
        entries are re-registered with :meth:`register_post`.
        """
        kva_instances = [inst for inst in instances if inst.role in _KVA_ROLES]
        if not kva_instances:
            with cls._state_lock:
                cls._active_pu_npu_urls.clear()
                cls._active_legacy_decode_npu_urls.clear()
            logger.debug("no KVA-eligible instances for re-register, skipping.")
            return

        logger.info("re_register_kv_instances started.")
        try:
            registered_services = cls.get_registered_services(raise_on_error=True)
        except Exception as exc:
            logger.warning("conductor unreachable during re-register, skipping tick: %s", exc)
            return

        # Collect all (instance_id, dp_rank) already registered on the conductor.
        registered_dps: set[tuple[str, int]] = set()
        for worker in registered_services:
            if isinstance(worker, dict):
                registered_dps |= cls._normalize_service_key(worker)

        # Node pools are per node, not per DP, so they are invisible to the
        # (instance_id, dp_rank) comparison below — re-sync the local cache with
        # what the conductor really holds before deciding what to re-register.
        reg = cls._kv_reg()
        mode = cls._resolve_backend_mode()
        sb = cls._resolve_store_backend()
        if mode == "per_node":
            cls._resync_yuanrong_nodes(sb, registered_dps)
        elif mode == "pool" and reg.pool_endpoint and (f"{sb.lower()}-pool", 0) not in registered_dps:
            with cls._state_lock:
                was_registered = cls._pool_registered
                cls._pool_registered = False
            if was_registered:
                logger.info(
                    "centralized pool %s-pool missing in conductor, will re-register",
                    sb.lower(),
                )
            fallback_model = next(
                (inst.model_name for inst in kva_instances if getattr(inst, "model_name", "")),
                "",
            )
            cls._register_pool(reg, sb, fallback_model_name=fallback_model)

        pu_owners_by_url = cls._collect_pu_npu_owners(reg, kva_instances)
        cls._reconcile_pu_npu_urls(pu_owners_by_url, registered_dps)
        pu_npu_urls = set(pu_owners_by_url)
        ordered_kva = sorted(kva_instances, key=lambda inst: 1 if inst.role == PDRole.ROLE_D else 0)
        for instance in ordered_kva:
            for ep, dp_rank in cls._hbm_event_targets(instance):
                payload = cls._build_register_payload(instance, ep, dp_rank, reserved_pu_npu_urls=pu_npu_urls)
                if not payload:
                    logger.debug(
                        "skip re-register because payload build failed for instance=%s endpoint=%s dp=%s",
                        instance.id,
                        ep.id,
                        dp_rank,
                    )
                    continue

                instance_id = conductor_instance_id(instance)
                dp_registered = (instance_id, dp_rank) in registered_dps
                # The cache was just reconciled with the conductor, so a missing
                # key here really means the pool is gone.
                node_key = cls._node_pool_key(ep.ip, instance.model_name)
                with cls._state_lock:
                    pool_missing = mode == "per_node" and node_key not in cls._yuanrong_nodes_registered
                if dp_registered and not pool_missing:
                    continue  # already registered

                if dp_registered:
                    # Only the node pool is gone.  Go through the pool
                    # registration directly: register_post would also rebuild
                    # the HBM subscribers of the DPs that are still registered.
                    logger.info(
                        "node pool missing in conductor, re-registering ip=%s model=%s",
                        ep.ip,
                        instance.model_name,
                    )
                    cls._register_yuanrong_node(reg, sb, instance, ep, dp_rank)
                    continue

                logger.info(
                    "service missing in conductor, re-registering instance=%s dp_rank=%s",
                    instance_id,
                    dp_rank,
                )
                cls.register_post(instance, ep, dp_rank)
