# API Key Generation and Usage

## Generating and Using API Keys with `generate_api_key.py`

The `generate_api_key.py` in this directory is a utility script for generating API Keys for MindIE Motor; the script already integrates the encryption implementation in `motor.common.http.key_encryption`.

### How to Run

It is recommended to run from the project root (the directory containing `examples/` and `motor/`):

```bash
python examples/features/http/api_key/generate_api_key.py \
  [--key <plain_api_key>] \
  [--algorithm <name>] \
  [--iterations <N>]
```

Where:

- **`--key`**: the plaintext API Key, optional.
  - When not provided, the script generates a random Key of the form `sk-xxxxx` and prints it in the terminal.
- **`--algorithm`**: the encryption algorithm name, optional.
  - Default: `PBKDF2_SHA256`.
  - The list of valid values comes from `motor.common.http.key_encryption.get_supported_algorithms()`, currently built in as `["PBKDF2_SHA256"]`.
- **`--iterations`**: the iteration count, optional, effective only when the algorithm is `PBKDF2_SHA256`.
  - Default: `100000`, must be a positive integer.
  - The generated ciphertext contains the iteration count (in the format `salt:iterations:hash`); the verification parses and uses the same iteration count automatically.

### Common Examples

- **Generate a random API Key automatically:**

```bash
python examples/features/http/api_key/generate_api_key.py
```

- **Use a specified plaintext Key:**

```bash
python examples/features/http/api_key/generate_api_key.py --key "sk-test123456789"
```

- **Specify the PBKDF2 iteration count:**

```bash
python examples/features/http/api_key/generate_api_key.py --iterations 200000
```

After it completes, the script prints two key pieces of information:

- **Plain API Key**: the plaintext Key that clients must carry when calling the interfaces.
- **Encrypted API Key**: the encrypted Key to write into the server-side configuration.

### Use the Generated API Key in the Configuration

The script gives a configuration example like the following (using `model_configs/vllm/user_config.json`); merge it into your own configuration as needed:

```json
{
  "motor_coordinator_config": {
    "api_key_config": {
      "enable_api_key": true,
      "valid_keys": ["<*encrypted_key_here*>"],
      "encryption_algorithm": "PBKDF2_SHA256",
      "header_name": "Authorization",
      "key_prefix": "Bearer "
    }
  }
}
```

- **`enable_api_key`**: enables/disables API Key validation.
- **`valid_keys`**: a set of encrypted valid API Keys (put the script's Encrypted API Key output here).
- **`encryption_algorithm`**: must match the algorithm used at generation, for example `PBKDF2_SHA256`.
- **`header_name` / `key_prefix`**: the header name and prefix the server uses to read the API Key from HTTP requests; the actual values follow the existing configuration in the project (a common form is `Authorization: Bearer <plain_key>`).

**Note**:
When `enable_api_key = true` is enabled but `valid_keys` is not configured or left empty, the Coordinator configuration validation considers the configuration invalid and raises an exception, preventing the misconfiguration of "validation enabled with no valid Key".

On the client side, just carry the plaintext Key in the request, for example:

```http
Authorization: Bearer sk-test123456789
```

The server verifies it automatically against the configured `valid_keys` and the encryption algorithm.

## Customizing the API Key Encryption

By default, the built-in algorithm is `PBKDF2_SHA256`, implemented in `PBKDF2KeyEncryption` in `motor/common/http/key_encryption.py`. To introduce your own encryption scheme (for example, integrating a hardware security module or a corporate unified password vault), extend it with the following steps.

### Implement a Custom Encryption Class

In a suitable place (recommended: `motor/common/http/key_encryption.py` or a separate module), implement a class inheriting from `KeyEncryptionBase`, for example:

```python
from motor.common.http.key_encryption import KeyEncryptionBase

class MyCustomKeyEncryption(KeyEncryptionBase):
    @classmethod
    def encrypt_key(cls, plain_key: str) -> str:
        # TODO: return your custom-format ciphertext (containing all the information needed for verification)
        ...

    def verify_key(self, plain_key: str, encrypted_key: str) -> bool:
        # TODO: parse encrypted_key per the encryption format and decide whether it matches
        ...

    def get_algorithm_name(self) -> str:
        return "MY_CUSTOM_ALGO"
```

Follow these conventions when implementing:

- **The ciphertext contains all the parameters needed for verification** (such as salt, iteration count, version), avoiding dependence on extra external state.
- **`encrypt_key` and `verify_key` stay compatible**: a ciphertext encrypted by the same implementation must be verified correctly by `verify_key`.

### Register the Custom Algorithm

`key_encryption.py` has a built-in algorithm mapping and registration logic:

- Built-in algorithm dictionary: `_builtin_algorithms = {"PBKDF2_SHA256": PBKDF2KeyEncryption}`
- Registration method: `register_encryption_algorithm(name, algorithm_class)`
- Register by configuration name: `register_algorithm_from_config(algorithm_name)`

The simplest way to make both the configuration and `generate_api_key.py` recognize your algorithm is to add an entry to `_builtin_algorithms`:

```python
from motor.common.http.key_encryption import (
    PBKDF2KeyEncryption,
    KeyEncryptionBase,
)

_builtin_algorithms = {
    "PBKDF2_SHA256": PBKDF2KeyEncryption,
    "MY_CUSTOM_ALGO": MyCustomKeyEncryption,  # new entry
}
```

This has several effects:

- `get_supported_algorithms()` includes `"MY_CUSTOM_ALGO"`, and the `--algorithm` parameter of `generate_api_key.py` supports the value automatically.
- The configuration can write `encryption_algorithm: "MY_CUSTOM_ALGO"`, and the registration completes through `register_algorithm_from_config` at startup.

### Generate and Verify API Keys with the Custom Algorithm

1. **Generate the key**

    ```bash
    python examples/features/http/api_key/generate_api_key.py \
      --key "sk-my-custom-key" \
      --algorithm "MY_CUSTOM_ALGO"
    ```

    The script calls your `MyCustomKeyEncryption.encrypt_key` and outputs the corresponding ciphertext.

2. **Write the configuration**

    Set `encryption_algorithm` to `"MY_CUSTOM_ALGO"` in the configuration and write the script's encrypted Key output into `valid_keys`:

    ```json
    {
      "motor_coordinator_config": {
        "api_key_config": {
          "enable_api_key": true,
          "valid_keys": ["<*my_custom_encrypted_key*>"],
          "encryption_algorithm": "MY_CUSTOM_ALGO"
        }
      }
    }
    ```

3. **Client invocation**

The client still only needs to carry the plaintext Key (such as `sk-my-custom-key`); the server automatically selects your custom encryption algorithm per `encryption_algorithm` for verification, with no change to the invocation method.
