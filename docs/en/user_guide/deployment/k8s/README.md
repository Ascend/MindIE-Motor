# Service Topology and Service Deployment Modes

MindIE Motor supports two service topologies and four service deployment modes. This document describes the related content to avoid confusion.

**Table 1** Service topology and service deployment mode description

| Category | Option | Description |
|------|------|--------------|
| Service topology | <ul><li>PD disaggregation</li><li>PD colocation</li></ul> | Determines whether Prefill/Decode is deployed separately, which has a certain impact on inference performance. |
| Service deployment mode | <ul><li>infer_service_set</li><li>rbg</li><li>multi_deployment</li><li>single_container</li></ul> | Affects the creation, lifecycle, and scaling control plane of service resources. When not explicitly configured, the infer_service_set deployment mode is used by default. |

## Service Topology

The service topology determines the service functions and runtime form, and must be selected based on the specific scenario.

**PD disaggregation**

Prefill and Decode belong to different instances, which is suitable for scenarios that require independent planning of P/D resources and pursuit of higher throughput.

- vLLM inference engine: For details, see [PD-Disaggregated Service Deployment (Based on the vLLM Inference Engine)](../README.md#k8s-pd-disaggregation).
- SGLang inference engine: For details, see [PD-Disaggregated Service Deployment (Based on the SGLang Inference Engine)](../README.md#k8s-pd-disaggregation-sglang).

**PD colocation**

Prefill and Decode are carried by the same type of instance (union), which is suitable for quick verification and small- and medium-scale deployment. For details, see [PD-Colocated Service Deployment](./pd_aggregation_deployment.md).

## Deployment Mode

The service deployment mode affects the creation, lifecycle, and scaling control plane of service resources, and can be specified by modifying the user_config.json file. If not configured, the `infer_service_set` mode is used by default. The following snippet sets the deployment mode to `multi_deployment`:

```json
{
  "motor_deploy_config": {
    "deploy_mode": "multi_deployment"
  }
}
```

**Table 2** Parameter description of the configuration options

| Value | Description |
|------|------|
| infer_service_set | Default mode. Generates a single infer_service.yaml file, and the CRD Controller uniformly starts Pods such as Controller, Coordinator, Prefill, and Decode (PD disaggregation) or union (PD colocation).|
| rbg | Generates a RoleBasedGroup, the service Service, and the associated RBAC, with the RBG controller creating RoleInstances and Pods. Supports RBG manual scaling and integration with HPA through RoleBasedGroupScalingAdapter. Based on the service topology and inference engine, see [PD colocation](../../../../../examples/deployer/lib/rbg/README.md#按硬件场景配置部署与验证), [vLLM PD disaggregation](../../../../../examples/deployer/lib/rbg/README.md#按硬件场景配置部署与验证), or [SGLang PD disaggregation](../../../../../examples/deployer/lib/rbg/README.md#按硬件场景配置部署与验证).|
| multi_deployment | Generates multiple independent YAML files such as Controller, Coordinator, engine, and kv_pool, and creates Pods separately.|
| single_container | Single-container mode. Merges P/D into a single container for running, which is suitable for small-scale or test scenarios. |

To learn about the other configuration fields in the user_config.json file, see [user_config.json Configuration File Complete Parameter Description](../../../../zh/user_guide/configuration/config_reference.md).

<a id="deployment-security-precheck"></a>

## Pre-deployment Security Check

During Kubernetes command-line deployment, `deploy.py` checks `user_config.json` before starting the service and before `--dry-run`, `--update_config`, and `--update_instance_num`. If `Deployment pre-check requires attention.` is displayed, check the following configurations.

- Set `motor_deploy_config.tls_config.infer_tls_config.enable_tls` to `true`, and configure the inference TLS certificate according to the [Configuration Parameter Description](../../../../zh/user_guide/configuration/config_reference.md).
- Set `motor_coordinator_config.mgmt_api_key_config.enable_api_key` to `true`, and specify in `api_key_file` the path of a key file that complies with the [Management Interface Authentication Requirements](../../../../zh/user_guide/api/management_interfaces.md).

In a production environment, complete the security configuration and run the original command again. Only when you need to reuse the existing configuration in an isolated test environment, append `--skip-check` to the end of the original command. For example, when starting the service in the `examples/deployer` directory, you can run the following command and replace `/path/to/config` with the actual configuration directory.

```bash
python3 deploy.py --config_dir /path/to/config --skip-check
```

`--skip-check` skips only the pre-deployment security configuration check. The security configuration in `user_config.json` is still used at runtime. When inference TLS is disabled, the inference entry uses plaintext HTTP. When management API Key authentication is disabled, the management interfaces skip the verification of the key.

<a id="verify-inference-tls"></a>

## Verifying the Inference Service Through HTTPS

After inference TLS is enabled and the certificate is successfully loaded, the inference entry uses HTTPS. Access the Coordinator inference port using a domain name or IP covered by the service certificate, and prepare the CA certificate (in PEM format) that issued the service certificate on the client. The following example uses the default NodePort `31015`. Modify `INFER_URL` based on the actual address and port, and change `INFER_CA` to a CA certificate path readable by the client.

```bash
INFER_URL="https://infer.example.com:31015"
INFER_CA="/path/to/infer-ca.pem"
curl --cacert "$INFER_CA" "$INFER_URL/v1/models"
```

When verifying inference requests such as `/v1/chat/completions`, also use an HTTPS address and add `--cacert "$INFER_CA"`, with the request body following the corresponding interface example. When inference API Key authentication is enabled, carry the request headers according to the [Interface Authentication Description](../../../../zh/user_guide/api/README.md).
