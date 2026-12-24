# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from motor.node_manager.core.services.native_engine.backends.base import NativeEngineBackend
from motor.node_manager.core.services.native_engine.backends.sglang.backend import SGLangBackend
from motor.node_manager.core.services.native_engine.backends.vllm.backend import VllmBackend
from motor.node_manager.core.services.native_engine.health_check.base import EngineHealthCheck
from motor.node_manager.core.services.native_engine.health_check.sglang.health_check import SGLangHealthCheck
from motor.node_manager.core.services.native_engine.health_check.vllm.health_check import VllmHealthCheck


_ENGINES: dict[str, tuple[type[NativeEngineBackend], type[EngineHealthCheck]]] = {
    VllmBackend.engine_type: (VllmBackend, VllmHealthCheck),
    SGLangBackend.engine_type: (SGLangBackend, SGLangHealthCheck),
}


def _get_engine(engine_type: str | None) -> tuple[type[NativeEngineBackend], type[EngineHealthCheck]]:
    engine = _ENGINES.get(str(engine_type or "").strip().lower())
    if engine is None:
        raise ValueError(f"Unsupported engine type: {engine_type}")
    return engine


def get_backend(engine_type: str | None) -> NativeEngineBackend:
    """Create a backend for the configured native engine type."""
    backend_cls, _ = _get_engine(engine_type)
    return backend_cls()


def get_health_check(engine_type: str | None) -> EngineHealthCheck:
    """Create a health check for one process supervisor."""
    _, health_check_cls = _get_engine(engine_type)
    return health_check_cls()
