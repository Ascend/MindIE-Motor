# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import pytest

import motor.common.http.key_encryption as key_encryption
from motor.common.http.key_encryption import (
    KeyEncryptionBase,
    PBKDF2KeyEncryption,
    encrypt_api_key,
    get_default_key_encryption,
    get_encryption_algorithm,
    get_supported_algorithms,
    register_algorithm_from_config,
    register_encryption_algorithm,
    set_default_key_encryption,
    set_default_key_encryption_by_name,
    verify_api_key,
    verify_api_key_against_valid_keys,
)


class DummyKeyEncryption(KeyEncryptionBase):
    """Minimal encryption implementation for registry tests."""

    @classmethod
    def encrypt_key(cls, plain_key: str) -> str:
        return f"dummy:{plain_key}"

    def verify_key(self, plain_key: str, encrypted_key: str) -> bool:
        return encrypted_key == f"dummy:{plain_key}"

    def get_algorithm_name(self) -> str:
        return "DUMMY"


@pytest.fixture(autouse=True)
def reset_encryption_globals():
    """Isolate module-level registry state between tests."""
    key_encryption._encryption_registry.clear()
    key_encryption._default_encryption = None
    yield
    key_encryption._encryption_registry.clear()
    key_encryption._default_encryption = None


class TestPBKDF2KeyEncryption:
    def test_encrypt_and_verify_with_fixed_salt_and_iterations(self):
        plain_key = "sk-test123456789"
        salt = "a" * 32
        iterations = 50000

        encrypted = PBKDF2KeyEncryption.encrypt_key(plain_key, salt=salt, iterations=iterations)

        assert encrypted == (
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:50000:ba043077ab30c3f17e9deb995e5a65e3ab6612096b34e5d2d317b03f8d7c5201"
        )
        enc = PBKDF2KeyEncryption()
        assert enc.verify_key(plain_key, encrypted) is True
        assert enc.verify_key("sk-wrong-key", encrypted) is False

    def test_encrypt_generates_salt_when_missing(self):
        encrypted = PBKDF2KeyEncryption.encrypt_key("sk-auto-salt")
        parts = encrypted.split(":", 2)

        assert len(parts) == 3
        assert len(parts[0]) == 32
        assert all(char in "0123456789abcdef" for char in parts[0])
        assert parts[1] == "100000"
        assert PBKDF2KeyEncryption().verify_key("sk-auto-salt", encrypted) is True

    def test_get_salt_from_encrypted_key(self):
        encrypted = PBKDF2KeyEncryption.encrypt_key("sk-test", salt="testsalt12345678", iterations=120000)

        assert PBKDF2KeyEncryption.get_salt(encrypted) == "testsalt12345678"

    def test_encrypt_rejects_empty_plain_key(self):
        with pytest.raises(ValueError, match="Plain key cannot be empty"):
            PBKDF2KeyEncryption.encrypt_key("")

    def test_get_salt_rejects_invalid_format(self):
        with pytest.raises(ValueError, match="Invalid encrypted key format"):
            PBKDF2KeyEncryption.get_salt("not-a-valid-format")

    @pytest.mark.parametrize(
        "plain_key,encrypted_key",
        [
            ("", "salt:100000:abc"),
            ("sk-test", ""),
            ("sk-test", "bad-format"),
            ("sk-test", "only:two"),
            ("sk-test", "salt:not-int:hash"),
        ],
    )
    def test_verify_key_returns_false_for_invalid_input(self, plain_key, encrypted_key):
        assert PBKDF2KeyEncryption().verify_key(plain_key, encrypted_key) is False

    def test_get_algorithm_name(self):
        assert PBKDF2KeyEncryption().get_algorithm_name() == "PBKDF2_SHA256"


class TestEncryptionRegistry:
    def test_get_supported_algorithms(self):
        assert get_supported_algorithms() == ["PBKDF2_SHA256"]

    def test_register_algorithm_from_config_builtin(self):
        register_algorithm_from_config("PBKDF2_SHA256")

        algo = get_encryption_algorithm("PBKDF2_SHA256")
        assert isinstance(algo, PBKDF2KeyEncryption)

    def test_register_algorithm_from_config_unknown_raises(self):
        with pytest.raises(ValueError, match="Unsupported encryption algorithm"):
            register_algorithm_from_config("UNKNOWN_ALGO")

    def test_get_encryption_algorithm_unregistered_raises(self):
        with pytest.raises(ValueError, match="Unknown encryption algorithm"):
            get_encryption_algorithm("PBKDF2_SHA256")

    def test_register_custom_algorithm(self):
        register_encryption_algorithm("DUMMY", DummyKeyEncryption)

        algo = get_encryption_algorithm("DUMMY")
        encrypted = algo.encrypt_key("sk-custom")
        assert algo.verify_key("sk-custom", encrypted) is True


class TestDefaultEncryptionHelpers:
    def test_set_default_by_name_registers_and_sets_default(self):
        set_default_key_encryption_by_name("PBKDF2_SHA256")

        default_algo = get_default_key_encryption()
        assert isinstance(default_algo, PBKDF2KeyEncryption)

    def test_encrypt_and_verify_api_key_use_default_algorithm(self):
        plain_key = "sk-default-flow"
        encrypted = encrypt_api_key(plain_key)

        assert verify_api_key(plain_key, encrypted) is True
        assert verify_api_key("sk-other", encrypted) is False

    def test_get_default_key_encryption_lazy_initializes_pbkdf2(self):
        default_algo = get_default_key_encryption()

        assert isinstance(default_algo, PBKDF2KeyEncryption)
        assert "PBKDF2_SHA256" in key_encryption._encryption_registry

    def test_set_default_key_encryption_instance(self):
        custom = PBKDF2KeyEncryption()
        set_default_key_encryption(custom)

        assert get_default_key_encryption() is custom

    def test_verify_api_key_against_valid_keys(self):
        plain_key = "sk-multi"
        encrypted_a = encrypt_api_key(plain_key)
        encrypted_b = encrypt_api_key("sk-other")

        assert verify_api_key_against_valid_keys(plain_key, [encrypted_a, encrypted_b]) is True
        assert verify_api_key_against_valid_keys("sk-missing", [encrypted_b]) is False
