# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from enum import Enum
from typing import Any


class ConnectorType(str, Enum):
    TRANSPORT = "transport"
    STORE = "store"
    CONSUMER = "consumer"
    UNKNOWN = "unknown"


_CONNECTOR_TYPES = {
    "mooncakeconnectorv1": ConnectorType.TRANSPORT,
    "mooncakeconnectorv2": ConnectorType.TRANSPORT,
    "mooncakehybridconnector": ConnectorType.TRANSPORT,
    "mooncakelayerwiseconnector": ConnectorType.TRANSPORT,
    "nixlconnector": ConnectorType.TRANSPORT,
    "mooncakeconnectorstorev1": ConnectorType.STORE,
    "ascendstoreconnector": ConnectorType.STORE,
    "ucmconnector": ConnectorType.STORE,
    "preemptoffloadconnector": ConnectorType.STORE,
    "hisparseconnector": ConnectorType.CONSUMER,
}


def classify_connector(config: dict[str, Any]) -> ConnectorType:
    name = str(config.get("kv_connector") or "").strip().lower()
    return _CONNECTOR_TYPES.get(name, ConnectorType.UNKNOWN)


def is_multi_connector(config: dict[str, Any]) -> bool:
    return str(config.get("kv_connector") or "").strip().lower() in ("multiconnector", "ascendmulticonnector")


def multi_connector_children(config: dict[str, Any]) -> list[dict[str, Any]]:
    extra = config.get("kv_connector_extra_config")
    connectors = extra.get("connectors") if isinstance(extra, dict) else None
    if (
        not isinstance(connectors, list)
        or len(connectors) < 2
        or not all(isinstance(child, dict) for child in connectors)
    ):
        raise ValueError("MultiConnector connectors must be a list of at least 2 connector config objects")
    return connectors


def get_transport_connector(config: dict[str, Any]) -> dict[str, Any] | None:
    """Return the first recognized transport in engine order, regardless of its position."""
    children = multi_connector_children(config) if is_multi_connector(config) else [config]
    return next((child for child in children if classify_connector(child) == ConnectorType.TRANSPORT), None)
