# Service Topology and Deployment Modes

MindIE Motor supports two service topologies and four deployment modes. This document describes the two service topologies and four deployment modes of MindIE Motor, as well as the pre-deployment security check and HTTPS verification, to help users choose an appropriate deployment mode.

**Table 1** Service Topology and Deployment Modes

| Category | Option | Description |
|------|------|--------------|
| Service topology | <ul><li>PD disaggregation</li><li>PD aggregation</li></ul> | Determines whether Prefill/Decode is deployed separately, which has a certain impact on inference performance. |
| Service deployment mode | <ul><li>infer_service_set</li><li>rbg</li><li>multi_deployment</li><li>single_container</li></ul> | Affects the creation, lifecycle, and scaling control plane of service resources. When not explicitly configured, the infer_service_set deployment mode is used by default. |

## Service Topology

The service topology determines the service functions and runtime form, and must be selected based on the specific scenario.

**PD Disaggregation**

Prefill and Decode belong to different instances, which is suitable for scenarios that require independent planning of P/D resources and pursue higher throughput.

- vLLM inference engine: For details, see [PD Disaggregation Service Deployment (Based on the vLLM Inference Engine)](../README.md#k8s-pd-disaggregation).
- SGLang inference engine: For details, see [PD Disaggregation Service Deployment (Based on the SGLang Inference Engine)](../README.md#k8s-pd-disaggregation-sglang).

**PD Aggregation**

Prefill and Decode are carried by the same type of instance (union), which is suitable for quick verification and small- and medium-scale deployment. For details, see [PD Aggregation Service Deployment](./pd_aggregation_deployment.md).

## Deployment Mode

The service deployment mode only affects how service resources are created. It can be specified by modifying the user_config.json file. If not configured, the `infer_service_set` mode is used by default. A configuration example is as follows.

```json
{
  "motor_deploy_config": {
    "deploy_mode": "multi_deployment",  // Indicates that the service is deployed through the multi_deployment mode.
    ...
  }
}
```

**Table 2** Explanation of configuration option parameters

| Value | Description |
|------|------|
| infer_service_set | Default mode. Generates a single infer_service.yaml file, and the CRD controller uniformly starts Pods such as controller, coordinator, prefill, decode (PD disaggregation) or union (PD aggregation). |
| rbg | Generates RoleBasedGroup, the service Service, and the associated RBAC, with the RBG controller creating RoleInstances and Pods. Supports RBG manual scaling and integration with HPA through RoleBasedGroupScalingAdapter. Based on the service topology and inference engine, see [PD Aggregation](./pd_aggregation_deployment.md#deploying-in-rbg-mode), [vLLM PD Disaggregation](./pd_disaggregation_deployment.md#deploying-in-rbg-mode), or [SGLang PD Disaggregation](./pd_disaggregation_sglang.md#deploying-in-rbg-mode). |
| multi_deployment | Generates multiple independent YAML files such as controller, coordinator, engine, and kv_pool, and creates Pods separately. |
| single_container | Single-container mode. Merges P/D into a single container for running, suitable for small-scale or testing scenarios. |

For other configuration fields in the user_config.json file, see [user_config.json Configuration File Full Parameters](../../configuration/config_reference.md).

<a id="deployment-security-precheck"></a>

## Pre-deployment Security Check

When deploying from the Kubernetes command line, `deploy.py` checks `user_config.json` before starting the service, running `--dry-run`, `--update_config`, and `--update_instance_num`. If you see `Deployment pre-check requires attention.`, check the following configurations.

- Set `motor_deploy_config.tls_config.infer_tls_config.enable_tls` to `true` and configure the inference TLS certificate as described in [Configuration Parameters](../../configuration/config_reference.md).
- Set `motor_coordinator_config.mgmt_api_key_config.enable_api_key` to `true` and specify in `api_key_file` the path to a key file that meets the [management interface authentication requirements](../../api/management_interfaces.md).

In a production environment, complete the security configuration and then rerun the original command. Only when you need to reuse the existing configuration in an isolated test environment can you append `--skip-check` to the end of the original command. For example, when starting the service in the `examples/deployer` directory, you can run the following command, replacing `/path/to/config` with the actual configuration directory.

```bash
python3 deploy.py --config_dir /path/to/config --skip-check
```

`--skip-check` only skips the pre-deployment security configuration check. At runtime, the security configuration in `user_config.json` is still used. When inference TLS is disabled, the inference endpoint uses plaintext HTTP. When management API Key authentication is disabled, the management interface skips validation of the Key.

<a id="verify-inference-tls"></a>

## Verifying the Inference Service over HTTPS

After inference TLS is enabled and the certificate is successfully loaded, the inference endpoint uses HTTPS. Access the Coordinator inference port using a domain name or IP address covered by the service certificate, and prepare on the client the CA certificate (in PEM format) that issued the service certificate. The following example uses the default NodePort `31015`. Modify `INFER_URL` according to the actual address and port, and change `INFER_CA` to a CA certificate path readable by the client.

```bash
INFER_URL="https://infer.example.com:31015"
INFER_CA="/path/to/infer-ca.pem"
curl --cacert "$INFER_CA" "$INFER_URL/v1/models"
```

When verifying inference requests such as `/v1/chat/completions`, also use the HTTPS address and add `--cacert "$INFER_CA"`, and use the request body from the corresponding API example. When inference API Key authentication is enabled, include the request header as described in [API Authentication](../../api/README.md).
