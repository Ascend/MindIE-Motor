# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Coordinator HTTP routing layer: dispatch entry and strategy implementations."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from motor.coordinator.router.dispatch import handle_request

__all__ = ["handle_request"]


def __getattr__(name: str):
    """Load the HTTP entry lazily so adapter imports do not initialize the full domain graph."""
    if name == "handle_request":
        from motor.coordinator.router.dispatch import handle_request

        return handle_request
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
