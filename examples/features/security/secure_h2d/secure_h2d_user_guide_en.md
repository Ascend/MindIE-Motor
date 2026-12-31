# secure_h2d Feature Usage Guide

## 1. Constraints

1. The core problem this feature solves is the security of data transfer between the host and device sides; the security between processes within the host is out of scope. By default, all processes on the host are within the trust domain; keys are protected through the access control of the socket file, and any process on the host that can access the socket file can obtain the keys.

2. This feature does not support model parallelism; by default, one card cannot be used by multiple models

3. This feature supports only inference services started in Docker mode

4. This feature is currently adapted only to specific versions of HDK and vllm-ascend (see the README for details)

## 2. secure_patch Environment Deployment

For the deployment document details, see: [secure_h2d feature deployment](README_en.md)

## 3. Feature Usage

After entering the specified container, source the corresponding configuration

```bash
#Example
source env_aes_ctr_a2.sh
```

Then start the inference service in the normal way

## 4. secure_patch Environment Variable Description

### 1. Basic switches and run mode

| Environment variable | Example value | Meaning |
| ----------------------------- | ------ | ------------------------------------------------------------ |
| `SECURE_PATCH_DEVICE_ID_MODE` | `A3` | The device_id mapping mode. Adapts the mapping between the PyTorch-side device_id and the KMS/operator-side device_id under different hardware/deployment forms. `A3` means handling by the Atlas 800I A3 SuperPoD server device numbering rule. (The default is A2) |
| `SECURE_PATCH_ENABLE` | `1` | Whether to enable secure_patch. `1` enables and `0` disables. When off, the H2D/D2H/weight-loading patches are not installed. |
| `SECURE_PATCH_DEBUG` | `0` | Whether to enable debug logs. `1` outputs more detailed logs for joint debugging; `0` disables debug logs, suitable for performance tests or production runs. |

### 2. KMSAgent communication configuration

| Environment variable | Example value | Meaning |
| ------------------------------------- | ------------------------------------ | ------------------------------------------------------------ |
| `SECURE_PATCH_KMS_SOCKET` | `/run/kmsagent/socket/kmsagent.sock` | The UDS socket path of the KMSAgent. The PyTorch side requests initial and updated keys from the KMSAgent through this path. |
| `SECURE_PATCH_KMS_TIMEOUT` | `10.0` | The total timeout of a KMS request, in seconds. Limits the maximum wait of a single key request/update request. |
| `SECURE_PATCH_KMS_RETRY_MAX` | `3` | The maximum number of retries after a KMS request failure. Here it means retrying at most 3 times. |
| `SECURE_PATCH_KMS_RETRY_WAIT_MS` | `3000` | The wait before each retry, in milliseconds. Here it means waiting 3 seconds after each failure before retrying. |
| `SECURE_PATCH_KMS_RETRY_BACKOFF` | `1.0` | The retry backoff factor. `1.0` means fixed-interval retries; a value greater than 1 increases the wait proportionally per retry. |
| `SECURE_PATCH_KMS_CONNECT_TIMEOUT_MS` | `200` | The timeout for connecting to the KMSAgent UDS socket, in milliseconds. |
| `SECURE_PATCH_KMS_RECV_TIMEOUT_MS` | `500` | The receive timeout waiting for the KMSAgent response data, in milliseconds. |

### 3. Algorithm and IV configuration

| Environment variable | Example value | Meaning |
| -------------------------------- | ------------------ | ------------------------------------------------------------ |
| `SECURE_PATCH_ALG_ID` | `1` | The encryption/decryption algorithm ID. `1` means AES-CTR-128, `2` means AES-GCM-128 |
| `SECURE_PATCH_IV_BYTES` | `16` | The IV length, in bytes. AES-CTR scenarios usually use a 16-byte IV. The H2D and D2H directions maintain separate IV counters, avoiding IV reuse. |
| `SECURE_PATCH_HOST_CTR_MODULE` | `aes_ctr_crypt` | The Host-side CTR encryption module name. secure_patch loads the Host-side encryption/decryption functions from this module. |
| `SECURE_PATCH_HOST_CTR_FUNCTION` | `aes_ctr_cryption` | The Host-side CTR encryption/decryption function name. Used for Host encryption in the H2D scenario and Host decryption in the D2H scenario. |

### 4. Key rotation configuration

| Environment variable | Example value | Meaning |
| ------------------------------------ | ------------- | ------------------------------------------------------------ |
| `SECURE_PATCH_ROTATE_BYTES` | `34359738368` | The threshold for triggering key rotation by data volume, in bytes. This value is 32GB, meaning the key update logic triggers when the cumulative data volume of one direction reaches the threshold. |
| `SECURE_PATCH_ROTATE_OPS` | `100000000` | The threshold for triggering key rotation by the number of encryption/decryption operations. Here it means the key update logic triggers after 100 million cumulative operations in one direction. |
| `SECURE_PATCH_ROTATE_PREFETCH_RATIO` | `0.8` | The key prefetch ratio. It means requesting the next group of keys asynchronously in advance when the usage reaches 80% of the rotation threshold, reducing the synchronous wait at the actual rotation. |
| `SECURE_PATCH_ROTATE_ALLOW_STALE` | `1` | Whether to continue using the current old key when the new key is not ready. `1` allows briefly using the current key to avoid blocking the business; `0` means the rotation point must wait for the new key to be ready. |

### 5. Key cache and fallback configuration

| Environment variable | Example value | Meaning |
| ------------------------------------------- | ------ | ------------------------------------------------------------ |
| `SECURE_PATCH_MAX_KEYS_PER_DIRECTION` | `2` | The maximum number of cached keys per direction. Here it means H2D and D2H each keep two keys (new and old) for compatibility and fallback during the key switching window. |
| `SECURE_PATCH_KEY_FALLBACK_ENABLE` | `1` | Whether to enable key fallback. `1` means that when encryption/decryption with the newest key fails, an old key in the same direction's cache can be tried. |
| `SECURE_PATCH_KEY_FAILURE_DEMOTE_THRESHOLD` | `3` | The key failure demotion threshold. After a key fails consecutively this many times, it can be demoted or removed from the preferred path, avoiding repeatedly using an abnormal key. |

### 6. vLLM patch control

| Environment variable | Example value | Meaning |
| ------------------------------------- | ------ | ------------------------------------------------------------ |
| `SECURE_PATCH_PATCH_VLLM_COPY_TO_GPU` | `1` | Whether to patch vLLM's token H2D data copy path. `1` means performing Host encryption and Device decryption on the CPU-to-NPU token data path. |
| `SECURE_PATCH_PATCH_ASYNC_OUTPUT_D2H` | `1` | Whether to patch vLLM's D2H output path. `1` means performing Device encryption and Host decryption on the NPU-to-CPU token output data path. |
| `SECURE_PATCH_PATCH_WEIGHT_LOADER` | `0` | Whether to patch the weight loading path. `0` means the weight H2D loading path is not encrypted currently; `1` means the weight loading also goes through the secure_patch encryption/decryption flow. |

### 7. KMS async prefetch configuration

| Environment variable | Example value | Meaning |
| ----------------------------------- | ------ | ------------------------------------------------------------ |
| `SECURE_PATCH_KMS_ASYNC_ENABLE` | `1` | Whether to enable the KMS async request capability. `1` means key prefetch and partial update requests can run asynchronously, reducing blocking of the business main path. |
| `SECURE_PATCH_KMS_ASYNC_QUEUE_SIZE` | `128` | The KMS async request queue size. Limits the maximum number of queued async key requests, avoiding unbounded backlog in abnormal cases. |
