# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import math

import pytest

from motor.config.coordinator import CoordinatorConfig
from motor.config.validators import validate_log_level, validate_port, validate_positive, validate_tls_config


@pytest.mark.parametrize("value", [0, 65536, True, 1.5])
def test_validate_port_rejects_invalid_values(value: object) -> None:
    assert validate_port(value, "port") == "port must be in range 1-65535"


def test_validate_port_boundaries() -> None:
    assert validate_port(65535, "port") is None
    assert validate_port(0, "port", allow_zero=True) is None
    assert validate_port(-1, "port", allow_zero=True) == "port must be in range 0-65535"


@pytest.mark.parametrize(
    "value, allow_zero, expected",
    [
        (0.125, False, None),
        (10**1000, False, None),
        (0, True, None),
        (0, False, "interval must be greater than 0"),
        (-1, True, "interval cannot be negative"),
        (True, False, "interval must be a number, got bool"),
        (math.nan, False, "interval must be finite"),
        (math.inf, False, "interval must be finite"),
    ],
)
def test_validate_positive(value: object, allow_zero: bool, expected: str | None) -> None:
    assert validate_positive(value, "interval", allow_zero=allow_zero) == expected


@pytest.mark.parametrize("level, valid", [("info", True), ("CRITICAL", False), (None, False)])
def test_validate_log_level(level: object, valid: bool) -> None:
    assert validate_log_level(level) == (None if valid else "log_level must be one of: DEBUG, INFO, WARNING, ERROR")


def test_validate_tls_config_required_paths_by_mode() -> None:
    missing_path = "Certificate files cannot be empty"
    assert validate_tls_config("cert.pem", "key.pem") == missing_path
    assert validate_tls_config("cert.pem", "key.pem", require_ca=False) is None
    assert validate_tls_config(None, "key.pem", require_ca=False) == missing_path
    assert validate_tls_config("cert.pem", "", require_ca=False) == missing_path


def test_negative_infinite_count_tokens_timeout_keeps_both_errors() -> None:
    config = CoordinatorConfig()
    config.count_tokens_config.timeout_seconds = -math.inf
    with pytest.raises(ValueError) as exc_info:
        config.validate_config()
    assert str(exc_info.value).splitlines() == [
        "Configuration validation failed:",
        "  - count_tokens_config.timeout_seconds must be greater than 0",
        "  - count_tokens_config.timeout_seconds must be finite",
    ]
