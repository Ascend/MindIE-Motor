# Security Feature

## Function

`secure_h2d` protects the data transfer between the specified Host and Device. The Host refers to the server CPU
and system memory side, and the Device refers to the Ascend NPU and its device memory. This example performs
encryption/decryption on vLLM's token H2D path and the asynchronous output D2H path.

It does not provide isolation between processes on the same host. Host processes that can access the
KMSAgent socket are within the trust scope and may obtain keys.

## Preparation

### Host

- **Environment**: Linux, Docker, a usable Ascend NPU driver and DCMI, and a running KMSAgent.
- **Permissions**: the installation script needs root privileges; the example uses `sudo`.
- **Installation actions**: the script installs the Huawei Equipment Root CA, starts H2D key-manage, and manages the container through Docker.
- **Network requirements**: the first installation needs access to the software sources, GitCode, and the Huawei certificate download site; offline environments must prepare the dependencies and certificates in advance.

Certificates prefer the file specified by `CERT_SRC`; when unspecified, the
`Huawei Equipment Root CA.pem` in the current directory is preferred.

### Container

- **Runtime environment**: Docker and Ascend NPUs; pure CPU environments or software simulation are not supported.
- **Dependency preparation**: building and installation need network access; offline environments prepare the dependencies in advance per the deployment steps.
- **Usage limits**: in this example, each NPU card cannot be assigned to multiple models at the same time, and model parallelism is not supported.

First create and start the container per the [deployment steps](./secure_h2d/README_en.md), set the required permissions, and mount the following resources:

- The NPU devices.
- The driver and DCMI files.
- The KMSAgent directory: `/run/kmsagent/socket`.

Default KMSAgent socket: `/run/kmsagent/socket/kmsagent.sock`.

### Versions and Source

| Component | Version | Basis |
| --- | --- | --- |
| Ascend Inference HDK | `26.1.0` | Deployment document |
| vLLM-Ascend | `26.1.0` | Deployment document |
| `op-plugin` | branch `26.0.0` | First cloned by `setup.sh`, used to build `torch_npu` |

MindIE Motor uses the repository's default branch on first clone, without pinning a commit.
When the download directory already has the Git source, the script reuses that checkout without updating the branch automatically.
Before installation, verify the actual source commit and the compatibility of CANN, PyTorch, `torch_npu`, and vLLM-Ascend.

### Installation Directory

- The script deletes and recreates `/workspace/op-plugin` and `/workspace/MindIE-Motor` in the container; back them up before execution.
- The old `/workspace/MindIE-PyMotor` is not migrated automatically; the old service's source path must be verified separately.

## Configuration

Select the environment script by device number mode and algorithm:

| Device mode | AES-CTR | AES-GCM |
| --- | --- | --- |
| A2 | `env_aes_ctr_a2.sh` | `env_aes_gcm_a2.sh` |
| A3 | `env_aes_ctr_a3.sh` | `env_aes_gcm_a3.sh` |

The configuration script enables the token H2D and asynchronous output D2H patches and sets the KMS socket;
the weight loading patch is off by default. The `ALG_ID` of AES-CTR is `1`,
and AES-GCM is `2`. For the complete parameter description, see [parameter description and limits](./secure_h2d/secure_h2d_user_guide_en.md).

`SECURE_PATCH_STRICT` defaults to `True`. When set to `False`,
a runtime patch exception may fall back to the original implementation and requests may still succeed.
`SECURE_PATCH_DEBUG` defaults to `0`; debug logs such as
`installed patch` are not printed then, and the absence of those logs does not itself mean failure.

`source` sets the environment only in the current Bash session. Engines started directly
from that container session inherit the variables. The host shell or a one-off
`docker exec` does not set the environment of already running services;
the Deployer or service manager must configure the variables into the actual engine process or container.

## Procedure

### 1. Install on the host

**Action**: in a host shell at the repository root, back up the container directories mentioned in the preparation,
set the actual container name, and run the installation from the script directory.

```bash
container_name='actual running container name'
cd examples/features/security/secure_h2d &&
sudo bash setup.sh "$container_name"
```

**Success criteria**: the command exits with code `0` and prints the completion log:

```text
[secure_h2d_deploy] all secure_h2d deployment steps finished
```

**Failure handling**: on a non-zero exit or the absence of the completion log, look at the first error. The script uses
`set -euo pipefail` and exits at the first failed command; also verify the container name,
root privileges, network, and certificates.

### 2. Enter the container and load the configuration

**Action**: first set or confirm `container_name` in the host shell, run
`docker exec` to enter the container; then load the selected configuration in the in-container Bash.
The following example uses A2/AES-CTR.

```bash
docker exec -it "$container_name" bash
```

In the opened container Bash, run:

```bash
cd /workspace/MindIE-Motor &&
cd examples/features/security/secure_h2d &&
source env_aes_ctr_a2.sh &&
{
  printf 'DEVICE_MODE=%s ALG_ID=%s ENABLE=%s\n' \
    "$SECURE_PATCH_DEVICE_ID_MODE" "$SECURE_PATCH_ALG_ID" \
    "$SECURE_PATCH_ENABLE"
  printf 'H2D=%s D2H=%s WEIGHT=%s\n' \
    "$SECURE_PATCH_PATCH_VLLM_COPY_TO_GPU" \
    "$SECURE_PATCH_PATCH_ASYNC_OUTPUT_D2H" \
    "$SECURE_PATCH_PATCH_WEIGHT_LOADER"
  printf 'KMS_SOCKET=%s\n' "$SECURE_PATCH_KMS_SOCKET"
}
```

**Success criteria**: the container Bash is open, `source` succeeds, and the output matches expectations:

```text
DEVICE_MODE=A2 ALG_ID=1 ENABLE=1
H2D=1 D2H=1 WEIGHT=0
KMS_SOCKET=/run/kmsagent/socket/kmsagent.sock
```

**Failure handling**: on a non-zero `docker exec` exit or failure to enter the container, verify the container name and running state.
On `cd`, `source` failure, or any mismatched value, fix the container path and configuration first;
do not start the engine.

### 3. Check the in-container extension

**Action**: on the host, run the following command with the container name set earlier; if the shell changed,
reset `container_name` first. It checks whether the Python extension is importable and
whether `torch.ops.npu.crypto` is registered; it does not check whether the actual service has loaded the configuration.

```bash
docker exec -i "$container_name" python - <<'PY'
import torch
import torch_npu
import aes_ctr_crypt
import aes_gcm_crypt

assert hasattr(torch.ops.npu, "crypto")
print("Extension check passed")
PY
```

**Success criteria**: `docker exec` exits with code `0` and outputs:

```text
Extension check passed
```

**Failure handling**: on a non-zero exit, a module import error, or an operator assertion failure, look at the first traceback
and verify the extension installation and operator registration.

### 4. Start the actual inference service

**Action**: use the deployment environment's engine startup command inside the container. When starting directly
from the same Bash session where step 2 loaded the configuration, the engine inherits the environment. When starting through the Deployer or a service manager,
configure the variables into the actual engine service or container.

**Success criteria**: the actual engine reports healthy or ready.

**Failure handling**: on a non-zero exit of the startup command or the service not being ready, check the actual engine logs and the service environment configuration.
Do not substitute the host shell or a temporary `docker exec` environment for the service configuration.

### 5. Send real requests from the client

**Action**: send real requests from a request client that can access the deployed interface, following
the non-streaming interface in the [interface description](../../../docs/zh/user_guide/api/service_interfaces.md).
Use the deployment's actual HTTP(S) address and port, and send the request to `POST /v1/chat/completions`.
Fill the `model` field with the actual `served_model_name`, and set Bearer authentication and TLS per the deployment.
Do not guess addresses or ports, and do not write keys into logs or command history.

**Success criteria**: the HTTP status is `200` and the response contains the model reply in `choices`.

**Failure handling**: on connection failures, verify the service address, port, and network; on `401`/`403`,
verify the deployment authentication. When the service is not ready or returns `5xx`, check the engine logs; for model name errors, verify
the actual `served_model_name`. A successful request only proves the interface is usable, not that encryption is in effect.

### 6. Confirm the encrypted path

**Action**: on the host, check the KMSAgent logs; in the container or the actual service manager, check the engine logs;
correlate the evidence with this request. Do not print or copy keys.

**Success criteria**: the existing logs or traces prove that this request went through the enabled patch, H2D Host encryption and
Device decryption, D2H Device encryption and Host decryption, with successful KMS communication evidence.
This example has no unified encryption-success log.

**Failure handling**: when the following logs appear, check the patch installation, operators, and KMS connectivity per the exception content;
an error must not be recorded as encryption passing.

```text
[sitecustomize] secure_patch install failed: <exception content>
[secure_patch][WARN] install patch <patch_name> failed: <exception content>
[secure_patch][WARN] <patch_name> failed: <exception content>
```

**Not confirmed**: when the request succeeds or the service is healthy but there is no encryption and KMS evidence corresponding to this request,
record it as "encrypted path not confirmed". `SECURE_PATCH_DEBUG` defaults to `0`,
so the absence of the `installed patch` debug log does not itself mean failure.

## Related Documents

- [secure_h2d deployment steps](./secure_h2d/README_en.md)
- [Environment variables and limits](./secure_h2d/secure_h2d_user_guide_en.md)
- [OpenAI Chat Completion interface](../../../docs/zh/user_guide/api/service_interfaces.md)
