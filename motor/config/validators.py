# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Shared validation for common Motor configuration values."""

import math
from os import PathLike


_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def validate_port(value: object, field_name: str, *, allow_zero: bool = False) -> str | None:
    """Return the field's range error if the value is outside the allowed integer ports."""
    minimum = 0 if allow_zero else 1
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= 65535:
        return f"{field_name} must be in range {minimum}-65535"
    return None


def validate_positive(value: object, field_name: str, *, allow_zero: bool = False) -> str | None:
    """Return the field's error if the value is outside the allowed finite numeric range."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"{field_name} must be a number, got {type(value).__name__}"
    if allow_zero and value < 0:
        return f"{field_name} cannot be negative"
    if not allow_zero and value <= 0:
        return f"{field_name} must be greater than 0"
    if isinstance(value, float) and not math.isfinite(value):
        return f"{field_name} must be finite"
    return None


def validate_log_level(value: object) -> str | None:
    """Return the log-level error for values outside the supported case-insensitive levels."""
    if not isinstance(value, str) or value.upper() not in _LOG_LEVELS:
        return f"log_level must be one of: {', '.join(_LOG_LEVELS)}"
    return None


def validate_tls_config(
    cert_file: str | PathLike[str] | None,
    key_file: str | PathLike[str] | None,
    *,
    ca_file: str | PathLike[str] | None = None,
    require_ca: bool = True,
) -> str | None:
    """Check that the TLS mode's required certificate paths are provided."""
    if not cert_file or not key_file or (require_ca and not ca_file):
        return "Certificate files cannot be empty"
    return None
